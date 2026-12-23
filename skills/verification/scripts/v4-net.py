#!/usr/bin/env python3
"""Workflow v4 Colored Workflow Net (CWF-net) compiler and polynomial soundness verifier.

Implements ADR 0010 (Wave 1-A), pure Python 3 stdlib only (zero third-party deps).
Supports blank-line-separated `key: value` plan files (check-graph.sh syntax) and
JSON manifests, optional `v2-workspace.py` registry manifests (`version: 1`,
`projects: [...]`), `0 = unlimited` limit validation (quota.py / ADR 0009 rules),
4 polynomial structural soundness checks, Salsa-style early-cutoff evaluation, and
fail-closed dynamic net extension with atomic writes.
"""

from __future__ import annotations

import argparse
import collections
import copy
import json
import os
import posixpath
import re
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import (  # noqa: E402
    atomic_write_json as _common_atomic_write_json,
    has_control_chars as _has_control_chars,
)

EXIT_OK = 0
EXIT_VIOLATION = 2

ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

REQUIRED_PLACES: tuple[str, ...] = (
    "P_pending",
    "P_active",
    "P_waiting",
    "P_verifying",
    "P_recovering",
    "P_ready_to_land",
    "P_landed",
    "P_compensated",
    "P_failed",
    "P_contract",
    "P_lock",
    "P_permit",
    "P_saga_prepare",
    "P_saga_commit",
    "P_saga_compensate",
)

# ADR 0009 / ADR 0010 / quota.py numeric limit dimensions (0 = unlimited/disabled)
DEFAULT_LIMITS: dict[str, int] = {
    "max_workers": 0,
    "max_per_project": 0,
    "max_per_account": 0,
    "cpu_cap_pct": 0,
    "max_memory_mb": 0,
    "cooldown_sec": 0,
    "timeout_sec": 0,
    "attempt_limit": 0,
    "stagnation_limit": 0,
}

LIST_FIELDS: frozenset[str] = frozenset(
    {
        "write",
        "read",
        "depends",
        "read_depends",
        "contract_depends",
        "contract_exports",
    }
)

TOP_LEVEL_DEMAND_ALIASES: dict[str, str] = {
    "workers": "global",
    "worker_demand": "global",
    "max_workers": "global",
    "project_permits": "project",
    "project_demand": "project",
    "max_per_project": "project",
    "account_permits": "account",
    "account_demand": "account",
    "max_per_account": "account",
}

DEMAND_KEY_ALIASES: dict[str, str] = {
    **TOP_LEVEL_DEMAND_ALIASES,
    "global": "global",
    "project": "project",
    "account": "account",
}

POOL_TO_LIMIT_KEY: dict[str, str] = {
    "global": "max_workers",
    "project": "max_per_project",
    "account": "max_per_account",
}


class V4NetError(Exception):
    """Base error for malformed inputs, invalid limits, or failed checks."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            out["details"] = self.details
        return out


class ValidationError(V4NetError):
    """Raised when plan records, workspaces, limits, or digests are malformed."""


class VerificationError(V4NetError):
    """Raised when a CWF-net fails one or more structural soundness checks."""


def _is_valid_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or _has_control_chars(value):
        raise ValidationError("invalid_identifier", f"{label} must be a non-empty clean string: {value!r}")
    if value in (".", "..") or not ID_RE.fullmatch(value):
        raise ValidationError(
            "invalid_identifier",
            f"Invalid {label} {value!r}: must match ^[A-Za-z0-9._-]+$ and not be '.' or '..'",
        )
    return value


def _normalize_path(raw: str) -> str:
    """Normalize relative path/glob pattern matching check-graph.sh conventions."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValidationError("invalid_path", f"Invalid path pattern: {raw!r}")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        raise ValidationError("invalid_path", "Empty path in lock or file specification")
    trailing_slash = cleaned.endswith("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/"):
        raise ValidationError("invalid_path", f"Absolute path not allowed in plan: {raw!r}")
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        raise ValidationError("invalid_path", f"Invalid or escaping path pattern: {raw!r}")
    if trailing_slash and not norm.endswith("/**"):
        norm = f"{norm}/**"
    return norm


def _split_list_value(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items: list[str] = []
        for elem in raw:
            if not isinstance(elem, str):
                raise ValidationError(
                    "invalid_field_type",
                    f"List element must be string, got {type(elem).__name__}",
                )
            token = elem.strip()
            if token:
                items.append(token)
        return items
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        return [tok for tok in re.split(r"[,\s]+", text) if tok]
    raise ValidationError(
        "invalid_field_type",
        f"Expected list or string for list field, got {type(raw).__name__}",
    )


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def validate_limits(limits: dict[str, Any] | None) -> dict[str, int]:
    """Validate execution limits using ADR 0009/0010 `0 = unlimited` semantics.

    Rejects negative integers, booleans, floats, strings, and non-dict inputs.
    """
    merged: dict[str, int] = dict(DEFAULT_LIMITS)
    if limits is None:
        return merged
    if not isinstance(limits, dict):
        raise ValidationError(
            "invalid_limits",
            f"Limits must be a JSON object/dict, got {type(limits).__name__}",
        )
    for key, val in limits.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationError("invalid_limits", f"Invalid limit key: {key!r}")
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValidationError(
                "invalid_limits",
                f"Limit {key!r} must be a non-negative integer (0 = unlimited, bool rejected), got {val!r}",
                {"key": key, "value": val},
            )
        merged[key] = val
    return merged


def _parse_kv_records(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            if current:
                records.append(current)
                current = {}
            continue
        if stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise ValidationError(
                "malformed_plan",
                f"Line {line_no}: expected 'key: value', got {raw_line!r}",
            )
        key_raw, val_raw = stripped.split(":", 1)
        key = key_raw.strip().lower()
        val = val_raw.strip()
        if not key:
            raise ValidationError("malformed_plan", f"Line {line_no}: empty key")
        if key in LIST_FIELDS:
            existing = current.get(key, [])
            existing.extend(_split_list_value(val))
            current[key] = existing
        elif key in TOP_LEVEL_DEMAND_ALIASES:
            if val.lower() in ("true", "false"):
                raise ValidationError(
                    "invalid_demand",
                    f"Line {line_no}: {key!r} rejects bool value {val!r}",
                )
            try:
                parsed_int = int(val)
            except ValueError as exc:
                raise ValidationError(
                    "invalid_demand",
                    f"Line {line_no}: {key!r} must be an integer, got {val!r}",
                ) from exc
            demands = current.setdefault("permit_demand", {})
            demands[TOP_LEVEL_DEMAND_ALIASES[key]] = parsed_int
        else:
            current[key] = val
    if current:
        records.append(current)
    return records


def parse_workspaces(path: str | Path) -> dict[str, dict[str, str]]:
    """Parse optional `--workspaces` manifest matching `v2-workspace.py` format.

    Primary format (`v2-workspace.py` version 1):
      {"version": 1, "projects": [{"project_id", "repo_root", "common_dir", "default_branch"}]}
    Also accepts project-keyed dicts, arrays of project objects, or blank-line `key: value`.
    """
    p = Path(path)
    if not p.is_file():
        raise ValidationError("missing_workspaces", f"Workspaces file not found: {p}")
    text = p.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if not stripped:
        return {}

    workspaces: dict[str, dict[str, str]] = {}
    if stripped[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValidationError("malformed_workspaces", f"Invalid workspaces JSON: {exc}") from exc

        entries: list[dict[str, Any]] = []
        if isinstance(data, dict):
            if "version" in data and data["version"] != 1:
                raise ValidationError(
                    "malformed_workspaces",
                    f"Unsupported workspaces registry version: {data['version']!r}",
                )
            if "projects" in data:
                proj_field = data["projects"]
                if isinstance(proj_field, list):
                    entries = proj_field
                elif isinstance(proj_field, dict):
                    entries = [
                        {"project_id": k, **(v if isinstance(v, dict) else {"repo_root": str(v)})}
                        for k, v in proj_field.items()
                    ]
                else:
                    raise ValidationError("malformed_workspaces", "'projects' must be a list or object")
            elif "workspaces" in data and isinstance(data["workspaces"], list):
                entries = data["workspaces"]
            else:
                entries = [
                    {"project_id": k, **(v if isinstance(v, dict) else {"repo_root": str(v)})}
                    for k, v in data.items()
                ]
        elif isinstance(data, list):
            entries = data
        else:
            raise ValidationError("malformed_workspaces", "Workspaces JSON must be object or array")

        for entry in entries:
            if not isinstance(entry, dict):
                raise ValidationError("malformed_workspaces", "Workspace entry must be JSON object")
            pid = str(
                entry.get("project_id") or entry.get("project") or entry.get("id") or entry.get("name") or ""
            ).strip()
            _validate_identifier(pid, "project_id")
            if pid in workspaces:
                raise ValidationError("malformed_workspaces", f"Duplicate workspace project_id: {pid!r}")
            workspaces[pid] = {
                "project_id": pid,
                "repo_root": str(entry.get("repo_root") or entry.get("repo") or entry.get("path") or "").strip(),
                "common_dir": str(entry.get("common_dir") or "").strip(),
                "default_branch": str(entry.get("default_branch") or entry.get("base") or "").strip(),
                "account": str(entry.get("account") or "").strip(),
            }
    else:
        for rec in _parse_kv_records(text):
            pid = str(
                rec.get("project_id") or rec.get("project") or rec.get("id") or rec.get("name") or ""
            ).strip()
            _validate_identifier(pid, "project_id")
            workspaces[pid] = {
                "project_id": pid,
                "repo_root": str(rec.get("repo_root") or rec.get("repo") or rec.get("path") or "").strip(),
                "common_dir": str(rec.get("common_dir") or "").strip(),
                "default_branch": str(rec.get("default_branch") or rec.get("base") or "").strip(),
                "account": str(rec.get("account") or "").strip(),
            }
    return workspaces


def _normalize_permit_demand(raw_stream: dict[str, Any]) -> dict[str, int]:
    demand: dict[str, int] = {"global": 1, "project": 1, "account": 1}

    nested = raw_stream.get("permit_demand")
    if nested is None:
        nested = raw_stream.get("permits")
    if nested is not None:
        if not isinstance(nested, dict):
            raise ValidationError(
                "invalid_demand",
                f"permit_demand must be an object, got {type(nested).__name__}",
            )
        for k, v in nested.items():
            pool = DEMAND_KEY_ALIASES.get(str(k), str(k))
            if not _is_valid_nonneg_int(v):
                raise ValidationError(
                    "invalid_demand",
                    f"Permit demand {k!r} must be a non-negative int (not bool), got {v!r}",
                )
            demand[pool] = v

    for alias, pool in TOP_LEVEL_DEMAND_ALIASES.items():
        if alias in raw_stream and raw_stream[alias] is not None:
            v = raw_stream[alias]
            if not _is_valid_nonneg_int(v):
                raise ValidationError(
                    "invalid_demand",
                    f"Permit demand {alias!r} must be a non-negative int (not bool), got {v!r}",
                )
            demand[pool] = v

    return demand


def _normalize_stream(
    raw: dict[str, Any],
    workspaces: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError("malformed_plan", "Each stream record must be an object/mapping")

    sid = raw.get("id")
    if not isinstance(sid, str) or not sid.strip():
        raise ValidationError("malformed_plan", "Stream record missing non-empty string 'id'")
    sid = _validate_identifier(sid.strip(), "stream id")

    project = str(raw.get("project", "")).strip()
    repo = str(raw.get("repo", "")).strip()
    base = str(raw.get("base", "")).strip()
    account = str(raw.get("account", "")).strip()

    if workspaces:
        if not project and repo:
            for ws_pid, ws_meta in workspaces.items():
                if ws_meta.get("repo_root") and ws_meta["repo_root"] == repo:
                    project = ws_pid
                    break
        if project:
            if project not in workspaces:
                raise ValidationError(
                    "unknown_workspace_project",
                    f"Stream {sid!r} references project {project!r} not declared in workspaces",
                    {"stream": sid, "project": project},
                )
            ws_meta = workspaces[project]
            repo = repo or ws_meta.get("repo_root", "")
            base = base or ws_meta.get("default_branch", "")
            account = account or ws_meta.get("account", "")

    if not project:
        project = "default"
    else:
        _validate_identifier(project, "project")
    if not account:
        account = "default"

    writes = [_normalize_path(p) for p in _dedupe_preserve(_split_list_value(raw.get("write")))]
    reads = [_normalize_path(p) for p in _dedupe_preserve(_split_list_value(raw.get("read")))]
    depends = _dedupe_preserve(_split_list_value(raw.get("depends")))
    read_depends = _dedupe_preserve(_split_list_value(raw.get("read_depends")))
    contract_depends = _dedupe_preserve(_split_list_value(raw.get("contract_depends")))
    contract_exports = _dedupe_preserve(_split_list_value(raw.get("contract_exports")))
    permit_demand = _normalize_permit_demand(raw)

    canonical_locks = sorted({(project, p) for p in writes})

    result: dict[str, Any] = {
        "id": sid,
        "project": project,
        "repo": repo,
        "base": base,
        "account": account,
        "write": writes,
        "read": reads,
        "depends": depends,
        "read_depends": read_depends,
        "contract_depends": contract_depends,
        "contract_exports": contract_exports,
        "permit_demand": permit_demand,
        "locks": [[proj, path] for proj, path in canonical_locks],
    }

    goal = str(raw.get("goal") or "").strip()
    if goal:
        result["goal"] = goal

    raw_dne = raw.get("do_not_edit") if raw.get("do_not_edit") is not None else raw.get("do-not-edit")
    do_not_edit = [_normalize_path(p) for p in _dedupe_preserve(_split_list_value(raw_dne))]
    if do_not_edit:
        result["do_not_edit"] = do_not_edit

    raw_reads = raw.get("reads") if raw.get("reads") is not None else raw.get("read")
    reads = [_normalize_path(p) for p in _dedupe_preserve(_split_list_value(raw_reads))]
    if reads:
        result["reads"] = reads

    raw_accept = raw.get("accept")
    if isinstance(raw_accept, list):
        accept_list = [str(item).strip() for item in raw_accept if str(item).strip()]
        if accept_list:
            result["accept"] = accept_list
    elif isinstance(raw_accept, str) and raw_accept.strip():
        result["accept"] = raw_accept.strip()

    raw_ctx = str(raw.get("context_mode", "fresh") or "fresh").strip().lower()
    if raw_ctx not in ("fresh", "inherit_parent"):
        raise ValidationError(
            "invalid_context_mode",
            f"Stream {sid!r} invalid context_mode {raw_ctx!r}; expected 'fresh' or 'inherit_parent'",
        )
    result["context_mode"] = raw_ctx
    proposer = raw.get("proposer_stream")
    if proposer is not None:
        result["proposer_stream"] = _validate_identifier(str(proposer), "proposer_stream")

    return result


def parse_plan(
    plan_path: str | Path,
    workspaces_path: str | Path | None = None,
    workspaces: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Parse a blank-line-separated `key: value` plan file or JSON manifest."""
    p = Path(plan_path)
    if not p.is_file():
        raise ValidationError("missing_plan", f"Plan file not found: {p}")
    raw_bytes = p.read_bytes()
    if b"\x00" in raw_bytes:
        raise ValidationError("malformed_plan", f"NUL byte in plan file: {p}")
    text = raw_bytes.decode("utf-8")
    stripped = text.lstrip()
    if not stripped:
        raise ValidationError("malformed_plan", f"Plan file is empty: {p}")

    ws_map: dict[str, dict[str, str]] = copy.deepcopy(workspaces) if isinstance(workspaces, dict) else {}
    if workspaces_path:
        ws_map.update(parse_workspaces(workspaces_path))
    workspaces = ws_map
    embedded_limits: dict[str, Any] | None = None

    if p.suffix.lower() == ".json" or stripped[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValidationError("malformed_plan", f"Invalid JSON plan: {exc}") from exc

        if isinstance(data, list):
            raw_streams = data
        elif isinstance(data, dict):
            raw_streams = data.get("streams")
            if raw_streams is None:
                raw_streams = data.get("tasks")
            if not isinstance(raw_streams, list):
                raise ValidationError(
                    "malformed_plan",
                    "JSON plan object must contain a 'streams' array",
                )
            if "limits" in data and data["limits"] is not None:
                embedded_limits = data["limits"]
            if "workspaces" in data and not workspaces and isinstance(data["workspaces"], dict):
                for k, v in data["workspaces"].items():
                    _validate_identifier(k, "project_id")
                    workspaces[k] = {
                        "project_id": k,
                        "repo_root": str(v.get("repo_root") or v.get("repo") or "").strip()
                        if isinstance(v, dict)
                        else str(v),
                        "common_dir": str(v.get("common_dir", "")).strip() if isinstance(v, dict) else "",
                        "default_branch": str(v.get("default_branch") or v.get("base") or "").strip()
                        if isinstance(v, dict)
                        else "",
                        "account": str(v.get("account", "")).strip() if isinstance(v, dict) else "",
                    }
        else:
            raise ValidationError("malformed_plan", "JSON plan root must be object or array")
    else:
        raw_streams = _parse_kv_records(text)

    if not raw_streams:
        raise ValidationError("malformed_plan", "Plan contains zero streams")

    streams: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in raw_streams:
        norm = _normalize_stream(raw, workspaces=workspaces or None)
        sid = norm["id"]
        if sid in seen_ids:
            raise ValidationError("duplicate_stream", f"Duplicate stream id: {sid!r}", {"id": sid})
        seen_ids.add(sid)
        streams.append(norm)

    return {
        "streams": streams,
        "limits": embedded_limits,
        "workspaces": workspaces,
    }


def _build_places(limits: dict[str, int]) -> dict[str, dict[str, Any]]:
    def _cap(v: int) -> str | int:
        return "infinity" if v == 0 else v

    return {
        "P_pending": {"role": "source", "color": "StreamToken", "capacity": "infinity"},
        "P_active": {"role": "lifecycle", "color": "StreamToken", "capacity": _cap(limits["max_workers"])},
        "P_waiting": {"role": "lifecycle", "color": "StreamToken", "capacity": "infinity"},
        "P_verifying": {"role": "lifecycle", "color": "StreamToken", "capacity": "infinity"},
        "P_recovering": {"role": "lifecycle", "color": "StreamToken", "capacity": "infinity"},
        "P_ready_to_land": {"role": "lifecycle", "color": "StreamToken", "capacity": "infinity"},
        "P_landed": {"role": "sink_happy", "color": "StreamToken", "capacity": "infinity"},
        "P_compensated": {"role": "sink_abort", "color": "StreamToken", "capacity": "infinity"},
        "P_failed": {"role": "sink_abort", "color": "StreamToken", "capacity": "infinity"},
        "P_contract": {"role": "contract", "color": "ContractToken", "capacity": "infinity"},
        "P_lock": {"role": "resource", "color": "LockToken", "capacity": 1},
        "P_permit": {
            "role": "resource",
            "color": "PermitToken",
            "capacities": {
                "global": _cap(limits["max_workers"]),
                "project": _cap(limits["max_per_project"]),
                "account": _cap(limits["max_per_account"]),
            },
        },
        "P_saga_prepare": {"role": "saga", "color": "SagaToken", "capacity": "infinity"},
        "P_saga_commit": {"role": "saga", "color": "SagaToken", "capacity": "infinity"},
        "P_saga_compensate": {"role": "saga", "color": "SagaToken", "capacity": "infinity"},
    }


def _stream_finite_permit_tokens(stream: dict[str, Any], limits: dict[str, int]) -> dict[str, int]:
    """Return finite-pool permit tokens consumed on T_spawn and released on T_accept/T_halt.

    Pools with limit == 0 use infinity-capacity bypass per ADR 0010 Section 4.
    """
    demand = stream["permit_demand"]
    tokens: dict[str, int] = {}
    if limits.get("max_workers", 0) > 0:
        tokens["global"] = demand.get("global", 1)
    if limits.get("max_per_project", 0) > 0:
        tokens[f"project:{stream['project']}"] = demand.get("project", 1)
    if limits.get("max_per_account", 0) > 0:
        tokens[f"account:{stream['account']}"] = demand.get("account", 1)
    for k, v in demand.items():
        if k not in ("global", "project", "account") and limits.get(k, 0) > 0:
            tokens[k] = v
    return tokens


def _build_stream_transitions(stream: dict[str, Any], limits: dict[str, int]) -> list[dict[str, Any]]:
    sid = stream["id"]
    locks = [list(lk) for lk in stream["locks"]]
    permits = _stream_finite_permit_tokens(stream, limits)
    return [
        {
            "id": f"T_spawn:{sid}",
            "kind": "spawn",
            "stream": sid,
            "inputs": {
                "P_pending": [sid],
                "P_lock": locks,
                "P_permit": permits,
            },
            "read_arcs": {
                "P_landed": list(stream["depends"]),
                "P_verifying": list(stream["read_depends"]),
                "P_contract": list(stream["contract_depends"]),
            },
            "outputs": {"P_active": [sid]},
            "guard": f"G_spawn:{sid}",
        },
        {
            "id": f"T_wait:{sid}",
            "kind": "wait",
            "stream": sid,
            "inputs": {"P_active": [sid]},
            "outputs": {
                "P_waiting": [sid],
                "P_permit": permits,
            },
            "guard": "G_wait",
        },
        {
            "id": f"T_wake:{sid}",
            "kind": "wake",
            "stream": sid,
            "inputs": {
                "P_waiting": [sid],
                "P_permit": permits,
            },
            "outputs": {"P_active": [sid]},
            "guard": "G_wake",
        },
        {
            "id": f"T_verify:{sid}",
            "kind": "verify",
            "stream": sid,
            "inputs": {"P_active": [sid]},
            "outputs": {"P_verifying": [sid]},
        },
        {
            "id": f"T_accept:{sid}",
            "kind": "accept",
            "stream": sid,
            "inputs": {"P_verifying": [sid]},
            "outputs": {
                "P_ready_to_land": [sid],
                "P_permit": permits,
                "P_contract": [[sid, c] for c in stream["contract_exports"]],
            },
            "guard": "G_accept",
        },
        {
            "id": f"T_recover:{sid}",
            "kind": "recover",
            "stream": sid,
            "inputs": {"P_verifying": [sid]},
            "outputs": {"P_recovering": [sid]},
            "guard": "G_recover",
        },
        {
            "id": f"T_retry:{sid}",
            "kind": "retry",
            "stream": sid,
            "inputs": {"P_recovering": [sid]},
            "outputs": {"P_active": [sid]},
        },
        {
            "id": f"T_halt:{sid}",
            "kind": "halt",
            "stream": sid,
            "inputs": {"P_verifying": [sid]},
            "outputs": {
                "P_failed": [sid],
                "P_lock": locks,
                "P_permit": permits,
            },
            "guard": "G_halt",
        },
        {
            "id": f"T_preflight_all:{sid}",
            "kind": "preflight_all",
            "stream": sid,
            "inputs": {"P_ready_to_land": [sid]},
            "outputs": {"P_saga_prepare": [sid]},
        },
        {
            "id": f"T_saga_commit:{sid}",
            "kind": "saga_commit",
            "stream": sid,
            "inputs": {"P_saga_prepare": [sid]},
            "outputs": {"P_saga_commit": [sid]},
        },
        {
            "id": f"T_land:{sid}",
            "kind": "land",
            "stream": sid,
            "inputs": {"P_saga_commit": [sid]},
            "outputs": {
                "P_landed": [sid],
                "P_lock": locks,
            },
        },
        {
            "id": f"T_saga_compensate:{sid}",
            "kind": "saga_compensate",
            "stream": sid,
            "inputs": {"P_saga_commit": [sid]},
            "outputs": {"P_saga_compensate": [sid]},
        },
        {
            "id": f"T_compensate:{sid}",
            "kind": "compensate",
            "stream": sid,
            "inputs": {"P_saga_compensate": [sid]},
            "outputs": {
                "P_compensated": [sid],
                "P_lock": locks,
            },
        },
    ]


def compile_net(
    plan_or_streams: dict[str, Any] | list[dict[str, Any]],
    limits: dict[str, Any] | None = None,
    workspaces: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Compile parsed plan/streams and limits into a formal ADR 0010 CWF-net JSON dict."""
    embedded_limits: dict[str, Any] | None = None
    if isinstance(plan_or_streams, dict) and "streams" in plan_or_streams:
        raw_streams = plan_or_streams["streams"]
        embedded_limits = plan_or_streams.get("limits")
        if workspaces is None and isinstance(plan_or_streams.get("workspaces"), dict):
            workspaces = plan_or_streams["workspaces"]
    elif isinstance(plan_or_streams, list):
        raw_streams = plan_or_streams
    else:
        raise ValidationError("malformed_plan", "compile_net expects parsed plan dict or streams list")

    merged_limits_input: dict[str, Any] = {}
    if embedded_limits is not None:
        if not isinstance(embedded_limits, dict):
            raise ValidationError("invalid_limits", "Embedded plan limits must be an object")
        merged_limits_input.update(embedded_limits)
    if limits is not None:
        if not isinstance(limits, dict):
            raise ValidationError("invalid_limits", "limits must be a dict")
        merged_limits_input.update(limits)
    validated_limits = validate_limits(merged_limits_input)

    streams_map: dict[str, dict[str, Any]] = {}
    all_locks: set[tuple[str, str]] = set()
    projects: set[str] = set()
    accounts: set[str] = set()

    for item in raw_streams:
        if "locks" in item and "permit_demand" in item and isinstance(item["locks"], list):
            s = copy.deepcopy(item)
            s["locks"] = sorted({(lk[0], _normalize_path(lk[1])) for lk in s["locks"]})
            s["locks"] = [[p, path] for p, path in s["locks"]]
        else:
            s = _normalize_stream(item, workspaces=workspaces)
        sid = s["id"]
        if sid in streams_map:
            raise ValidationError("duplicate_stream", f"Duplicate stream id: {sid!r}")
        streams_map[sid] = s
        projects.add(s["project"])
        accounts.add(s["account"])
        for proj, path in s["locks"]:
            all_locks.add((proj, path))

    places = _build_places(validated_limits)
    transitions: list[dict[str, Any]] = [
        {
            "id": "T_early_cutoff",
            "kind": "contract_cutoff",
            "inputs": {"P_contract": ["old_digest", "new_digest"]},
            "outputs": {"P_contract": ["unchanged"]},
            "guard": "G_early_cutoff",
        },
        {
            "id": "T_invalidate",
            "kind": "contract_invalidate",
            "inputs": {"P_contract": ["old_digest", "new_digest"]},
            "outputs": {"P_contract": ["invalidated"]},
            "guard": "G_invalidate",
        },
    ]

    att_lim = validated_limits["attempt_limit"]
    stag_lim = validated_limits["stagnation_limit"]
    guards: dict[str, dict[str, Any]] = {
        "G_accept": {"predicate": "verdict == PASS"},
        "G_early_cutoff": {"predicate": "old_digest == new_digest"},
        "G_invalidate": {"predicate": "old_digest != new_digest"},
        "G_recover": {
            "predicate": "verdict == FAIL && (attempt_limit == 0 || attempt < attempt_limit) && (stagnation_limit == 0 || repeat_count < stagnation_limit)",
            "attempt_limit": "infinity" if att_lim == 0 else att_lim,
            "stagnation_limit": "infinity" if stag_lim == 0 else stag_lim,
            "unlimited_bypass": att_lim == 0 and stag_lim == 0,
        },
        "G_halt": {
            "predicate": "verdict == FAIL && ((attempt_limit > 0 && attempt >= attempt_limit) || (stagnation_limit > 0 && repeat_count >= stagnation_limit))",
        },
    }

    for sid, stream in streams_map.items():
        transitions.extend(_build_stream_transitions(stream, validated_limits))
        guards[f"G_spawn:{sid}"] = {
            "depends": list(stream["depends"]),
            "read_depends": list(stream["read_depends"]),
            "contract_depends": list(stream["contract_depends"]),
            "canonical_lock_order": list(stream["locks"]),
            "permit_demand": dict(stream["permit_demand"]),
        }

    def _pool_init(cap: int) -> str | int:
        return "infinity" if cap == 0 else cap

    permit_marking: dict[str, str | int] = {"global": _pool_init(validated_limits["max_workers"])}
    for proj in sorted(projects):
        permit_marking[f"project:{proj}"] = _pool_init(validated_limits["max_per_project"])
    for acct in sorted(accounts):
        permit_marking[f"account:{acct}"] = _pool_init(validated_limits["max_per_account"])
    custom_pools: set[str] = {
        k for k, cap in validated_limits.items() if k not in DEFAULT_LIMITS and cap > 0
    }
    for stream in streams_map.values():
        for k in stream.get("permit_demand") or {}:
            if k not in ("global", "project", "account") and validated_limits.get(k, 0) > 0:
                custom_pools.add(k)
    for pool in sorted(custom_pools):
        cap_val = _pool_init(validated_limits[pool])
        permit_marking[pool] = cap_val
        places["P_permit"]["capacities"][pool] = cap_val

    initial_marking: dict[str, Any] = {p: [] for p in REQUIRED_PLACES}
    initial_marking["P_pending"] = list(streams_map.keys())
    initial_marking["P_lock"] = [[proj, path] for proj, path in sorted(all_locks)]
    initial_marking["P_permit"] = permit_marking

    compiled: dict[str, Any] = {
        "version": "v4",
        "places": places,
        "transitions": transitions,
        "guards": guards,
        "initial_marking": initial_marking,
        "limits": validated_limits,
        "streams": streams_map,
    }
    if workspaces:
        compiled["workspaces"] = copy.deepcopy(workspaces)
    return compiled


def _resolve_dependency_graph(
    streams: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[str]], dict[str, int], list[dict[str, Any]]]:
    """Build directed precedence graph u -> v (v depends on u) across depends,
    read_depends, and contract_depends in O(V + E)."""
    errors: list[dict[str, Any]] = []
    stream_ids = set(streams.keys())

    contract_exporters: dict[str, list[str]] = collections.defaultdict(list)
    for sid, s in streams.items():
        for cname in s.get("contract_exports", []):
            contract_exporters[cname].append(sid)

    adj: dict[str, list[str]] = {sid: [] for sid in streams}
    indegree: dict[str, int] = {sid: 0 for sid in streams}
    edge_set: set[tuple[str, str]] = set()

    def _add_edge(u: str, v: str) -> None:
        if (u, v) not in edge_set:
            edge_set.add((u, v))
            adj[u].append(v)
            indegree[v] += 1

    for sid, s in streams.items():
        for field in ("depends", "read_depends"):
            for dep in s.get(field, []):
                if dep not in stream_ids:
                    errors.append(
                        {
                            "check": "acyclicity",
                            "code": "unresolved_dependency",
                            "message": f"Stream {sid!r} {field} references unknown stream {dep!r}",
                            "stream": sid,
                            "dependency": dep,
                        }
                    )
                    continue
                _add_edge(dep, sid)

        for cdep in s.get("contract_depends", []):
            if cdep in stream_ids:
                _add_edge(cdep, sid)
            elif ":" in cdep:
                src_stream, cname = cdep.split(":", 1)
                if src_stream not in stream_ids:
                    errors.append(
                        {
                            "check": "acyclicity",
                            "code": "unresolved_contract",
                            "message": f"Stream {sid!r} contract_depends {cdep!r} references unknown stream {src_stream!r}",
                            "stream": sid,
                            "contract": cdep,
                        }
                    )
                    continue
                src_exports = streams[src_stream].get("contract_exports", [])
                if src_exports and cname not in src_exports:
                    errors.append(
                        {
                            "check": "acyclicity",
                            "code": "unresolved_contract",
                            "message": f"Stream {src_stream!r} does not export contract {cname!r}",
                            "stream": sid,
                            "contract": cdep,
                        }
                    )
                    continue
                _add_edge(src_stream, sid)
            elif cdep in contract_exporters:
                for exporter in contract_exporters[cdep]:
                    _add_edge(exporter, sid)
            else:
                errors.append(
                    {
                        "check": "acyclicity",
                        "code": "unresolved_contract",
                        "message": f"Stream {sid!r} contract_depends {cdep!r} has no exporting stream",
                        "stream": sid,
                        "contract": cdep,
                    }
                )

    return adj, indegree, errors


def _find_cycle_path(adj: dict[str, list[str]], remaining: set[str]) -> list[str]:
    color: dict[str, int] = {u: 0 for u in remaining}
    parent: dict[str, str] = {}

    for start in sorted(remaining):
        if color[start] != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        color[start] = 1
        while stack:
            u, idx = stack[-1]
            nbrs = [v for v in adj[u] if v in remaining]
            if idx < len(nbrs):
                stack[-1] = (u, idx + 1)
                v = nbrs[idx]
                if color[v] == 1:
                    cycle = [v]
                    cur = u
                    while cur != v:
                        cycle.append(cur)
                        cur = parent[cur]
                    cycle.append(v)
                    cycle.reverse()
                    return cycle
                if color[v] == 0:
                    parent[v] = u
                    color[v] = 1
                    stack.append((v, 0))
            else:
                color[u] = 2
                stack.pop()
    return sorted(remaining)


def _check_acyclicity(
    streams: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], dict[str, list[str]], list[dict[str, Any]]]:
    adj, indegree, errors = _resolve_dependency_graph(streams)
    queue = collections.deque(sid for sid, deg in indegree.items() if deg == 0)
    topo: list[str] = []

    while queue:
        u = queue.popleft()
        topo.append(u)
        for v in adj[u]:
            indegree[v] -= 1
            if indegree[v] == 0:
                queue.append(v)

    if len(topo) < len(streams):
        remaining = set(streams.keys()) - set(topo)
        cycle = _find_cycle_path(adj, remaining)
        errors.append(
            {
                "check": "acyclicity",
                "code": "dependency_cycle",
                "message": f"Circular dependency detected: {' -> '.join(cycle)}",
                "cycle": cycle,
            }
        )
        return False, topo, adj, errors

    return len(errors) == 0, topo, adj, errors


def _compile_glob_tokens(pattern: str) -> list[str]:
    """Compile path glob tokens matching check-graph.sh (`P` = optional `**/`)."""
    tokens: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 3] == "**/" and (i == 0 or pattern[i - 1] == "/"):
            tokens.append("P")
            i += 3
        elif pattern[i : i + 2] == "**":
            tokens.append("G")
            i += 2
        else:
            ch = pattern[i]
            if ch == "*":
                tokens.append("S")
            elif ch == "?":
                tokens.append("Q")
            else:
                tokens.append("L" + ch)
            i += 1
    return tokens


def _patterns_overlap(pat_a: str, pat_b: str) -> bool:
    """Product-automaton glob overlap check matching check-graph.sh."""
    if pat_a == pat_b:
        return True
    if "*" not in pat_a and "?" not in pat_a and "*" not in pat_b and "?" not in pat_b:
        return False

    ta = _compile_glob_tokens(pat_a)
    tb = _compile_glob_tokens(pat_b)
    na, nb = len(ta), len(tb)
    disjoint: set[tuple[int, int, int, int]] = set()

    def _moves(tok: str | None, pos: int, pref: int) -> list[tuple[str, int, int]]:
        if tok is None:
            return []
        if tok == "P" and pref == 1:
            return [("G", pos, 1), ("L/", pos + 1, 0)]
        if pref == 0:
            if tok in ("G", "S"):
                return [(tok, pos, 0)]
            if tok == "Q":
                return [("S", pos + 1, 0)]
            if tok.startswith("L"):
                return [(tok, pos + 1, 0)]
        return []

    def _intersects(i: int, j: int, pa: int, pb: int) -> bool:
        key = (i, j, pa, pb)
        if key in disjoint:
            return False
        a = ta[i] if i < na else None
        b = tb[j] if j < nb else None
        if a is None and b is None:
            return True
        if not pa and a in ("P", "G", "S"):
            if _intersects(i + 1, j, 0, pb):
                return True
            if a == "P" and _intersects(i, j, 1, pb):
                return True
        if not pb and b in ("P", "G", "S"):
            if _intersects(i, j + 1, pa, 0):
                return True
            if b == "P" and _intersects(i, j, pa, 1):
                return True
        for ca, ia, npa in _moves(a, i, pa):
            for cb, ib, npb in _moves(b, j, pb):
                if ia == i and ib == j and npa == pa and npb == pb:
                    continue
                if (
                    ca == "G"
                    or cb == "G"
                    or ca == cb
                    or (ca == "S" and cb != "L/")
                    or (cb == "S" and ca != "L/")
                ):
                    if _intersects(ia, ib, npa, npb):
                        return True
        disjoint.add(key)
        return False

    return _intersects(0, 0, 0, 0)


def _check_lock_order_and_overlap(
    streams: dict[str, dict[str, Any]],
    topo: list[str],
    adj: dict[str, list[str]],
    acyclic: bool,
) -> tuple[bool, list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    exact_lock_owners: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    project_glob_locks: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    project_all_locks: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)

    for sid, s in streams.items():
        raw_locks = s.get("locks")
        if raw_locks is None:
            raw_locks = [[s["project"], _normalize_path(p)] for p in s.get("write", [])]
        lock_tuples: list[tuple[str, str]] = []
        for lk in raw_locks:
            if not isinstance(lk, (list, tuple)) or len(lk) != 2:
                errors.append(
                    {
                        "check": "lock_deadlock_freedom",
                        "code": "malformed_lock",
                        "message": f"Stream {sid!r} has malformed lock entry {lk!r}",
                        "stream": sid,
                    }
                )
                continue
            lock_tuples.append((str(lk[0]), _normalize_path(str(lk[1]))))

        # Verify strict canonical (project, sorted_path) lock ordering
        for i in range(1, len(lock_tuples)):
            if lock_tuples[i - 1] >= lock_tuples[i]:
                errors.append(
                    {
                        "check": "lock_deadlock_freedom",
                        "code": "non_canonical_lock_order",
                        "message": (
                            f"Stream {sid!r} violates canonical (project, path) lock order: "
                            f"{lock_tuples[i - 1]} before {lock_tuples[i]}"
                        ),
                        "stream": sid,
                    }
                )
                break

        for proj, path in set(lock_tuples):
            exact_lock_owners[(proj, path)].append(sid)
            project_all_locks[proj].append((sid, path))
            if "*" in path or "?" in path:
                project_glob_locks[proj].append((sid, path))

    # Bitset transitive reachability over DAG in reverse topological order
    idx_of = {sid: i for i, sid in enumerate(streams.keys())}
    reach: dict[str, int] = {sid: 0 for sid in streams}
    if acyclic:
        for u in reversed(topo):
            bits = 0
            for v in adj[u]:
                bits |= (1 << idx_of[v]) | reach[v]
            reach[u] = bits
    else:
        for u in streams:
            seen = 0
            q = collections.deque(adj[u])
            while q:
                curr = q.popleft()
                bit = 1 << idx_of[curr]
                if not (seen & bit):
                    seen |= bit
                    q.extend(adj[curr])
            reach[u] = seen

    reported_pairs: set[tuple[str, str, str, str]] = set()

    # Exact-path fast path: O(V * L)
    for (proj, path), owners in sorted(exact_lock_owners.items()):
        if len(owners) < 2:
            continue
        for i in range(len(owners)):
            u = owners[i]
            u_bit = 1 << idx_of[u]
            for j in range(i + 1, len(owners)):
                v = owners[j]
                v_bit = 1 << idx_of[v]
                if not (reach[u] & v_bit) and not (reach[v] & u_bit):
                    pair_key = (min(u, v), max(u, v), proj, path)
                    reported_pairs.add(pair_key)
                    errors.append(
                        {
                            "check": "lock_deadlock_freedom",
                            "code": "concurrent_write_overlap",
                            "message": (
                                f"Concurrent sibling streams {u!r} and {v!r} overlap on "
                                f"write lock ({proj!r}, {path!r}) with no dependency ordering"
                            ),
                            "streams": [u, v],
                            "project": proj,
                            "path": path,
                        }
                    )

    # Glob-pattern overlap check only for projects containing glob write locks
    for proj, glob_entries in sorted(project_glob_locks.items()):
        all_entries = project_all_locks[proj]
        for u, gpat in glob_entries:
            u_bit = 1 << idx_of[u]
            for v, other_pat in all_entries:
                if u == v:
                    continue
                v_bit = 1 << idx_of[v]
                if (reach[u] & v_bit) or (reach[v] & u_bit):
                    continue
                pair_key = (min(u, v), max(u, v), proj, f"{min(gpat, other_pat)}|{max(gpat, other_pat)}")
                if pair_key in reported_pairs or (min(u, v), max(u, v), proj, gpat) in reported_pairs:
                    continue
                if _patterns_overlap(gpat, other_pat):
                    reported_pairs.add(pair_key)
                    errors.append(
                        {
                            "check": "lock_deadlock_freedom",
                            "code": "concurrent_write_overlap",
                            "message": (
                                f"Concurrent sibling streams {u!r} ({gpat!r}) and {v!r} ({other_pat!r}) "
                                f"overlap in project {proj!r} with no dependency ordering"
                            ),
                            "streams": [u, v],
                            "project": proj,
                            "paths": [gpat, other_pat],
                        }
                    )

    return len(errors) == 0, errors


def _check_permit_starvation(
    streams: dict[str, dict[str, Any]],
    limits: dict[str, Any],
) -> tuple[bool, list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    try:
        valid_limits = validate_limits(limits)
    except ValidationError as exc:
        errors.append(
            {
                "check": "permit_starvation",
                "code": exc.code,
                "message": exc.message,
                **({"details": exc.details} if exc.details else {}),
            }
        )
        return False, errors

    for sid, s in streams.items():
        demand = s.get("permit_demand", {"global": 1, "project": 1, "account": 1})
        if not isinstance(demand, dict):
            errors.append(
                {
                    "check": "permit_starvation",
                    "code": "invalid_demand",
                    "message": f"Stream {sid!r} permit_demand must be a dict",
                    "stream": sid,
                }
            )
            continue

        for pool_raw, req in demand.items():
            pool = DEMAND_KEY_ALIASES.get(str(pool_raw), str(pool_raw))
            if not _is_valid_nonneg_int(req):
                errors.append(
                    {
                        "check": "permit_starvation",
                        "code": "invalid_demand",
                        "message": f"Stream {sid!r} pool {pool!r} demand must be int >= 0, got {req!r}",
                        "stream": sid,
                        "pool": pool,
                    }
                )
                continue

            limit_key = POOL_TO_LIMIT_KEY.get(pool, pool)
            cap = valid_limits.get(limit_key, 0)
            # 0 == unlimited (infinity-capacity bypass)
            if cap == 0:
                continue
            if req > cap:
                errors.append(
                    {
                        "check": "permit_starvation",
                        "code": "permit_starvation",
                        "message": (
                            f"Stream {sid!r} demands {req} token(s) from pool {pool!r} "
                            f"({limit_key}={cap}), exceeding finite capacity"
                        ),
                        "stream": sid,
                        "pool": pool,
                        "demand": req,
                        "capacity": cap,
                    }
                )

    return len(errors) == 0, errors


def _transition_token_deltas(
    t: dict[str, Any],
) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    """Compute net (output - input) lock and permit token deltas for a transition."""
    lock_delta: dict[tuple[str, str], int] = {}
    for lk in t.get("outputs", {}).get("P_lock", []):
        key = (str(lk[0]), str(lk[1]))
        lock_delta[key] = lock_delta.get(key, 0) + 1
    for lk in t.get("inputs", {}).get("P_lock", []):
        key = (str(lk[0]), str(lk[1]))
        lock_delta[key] = lock_delta.get(key, 0) - 1
    lock_delta = {k: v for k, v in lock_delta.items() if v != 0}

    permit_delta: dict[str, int] = {}
    for pk, pv in t.get("outputs", {}).get("P_permit", {}).items():
        permit_delta[pk] = permit_delta.get(pk, 0) + pv
    for pk, pv in t.get("inputs", {}).get("P_permit", {}).items():
        permit_delta[pk] = permit_delta.get(pk, 0) - pv
    permit_delta = {k: v for k, v in permit_delta.items() if v != 0}

    return lock_delta, permit_delta


def _add_token_delta(base: dict[Any, int], delta: dict[Any, int]) -> dict[Any, int]:
    """Return base + delta with zero entries pruned."""
    if not delta:
        return dict(base)
    merged = dict(base)
    for k, v in delta.items():
        nv = merged.get(k, 0) + v
        if nv == 0:
            merged.pop(k, None)
        else:
            merged[k] = nv
    return merged


def _check_sink_reachability_and_invariants(
    net: dict[str, Any],
) -> tuple[bool, list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    places = net.get("places", {})
    missing_places = [p for p in REQUIRED_PLACES if p not in places]
    if missing_places:
        errors.append(
            {
                "check": "sink_reachability_and_t_invariant",
                "code": "missing_places",
                "message": f"Net missing required places: {missing_places}",
                "missing": missing_places,
            }
        )
        return False, errors

    streams = net.get("streams", {})
    transitions = net.get("transitions", [])
    invalidate_ts = [
        t for t in transitions if t.get("id") == "T_invalidate" or t.get("kind") == "contract_invalidate"
    ]
    if not invalidate_ts:
        errors.append(
            {
                "check": "sink_reachability_and_t_invariant",
                "code": "invalid_t_invalidate",
                "message": "Net is missing required T_invalidate transition",
            }
        )
    else:
        for inv_t in invalidate_ts:
            inv_in = inv_t.get("inputs") or {}
            inv_out = inv_t.get("outputs") or {}
            if (
                "P_contract" not in inv_in
                or "P_contract" not in inv_out
                or inv_t.get("guard") != "G_invalidate"
            ):
                errors.append(
                    {
                        "check": "sink_reachability_and_t_invariant",
                        "code": "invalid_t_invalidate",
                        "message": (
                            f"T_invalidate transition {inv_t.get('id')!r} must consume/produce P_contract "
                            "and enforce guard G_invalidate"
                        ),
                        "transition": inv_t.get("id"),
                    }
                )
    by_stream: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for t in transitions:
        sid = t.get("stream")
        if sid is not None:
            by_stream[sid].append(t)

    for sid in streams:
        st_transitions = by_stream.get(sid, [])
        place_adj: dict[str, list[tuple[str, dict[str, Any]]]] = collections.defaultdict(list)
        spawn_t: dict[str, Any] | None = None

        for t in st_transitions:
            in_places = [p for p in t.get("inputs", {}) if p not in ("P_lock", "P_permit", "P_contract")]
            out_places = [p for p in t.get("outputs", {}) if p not in ("P_lock", "P_permit", "P_contract")]
            for ip in in_places:
                for op in out_places:
                    place_adj[ip].append((op, t))
            if t.get("kind") in ("spawn", "dispatch") or "P_pending" in t.get("inputs", {}):
                spawn_t = t

        if spawn_t is None:
            errors.append(
                {
                    "check": "sink_reachability_and_t_invariant",
                    "code": "missing_spawn",
                    "message": f"Stream {sid!r} has no spawn transition",
                    "stream": sid,
                }
            )
            continue

        # Potential-function BFS across all reachable places and transitions/edges:
        # Token conservation holds across ALL reachable paths and elementary cycles
        # (including retry and compensate paths) iff:
        #   1) Every reachable edge (curr --t--> nxt) satisfies Phi(curr) + Delta(t) == Phi(nxt), and
        #   2) Every reachable terminal sink s satisfies Phi(s) == ({}, {}).
        visited_places: dict[str, tuple[dict[tuple[str, str], int], dict[str, int]]] = {
            "P_pending": ({}, {})
        }
        q = collections.deque(["P_pending"])
        reported_lock_edges: set[tuple[str, str, str]] = set()
        reported_permit_edges: set[tuple[str, str, str]] = set()

        while q:
            curr = q.popleft()
            cur_locks, cur_permits = visited_places[curr]
            for nxt, t in place_adj.get(curr, ()):
                t_lock_delta, t_permit_delta = _transition_token_deltas(t)
                exp_locks = _add_token_delta(cur_locks, t_lock_delta)
                exp_permits = _add_token_delta(cur_permits, t_permit_delta)
                if nxt not in visited_places:
                    visited_places[nxt] = (exp_locks, exp_permits)
                    q.append(nxt)
                else:
                    existing_locks, existing_permits = visited_places[nxt]
                    tid = str(t.get("id") or f"{curr}->{nxt}")
                    edge_key = (curr, nxt, tid)
                    if exp_locks != existing_locks and edge_key not in reported_lock_edges:
                        reported_lock_edges.add(edge_key)
                        errors.append(
                            {
                                "check": "sink_reachability_and_t_invariant",
                                "code": "lock_t_invariant_violation",
                                "message": (
                                    f"Stream {sid!r} transition {tid!r} ({curr} -> {nxt}) violates lock T-invariant "
                                    f"across alternate/cycle path: expected_net={existing_locks} != actual_net={exp_locks}"
                                ),
                                "stream": sid,
                                "transition": tid,
                                "from_place": curr,
                                "to_place": nxt,
                            }
                        )
                    if exp_permits != existing_permits and edge_key not in reported_permit_edges:
                        reported_permit_edges.add(edge_key)
                        errors.append(
                            {
                                "check": "sink_reachability_and_t_invariant",
                                "code": "permit_t_invariant_violation",
                                "message": (
                                    f"Stream {sid!r} transition {tid!r} ({curr} -> {nxt}) violates permit T-invariant "
                                    f"across alternate/cycle path: expected_net={existing_permits} != actual_net={exp_permits}"
                                ),
                                "stream": sid,
                                "transition": tid,
                                "from_place": curr,
                                "to_place": nxt,
                            }
                        )

        if "P_landed" not in visited_places:
            errors.append(
                {
                    "check": "sink_reachability_and_t_invariant",
                    "code": "unreachable_happy_sink",
                    "message": f"Stream {sid!r} has no path from P_pending to P_landed",
                    "stream": sid,
                }
            )
        if "P_failed" not in visited_places and "P_compensated" not in visited_places:
            errors.append(
                {
                    "check": "sink_reachability_and_t_invariant",
                    "code": "unreachable_abort_sink",
                    "message": f"Stream {sid!r} has no abort path to P_failed or P_compensated",
                    "stream": sid,
                }
            )

        # Detect dead-end intermediate places: every reachable place must be able to reach a terminal sink
        terminal_sinks = ("P_landed", "P_failed", "P_compensated")
        rev_adj: dict[str, list[str]] = collections.defaultdict(list)
        for src_p, edges in place_adj.items():
            for dst_p, _ in edges:
                rev_adj[dst_p].append(src_p)
        can_reach_sink: set[str] = {s for s in terminal_sinks if s in visited_places}
        rq = collections.deque(can_reach_sink)
        while rq:
            cur_p = rq.popleft()
            for prev_p in rev_adj.get(cur_p, ()):
                if prev_p in visited_places and prev_p not in can_reach_sink:
                    can_reach_sink.add(prev_p)
                    rq.append(prev_p)
        for p in sorted(visited_places):
            if p not in can_reach_sink:
                errors.append(
                    {
                        "check": "sink_reachability_and_t_invariant",
                        "code": "dead_end_place",
                        "message": f"Stream {sid!r} reachable place {p!r} cannot reach any terminal sink",
                        "stream": sid,
                        "place": p,
                    }
                )

        # Verify T-invariant conservation (net_delta == 0) on every reachable terminal sink
        for sink in terminal_sinks:
            if sink not in visited_places:
                continue
            net_locks, net_permits = visited_places[sink]
            if net_locks:
                errors.append(
                    {
                        "check": "sink_reachability_and_t_invariant",
                        "code": "lock_t_invariant_violation",
                        "message": (
                            f"Stream {sid!r} terminal {sink} violates lock T-invariant: "
                            f"net_delta={net_locks}"
                        ),
                        "stream": sid,
                        "sink": sink,
                    }
                )
            if net_permits:
                errors.append(
                    {
                        "check": "sink_reachability_and_t_invariant",
                        "code": "permit_t_invariant_violation",
                        "message": (
                            f"Stream {sid!r} terminal {sink} violates permit T-invariant: "
                            f"net_delta={net_permits}"
                        ),
                        "stream": sid,
                        "sink": sink,
                    }
                )

    return len(errors) == 0, errors


def verify_net(net: dict[str, Any]) -> dict[str, Any]:
    """Run all 4 polynomial structural soundness checks on a compiled CWF-net."""
    t0 = time.perf_counter()
    if not isinstance(net, dict) or not isinstance(net.get("streams"), dict):
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "checks": {
                "acyclicity": False,
                "lock_deadlock_freedom": False,
                "permit_starvation": False,
                "sink_reachability_and_t_invariant": False,
            },
            "errors": [{"code": "malformed_net", "message": "Net must be a dict with 'streams' map"}],
        }

    streams = net["streams"]
    limits = net.get("limits", {})

    ok1, topo, adj, err1 = _check_acyclicity(streams)
    ok2, err2 = _check_lock_order_and_overlap(streams, topo, adj, acyclic=ok1)
    ok3, err3 = _check_permit_starvation(streams, limits)
    ok4, err4 = _check_sink_reachability_and_invariants(net)

    errors = err1 + err2 + err3 + err4
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "ok": ok1 and ok2 and ok3 and ok4,
        "elapsed_ms": elapsed_ms,
        "checks": {
            "acyclicity": ok1,
            "lock_deadlock_freedom": ok2,
            "permit_starvation": ok3,
            "sink_reachability_and_t_invariant": ok4,
        },
        "errors": errors,
    }


def eval_early_cutoff(old_digest: str, new_digest: str) -> dict[str, Any]:
    """Evaluate contract digest change for early-cutoff vs downstream invalidation."""
    if not isinstance(old_digest, str) or not old_digest.strip():
        raise ValidationError("invalid_digest", "old_digest must be a non-empty string")
    if not isinstance(new_digest, str) or not new_digest.strip():
        raise ValidationError("invalid_digest", "new_digest must be a non-empty string")
    if old_digest.strip() == new_digest.strip():
        return {"transition": "T_early_cutoff", "invalidate": False}
    return {"transition": "T_invalidate", "invalidate": True}


def extend_net(
    net: dict[str, Any],
    add_edges: list[str | tuple[str, str]] | None = None,
    add_locks: list[str | tuple[str, str, str]] | None = None,
    add_streams: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Dynamically extend a compiled CWF-net with edges (`u:v`) and/or locks
    (`stream:project:path`), re-running all 4 soundness checks fail-closed.
    """
    if not isinstance(net, dict) or not isinstance(net.get("streams"), dict):
        raise ValidationError("malformed_net", "Invalid CWF-net structure")

    candidate = copy.deepcopy(net)
    streams: dict[str, dict[str, Any]] = candidate["streams"]
    raw_workspaces = candidate.get("workspaces")
    workspaces: dict[str, dict[str, str]] | None = (
        raw_workspaces if isinstance(raw_workspaces, dict) and raw_workspaces else None
    )
    newly_constrained: set[str] = set()

    for raw_stream in add_streams or []:
        if not isinstance(raw_stream, dict):
            raise ValidationError("invalid_stream", f"Stream spec must be a JSON object, got {raw_stream!r}")
        norm = _normalize_stream(raw_stream, workspaces=workspaces)
        sid = norm["id"]
        if sid in streams:
            raise ValidationError("duplicate_stream", f"Stream {sid!r} already exists in net", {"id": sid})
        streams[sid] = norm
        newly_constrained.add(sid)

    for edge in add_edges or []:
        if isinstance(edge, str):
            parts = edge.split(":", 1)
            if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
                raise ValidationError(
                    "invalid_edge",
                    f"Edge must have format 'u:v', got {edge!r}",
                )
            u, v = parts[0].strip(), parts[1].strip()
        elif isinstance(edge, (tuple, list)) and len(edge) == 2:
            u, v = str(edge[0]).strip(), str(edge[1]).strip()
        else:
            raise ValidationError("invalid_edge", f"Malformed edge spec: {edge!r}")

        if u not in streams:
            raise ValidationError("unknown_stream", f"Edge source stream {u!r} not in net")
        if v not in streams:
            raise ValidationError("unknown_stream", f"Edge target stream {v!r} not in net")
        if u not in streams[v]["depends"]:
            streams[v]["depends"].append(u)
            newly_constrained.add(v)

    for lock_spec in add_locks or []:
        if isinstance(lock_spec, str):
            parts = lock_spec.split(":", 2)
            if len(parts) != 3 or not all(p.strip() for p in parts):
                raise ValidationError(
                    "invalid_lock",
                    f"Lock must have format 'stream:project:path', got {lock_spec!r}",
                )
            sid, proj, raw_path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        elif isinstance(lock_spec, (tuple, list)) and len(lock_spec) == 3:
            sid, proj, raw_path = str(lock_spec[0]).strip(), str(lock_spec[1]).strip(), str(lock_spec[2]).strip()
        else:
            raise ValidationError("invalid_lock", f"Malformed lock spec: {lock_spec!r}")

        if sid not in streams:
            raise ValidationError("unknown_stream", f"Lock stream {sid!r} not in net")
        _validate_identifier(proj, "project")
        norm_path = _normalize_path(raw_path)
        lock_set = {(lk[0], lk[1]) for lk in streams[sid].get("locks", [])}
        if (proj, norm_path) not in lock_set:
            newly_constrained.add(sid)
        lock_set.add((proj, norm_path))
        streams[sid]["locks"] = [[p, path] for p, path in sorted(lock_set)]
        if proj == streams[sid]["project"] and norm_path not in streams[sid]["write"]:
            streams[sid]["write"].append(norm_path)

    recompiled = compile_net(
        list(streams.values()),
        limits=candidate.get("limits"),
        workspaces=workspaces,
    )
    for meta_key, meta_val in candidate.items():
        if meta_key not in recompiled:
            recompiled[meta_key] = copy.deepcopy(meta_val)
    report = verify_net(recompiled)
    if not report["ok"]:
        raise VerificationError(
            "extension_rejected",
            "Dynamic extension rejected: CWF-net failed soundness verification",
            {"report": report},
        )
    report["newly_constrained_streams"] = sorted(newly_constrained)
    return recompiled, report


def atomic_write_json(path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to `path` via tempfile + fsync + os.replace."""
    _common_atomic_write_json(
        path,
        payload,
        indent=2,
        sort_keys=False,
        mode=0o600,
        resolve_path=True,
    )


def _parse_limits_json_arg(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError("invalid_limits", f"Malformed --limits-json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("invalid_limits", "--limits-json must decode to a JSON object")
    return parsed


def _cmd_compile(args: argparse.Namespace) -> int:
    plan = parse_plan(args.plan, workspaces_path=args.workspaces)
    limits = _parse_limits_json_arg(args.limits_json)
    net = compile_net(plan, limits=limits)
    if args.out:
        atomic_write_json(args.out, net)
    else:
        print(json.dumps(net, indent=2))
    return EXIT_OK


def _cmd_check(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    try:
        plan = parse_plan(args.plan, workspaces_path=args.workspaces)
        limits = _parse_limits_json_arg(args.limits_json)
        net = compile_net(plan, limits=limits)
        report = verify_net(net)
        report["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        print(json.dumps(report, indent=2))
        return EXIT_OK if report["ok"] else EXIT_VIOLATION
    except V4NetError as exc:
        report = {
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "checks": {
                "acyclicity": False,
                "lock_deadlock_freedom": False,
                "permit_starvation": False,
                "sink_reachability_and_t_invariant": False,
            },
            "errors": [exc.to_dict()],
        }
        print(json.dumps(report, indent=2))
        return EXIT_VIOLATION


def _cmd_eval_cutoff(args: argparse.Namespace) -> int:
    result = eval_early_cutoff(args.old_digest, args.new_digest)
    print(json.dumps(result))
    return EXIT_OK


def _cmd_extend(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    net_path = Path(args.net)
    if not net_path.is_file():
        raise ValidationError("missing_net", f"Net file not found: {net_path}")
    try:
        net = json.loads(net_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError("malformed_net", f"Invalid net JSON: {exc}") from exc

    add_streams: list[dict[str, Any]] = []
    for raw_prop in getattr(args, "propose_stream", None) or []:
        prop_path = Path(raw_prop)
        prop_text = prop_path.read_text(encoding="utf-8") if prop_path.is_file() else raw_prop
        try:
            parsed_prop = json.loads(prop_text)
        except json.JSONDecodeError as exc:
            raise ValidationError("invalid_proposal_json", f"Invalid --propose-stream JSON: {exc}") from exc
        items = parsed_prop if isinstance(parsed_prop, list) else [parsed_prop]
        for item in items:
            if not isinstance(item, dict):
                raise ValidationError("invalid_proposal", "--propose-stream entry must be a JSON object")
            norm_item = dict(item)
            if "stream_id" in norm_item and "id" not in norm_item:
                norm_item["id"] = norm_item.pop("stream_id")
            if "write_paths" in norm_item and "write" not in norm_item:
                norm_item["write"] = norm_item.pop("write_paths")
            if "depends_on" in norm_item and "depends" not in norm_item:
                norm_item["depends"] = norm_item.pop("depends_on")
            add_streams.append(norm_item)

    for raw_json in args.add_stream_json or []:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValidationError("invalid_stream", f"Malformed --add-stream-json: {exc}") from exc
        if isinstance(parsed, dict):
            add_streams.append(parsed)
        elif isinstance(parsed, list):
            add_streams.extend(parsed)
        else:
            raise ValidationError("invalid_stream", "--add-stream-json must decode to a JSON object or array")
    if args.add_plan:
        plan_data = parse_plan(args.add_plan, workspaces=net.get("workspaces") or None)
        add_streams.extend(plan_data["streams"])

    try:
        updated, report = extend_net(
            net,
            add_edges=args.add_edge or [],
            add_locks=args.add_lock or [],
            add_streams=add_streams,
        )
    except VerificationError as exc:
        report = exc.details.get("report", {"ok": False, "errors": [exc.to_dict()]})
        report["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        print(json.dumps(report, indent=2))
        return EXIT_VIOLATION

    atomic_write_json(net_path, updated)
    report["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    print(json.dumps(report, indent=2))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v4-net.py",
        description="Workflow v4 Colored Workflow Net (CWF-net) compiler and polynomial soundness verifier.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_compile = sub.add_parser("compile", help="Compile plan into a CWF-net JSON document")
    p_compile.add_argument("--plan", required=True, help="Path to key:value or JSON plan file")
    p_compile.add_argument("--workspaces", help="Optional path to v2-workspace.py workspaces.json")
    p_compile.add_argument("--limits-json", help="Optional JSON object of execution limits (0 = unlimited)")
    p_compile.add_argument("--out", help="Output path (atomic write); defaults to stdout")
    p_compile.set_defaults(func=_cmd_compile)

    p_check = sub.add_parser("check", help="Compile and run all 4 polynomial soundness checks")
    p_check.add_argument("--plan", required=True, help="Path to key:value or JSON plan file")
    p_check.add_argument("--workspaces", help="Optional path to v2-workspace.py workspaces.json")
    p_check.add_argument("--limits-json", help="Optional JSON object of execution limits (0 = unlimited)")
    p_check.set_defaults(func=_cmd_check)

    p_cutoff = sub.add_parser("eval-cutoff", help="Evaluate early-cutoff vs invalidation from contract digests")
    p_cutoff.add_argument("--old-digest", required=True, help="Previous contract digest")
    p_cutoff.add_argument("--new-digest", required=True, help="New contract digest")
    p_cutoff.set_defaults(func=_cmd_eval_cutoff)

    p_extend = sub.add_parser("extend", help="Dynamically extend a CWF-net fail-closed")
    p_extend.add_argument("--net", required=True, help="Path to compiled CWF-net JSON file")
    p_extend.add_argument("--add-edge", action="append", default=[], help="Directed edge 'u:v' (v depends on u)")
    p_extend.add_argument(
        "--add-lock",
        action="append",
        default=[],
        help="Write lock 'stream:project:path'",
    )
    p_extend.add_argument(
        "--add-stream-json",
        action="append",
        default=[],
        help="JSON object (or array) describing new stream(s) to add",
    )
    p_extend.add_argument(
        "--add-plan",
        default=None,
        help="Path to key:value or JSON plan file containing new stream(s) to add",
    )
    p_extend.add_argument(
        "--propose-stream",
        action="append",
        default=[],
        help="Worker-proposed stream spec (JSON string or path to JSON file) validated fail-closed",
    )
    p_extend.set_defaults(func=_cmd_extend)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except V4NetError as exc:
        print(json.dumps({"ok": False, "errors": [exc.to_dict()]}, indent=2))
        return EXIT_VIOLATION


if __name__ == "__main__":
    sys.exit(main())
