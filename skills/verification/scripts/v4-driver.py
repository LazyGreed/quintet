#!/usr/bin/env python3
"""Workflow v4 Colored Workflow Net (CWF-net) orchestration driver (ADR 0010).

Pure Python 3 stdlib only. Integrates `v4-net.py` (compiler + polynomial
soundness verifier + early-cutoff evaluator) and `v4-ledger.py` (event-sourced
flock-locked marking ledger + crash replay) with zero duplicated net/ledger logic.
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import (  # noqa: E402
    atomic_write_json as _common_atomic_write_json,
    clean_git_env as _clean_git_env,
    format_utc_iso8601 as _format_utc_iso8601,
    parse_utc_iso8601 as _parse_utc_iso8601,
)

NET_FILENAME = "net.json"
LEDGER_NET_FILENAME = "ledger-net.json"
DEFAULT_MECH_TIMEOUT_SEC = 300

_V2_WORKSPACE_SCRIPT = _SCRIPTS_DIR / "v2-workspace.py"
_WORKTREE_PLACEMENT_SCRIPT = _SCRIPTS_DIR / "worktree-placement.py"
_V2_CONTRACT_SCRIPT = _SCRIPTS_DIR / "v2-contract.py"
_V2_GATE_SCRIPT = _SCRIPTS_DIR / "v2-gate.py"


def _load_sibling(module_name: str, filename: str) -> Any:
    path = _SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load sibling module: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


v4_net = _load_sibling("v4_net", "v4-net.py")
v4_ledger = _load_sibling("v4_ledger", "v4-ledger.py")


class DriverError(Exception):
    """Domain error raised on fail-closed driver validation or transition failures."""

    def __init__(self, message: str, code: int = 1, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload


def _run_subprocess(cmd: list[str], *, cwd: str | Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        errors="surrogateescape",
    )


def _run_git(
    repo: str | Path,
    *args: str,
    check: bool = True,
    binary: bool = False,
) -> subprocess.CompletedProcess[Any]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_clean_git_env(),
        capture_output=True,
        text=not binary,
        errors=None if binary else "surrogateescape",
    )
    if check and proc.returncode != 0:
        err = proc.stderr if not binary else os.fsdecode(proc.stderr)
        out = proc.stdout if not binary else os.fsdecode(proc.stdout)
        detail = (err or out).strip()
        raise DriverError(f"git {' '.join(args)} in {repo} failed: {detail}", code=1)
    return proc


def _paths_overlap(path_a: str, path_b: str) -> bool:
    try:
        common = os.path.commonpath([path_a, path_b])
    except ValueError:
        return False
    return common == path_a or common == path_b


def _sanitize_task_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip(".-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"v4-{cleaned}" if cleaned else "v4task"
    return cleaned[:80]


def _parse_base_spec(
    repo_root: str,
    base_spec: str | None,
    *,
    default_branch: str | None = None,
) -> tuple[str, str]:
    """Resolve `(base_branch, base_sha)` for a real git repo."""
    if base_spec and "@" in base_spec:
        branch, _, raw_sha = base_spec.rpartition("@")
        branch = branch.strip()
        raw_sha = raw_sha.strip()
        if not branch or not raw_sha:
            raise DriverError(f"invalid --base branch@sha: {base_spec!r}", code=2)
        sha = _run_git(
            repo_root, "rev-parse", "--verify", "--end-of-options", f"{raw_sha}^{{commit}}"
        ).stdout.strip()
        return branch, sha

    if base_spec:
        ref_proc = _run_git(
            repo_root, "show-ref", "--verify", "--hash", f"refs/heads/{base_spec}", check=False
        )
        if ref_proc.returncode == 0 and ref_proc.stdout.strip():
            return base_spec, ref_proc.stdout.strip()
        sha = _run_git(
            repo_root, "rev-parse", "--verify", "--end-of-options", f"{base_spec}^{{commit}}"
        ).stdout.strip()
        branch = default_branch
        if not branch:
            sym = _run_git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
            branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "main"
        return branch, sha

    branch = default_branch
    if not branch:
        sym = _run_git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "main"
    ref_proc = _run_git(
        repo_root, "show-ref", "--verify", "--hash", f"refs/heads/{branch}", check=False
    )
    if ref_proc.returncode == 0 and ref_proc.stdout.strip():
        return branch, ref_proc.stdout.strip()
    sha = _run_git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip()
    return branch, sha


def _worktree_checked_out_branch(repo_root: str, target_branch: str) -> tuple[bool, str | None]:
    """Inspect `git worktree list --porcelain -z` for `target_branch`.

    Returns `(primary_on_target, other_worktree_on_target)`.
    """
    repo_real = os.path.realpath(repo_root)
    proc = _run_git(repo_real, "worktree", "list", "--porcelain", "-z", binary=True)
    raw = proc.stdout.rstrip(b"\0")
    target_ref = f"refs/heads/{target_branch}"
    primary_on_target = False
    other_wt: str | None = None
    if not raw:
        return False, None
    for record in raw.split(b"\0\0"):
        fields: dict[str, str] = {}
        for item in record.split(b"\0"):
            text = os.fsdecode(item)
            key, _, val = text.partition(" ")
            fields[key] = val
        wt_path = fields.get("worktree")
        if not wt_path or "prunable" in fields or "bare" in fields:
            continue
        if fields.get("branch") == target_ref:
            wt_real = os.path.realpath(wt_path)
            if wt_real == repo_real:
                primary_on_target = True
            else:
                other_wt = wt_real
    return primary_on_target, other_wt


_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_JOIN_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?`?JOIN;\s*(.+?)\s*`?$", re.MULTILINE)


def _cleanup_spawn_worktree(repo_root: str, wt_path: str | None, branch: str | None) -> None:
    """Best-effort cleanup of a newly created worktree and branch after a failed spawn."""
    if wt_path:
        _run_git(repo_root, "worktree", "remove", "--force", wt_path, check=False)
        if os.path.exists(wt_path):
            shutil.rmtree(wt_path, ignore_errors=True)
    if branch:
        _run_git(repo_root, "branch", "-D", branch, check=False)
    _run_git(repo_root, "worktree", "prune", check=False)


def _parse_join_verdict_text(
    text: str,
    *,
    source: str,
    default_project: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse one or more Vera JOIN verdict lines from text."""
    verdicts: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    matches = _JOIN_LINE_RE.findall(text)
    if not matches:
        errors.append(
            {
                "reason": "invalid_join_verdict",
                "source": source,
                "detail": "no JOIN verdict line found",
            }
        )
        return verdicts, errors

    for line_idx, body in enumerate(matches, start=1):
        fields: dict[str, str] = {}
        bad_field: str | None = None
        for raw_seg in body.split(";"):
            seg = raw_seg.strip()
            if not seg:
                continue
            m = re.match(r"^([A-Z_]+):?\s+(.+)$", seg)
            if not m:
                bad_field = f"malformed segment {seg!r}"
                break
            key, val = m.group(1), m.group(2).strip()
            if key in fields:
                bad_field = f"duplicate field {key!r}"
                break
            fields[key] = val
        if bad_field is not None:
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": bad_field,
                }
            )
            continue

        missing = [k for k in ("VERDICT", "INTEGRATION_REF", "BASE", "INPUT_REFS") if k not in fields]
        if missing:
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": f"missing required JOIN fields: {', '.join(missing)}",
                }
            )
            continue

        status = fields["VERDICT"].strip()
        if status not in ("PASS", "FAIL", "NOT RUN", "BLOCKED"):
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": f"invalid VERDICT value {status!r}",
                }
            )
            continue

        iref = fields["INTEGRATION_REF"].strip()
        int_branch, sep, int_sha = iref.rpartition("@")
        if not sep or not int_branch or not _SHA_RE.fullmatch(int_sha):
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": f"malformed INTEGRATION_REF {iref!r}",
                }
            )
            continue

        base = fields["BASE"].strip()
        if not _SHA_RE.fullmatch(base):
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": f"malformed BASE {base!r}",
                }
            )
            continue

        raw_inputs = [item.strip() for item in fields["INPUT_REFS"].split(",") if item.strip()]
        input_refs: dict[str, str] = {}
        input_err: str | None = None
        if not raw_inputs:
            input_err = "empty INPUT_REFS"
        else:
            for item in raw_inputs:
                if "=" not in item:
                    input_err = f"malformed INPUT_REFS entry {item!r}"
                    break
                sid_part, _, ref_part = item.partition("=")
                sid_clean = sid_part.strip()
                ref_clean = ref_part.strip()
                if not sid_clean or not ref_clean:
                    input_err = f"malformed INPUT_REFS entry {item!r}"
                    break
                if "@" in ref_clean:
                    _, _, ref_sha_part = ref_clean.rpartition("@")
                else:
                    ref_sha_part = ref_clean
                if not _SHA_RE.fullmatch(ref_sha_part):
                    input_err = f"invalid SHA in INPUT_REFS entry {item!r}"
                    break
                if sid_clean in input_refs:
                    input_err = f"duplicate stream {sid_clean!r} in INPUT_REFS"
                    break
                input_refs[sid_clean] = ref_clean
        if input_err is not None:
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": source,
                    "line": line_idx,
                    "detail": input_err,
                }
            )
            continue

        contract_digests: dict[str, str] | None = None
        if "CONTRACT_DIGESTS" in fields:
            raw_cd = fields["CONTRACT_DIGESTS"].strip()
            if raw_cd.lower() == "none":
                contract_digests = {}
            else:
                contract_digests = {}
                cd_err: str | None = None
                for item in (part.strip() for part in raw_cd.split(",") if part.strip()):
                    if "=" not in item:
                        cd_err = f"malformed CONTRACT_DIGESTS entry {item!r}"
                        break
                    sid_part, _, dig_part = item.partition("=")
                    sid_clean = sid_part.strip()
                    dig_clean = dig_part.strip().lower()
                    if not sid_clean or not _SHA256_RE.fullmatch(dig_clean):
                        cd_err = f"invalid digest in CONTRACT_DIGESTS entry {item!r}"
                        break
                    if sid_clean in contract_digests:
                        cd_err = f"duplicate stream {sid_clean!r} in CONTRACT_DIGESTS"
                        break
                    contract_digests[sid_clean] = dig_clean
                if cd_err is not None or not contract_digests:
                    errors.append(
                        {
                            "reason": "invalid_join_verdict",
                            "source": source,
                            "line": line_idx,
                            "detail": cd_err or "empty CONTRACT_DIGESTS",
                        }
                    )
                    continue

        project = fields.get("PROJECT") or default_project
        verdicts.append(
            {
                "source": source,
                "project": project,
                "verdict": status,
                "integration_ref": iref,
                "integration_branch": int_branch,
                "integration_sha_raw": int_sha.lower(),
                "base": base.lower(),
                "input_refs": input_refs,
                "contract_digests": contract_digests,
            }
        )

    return verdicts, errors


def _split_tagged_path(raw: str) -> tuple[str | None, Path]:
    if "=" in raw:
        tag, _, rest = raw.partition("=")
        if tag and "/" not in tag and "\\" not in tag and not os.path.exists(raw):
            return tag.strip(), Path(rest.strip())
    return None, Path(raw)


def _load_join_verdicts(
    state_dir: Path,
    explicit_paths: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[tuple[str | None, Path]] = []
    if explicit_paths:
        for raw in explicit_paths:
            entries.append(_split_tagged_path(raw))
    else:
        for name in ("join-verdict.txt", "join-verdicts.txt"):
            cand = state_dir / name
            if cand.is_file():
                entries.append((None, cand))
        verdicts_dir = state_dir / "verdicts"
        if verdicts_dir.is_dir():
            for cand in sorted(verdicts_dir.iterdir()):
                if cand.is_file() and cand.suffix in (".txt", ".md"):
                    entries.append((None, cand))

    parsed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for tag, path in entries:
        if not path.is_file():
            errors.append(
                {
                    "reason": "missing_join_verdict_file",
                    "source": str(path),
                    "detail": f"JOIN verdict file not found: {path}",
                }
            )
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(
                {
                    "reason": "invalid_join_verdict",
                    "source": str(path),
                    "detail": f"cannot read JOIN verdict file: {exc}",
                }
            )
            continue
        vlist, verrs = _parse_join_verdict_text(text, source=str(path), default_project=tag)
        parsed.extend(vlist)
        errors.extend(verrs)
    return parsed, errors


def _load_contract_manifests(
    state_dir: Path,
    explicit_paths: list[str],
) -> tuple[dict[str, tuple[Path, dict[str, Any]]], list[dict[str, Any]]]:
    entries: list[tuple[str | None, Path]] = []
    if explicit_paths:
        for raw in explicit_paths:
            entries.append(_split_tagged_path(raw))
    else:
        for dirname in ("contracts", "contract-manifests"):
            cdir = state_dir / dirname
            if cdir.is_dir():
                for cand in sorted(cdir.glob("*.json")):
                    if cand.is_file():
                        entries.append((None, cand))

    manifests: dict[str, tuple[Path, dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    for tag, path in entries:
        if not path.is_file():
            errors.append(
                {
                    "reason": "contract_manifest_invalid",
                    "source": str(path),
                    "detail": f"contract manifest not found: {path}",
                }
            )
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(
                {
                    "reason": "contract_manifest_invalid",
                    "source": str(path),
                    "detail": f"malformed contract manifest: {exc}",
                }
            )
            continue
        if not isinstance(data, dict):
            errors.append(
                {
                    "reason": "contract_manifest_invalid",
                    "source": str(path),
                    "detail": "contract manifest must be a JSON object",
                }
            )
            continue
        sid = tag or data.get("stream")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(
                {
                    "reason": "contract_manifest_invalid",
                    "source": str(path),
                    "detail": "contract manifest missing valid 'stream' field",
                }
            )
            continue
        sid = sid.strip()
        if sid in manifests:
            errors.append(
                {
                    "reason": "contract_manifest_invalid",
                    "stream": sid,
                    "source": str(path),
                    "detail": f"duplicate contract manifest for stream {sid!r}",
                }
            )
            continue
        manifests[sid] = (path, data)
    return manifests, errors


def _verify_contract_manifest_real(
    manifest_path: Path,
    worktree: str,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    cmd = [
        sys.executable,
        str(_V2_CONTRACT_SCRIPT),
        "verify-manifest",
        "--manifest",
        str(manifest_path),
        "--worktree",
        str(worktree),
        "--json",
    ]
    proc = _run_subprocess(cmd)
    payload: dict[str, Any] | None = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    if proc.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True:
        return True, payload, None
    detail = (proc.stderr or proc.stdout or f"exit:{proc.returncode}").strip()
    return False, payload, detail


def _integrate_streams_in_temp_worktree(
    repo_root: str,
    target_branch: str,
    base_sha: str,
    stream_refs: list[tuple[str, str]],
) -> str:
    """Integrate 2+ streams onto a single commit in a temporary detached worktree.

    Always removes the temporary worktree in a `finally` block.
    """
    tmp_parent = tempfile.mkdtemp(prefix="quintet-v4-integrate-")
    tmp_wt = os.path.join(tmp_parent, "wt")
    try:
        for sid, ref_sha in stream_refs:
            if (
                _run_git(
                    repo_root, "merge-base", "--is-ancestor", base_sha, ref_sha, check=False
                ).returncode
                != 0
            ):
                raise DriverError(
                    f"stream {sid!r} ref {ref_sha} is not a descendant of {target_branch}@{base_sha}",
                    code=1,
                )
        _run_git(repo_root, "worktree", "add", "--detach", tmp_wt, base_sha)
        for sid, ref_sha in stream_refs:
            cur_head = _run_git(tmp_wt, "rev-parse", "--verify", "HEAD").stdout.strip()
            if (
                _run_git(tmp_wt, "merge-base", "--is-ancestor", cur_head, ref_sha, check=False).returncode
                == 0
            ):
                _run_git(tmp_wt, "merge", "--ff-only", ref_sha)
            else:
                msg = f"Merge stream {sid} ({ref_sha[:12]}) into {target_branch}"
                merge_proc = _run_git(
                    tmp_wt,
                    "-c",
                    "user.name=Quintet Integration",
                    "-c",
                    "user.email=quintet@local",
                    "-c",
                    "commit.gpgsign=false",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    msg,
                    ref_sha,
                    check=False,
                )
                if merge_proc.returncode != 0:
                    _run_git(tmp_wt, "merge", "--abort", check=False)
                    detail = (merge_proc.stderr or merge_proc.stdout).strip()
                    raise DriverError(
                        f"integration merge conflict on stream {sid!r} into {target_branch!r}: {detail}",
                        code=1,
                    )
        integration_sha = _run_git(tmp_wt, "rev-parse", "--verify", "HEAD").stdout.strip()
        if (
            _run_git(
                repo_root, "merge-base", "--is-ancestor", base_sha, integration_sha, check=False
            ).returncode
            != 0
        ):
            raise DriverError(
                f"integration commit {integration_sha} is not a descendant of {target_branch}@{base_sha}",
                code=1,
            )
        return integration_sha
    finally:
        _run_git(repo_root, "worktree", "remove", "--force", tmp_wt, check=False)
        shutil.rmtree(tmp_parent, ignore_errors=True)
        _run_git(repo_root, "worktree", "prune", check=False)


def _compute_real_contract_digest(worktree: str, export_globs: list[str]) -> str:
    cmd = [
        sys.executable,
        str(_V2_CONTRACT_SCRIPT),
        "digest",
        "--worktree",
        str(worktree),
        "--json",
    ]
    for glob in export_globs:
        cmd.extend(["--export", glob])
    proc = _run_subprocess(cmd)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise DriverError(f"v2-contract.py digest failed: {detail}", code=1)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DriverError(f"malformed JSON from v2-contract.py: {exc}", code=1) from exc
    digest = data.get("contract_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        raise DriverError(f"invalid contract_digest from v2-contract.py: {digest!r}", code=1)
    return digest


def _validate_workspaces_real(
    workspaces_path: Path,
    plan_workspaces: dict[str, dict[str, str]],
) -> None:
    """Validate workspaces via v2-workspace.py and verify non-overlapping real git repos."""
    if not workspaces_path.is_file():
        raise DriverError(f"workspaces file not found: {workspaces_path}", code=2)

    try:
        raw_payload = json.loads(workspaces_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raw_payload = None
        if not plan_workspaces:
            raise DriverError(f"failed to parse workspaces file {workspaces_path}: {exc}", code=2) from exc

    # When workspaces.json is in v2-workspace.py registry format, invoke v2-workspace.py status --json
    if isinstance(raw_payload, dict) and isinstance(raw_payload.get("projects"), list):
        proc = _run_subprocess(
            [
                sys.executable,
                str(_V2_WORKSPACE_SCRIPT),
                "--registry",
                str(workspaces_path),
                "status",
                "--json",
            ]
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise DriverError(f"v2-workspace.py validation failed: {detail}", code=2)
        try:
            status_data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise DriverError(f"invalid JSON from v2-workspace.py: {exc}", code=2) from exc
        for proj in status_data.get("projects") or []:
            if proj.get("error") or not proj.get("head"):
                raise DriverError(
                    f"workspace project {proj.get('project_id')!r} failed validation: "
                    f"{proj.get('error') or 'missing HEAD'}",
                    code=2,
                )

    if not plan_workspaces:
        raise DriverError(f"no workspaces declared in {workspaces_path}", code=2)

    seen_roots: list[tuple[str, str]] = []
    seen_common: dict[str, str] = {}
    for pid, meta in sorted(plan_workspaces.items()):
        raw_root = (meta.get("repo_root") or "").strip()
        if not raw_root or not os.path.isdir(raw_root):
            raise DriverError(
                f"workspace {pid!r} repo_root does not exist or is not a directory: {raw_root!r}",
                code=2,
            )
        real_root = os.path.realpath(raw_root)
        inside = _run_git(real_root, "rev-parse", "--is-inside-work-tree", check=False)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise DriverError(f"workspace {pid!r} is not a git repository: {real_root}", code=2)
        top = os.path.realpath(_run_git(real_root, "rev-parse", "--show-toplevel").stdout.strip())
        if top != real_root:
            raise DriverError(
                f"workspace {pid!r} repo_root {real_root} is not a git repo root (toplevel: {top})",
                code=2,
            )
        raw_common = _run_git(real_root, "rev-parse", "--git-common-dir").stdout.strip()
        common_dir = os.path.realpath(
            raw_common if os.path.isabs(raw_common) else os.path.join(real_root, raw_common)
        )
        if common_dir in seen_common:
            raise DriverError(
                f"workspace {pid!r} shares git common_dir with {seen_common[common_dir]!r}: {common_dir}",
                code=2,
            )
        for prev_pid, prev_root in seen_roots:
            if _paths_overlap(prev_root, real_root):
                raise DriverError(
                    f"workspace {pid!r} ({real_root}) overlaps with {prev_pid!r} ({prev_root})",
                    code=2,
                )
        seen_common[common_dir] = pid
        seen_roots.append((pid, real_root))


def _atomic_write_json_0600(path: Path, data: dict[str, Any]) -> None:
    _common_atomic_write_json(path, data, sort_keys=True, indent=2, mode=0o600)


def _load_net(state_dir: Path) -> dict[str, Any]:
    net_path = state_dir / NET_FILENAME
    if not net_path.is_file():
        raise DriverError(f"compiled net not found: {net_path}; run init first", code=1)
    try:
        data = json.loads(net_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DriverError(f"failed to read compiled net {net_path}: {exc}", code=1) from exc
    if not isinstance(data, dict) or not isinstance(data.get("streams"), dict):
        raise DriverError(f"malformed compiled net: {net_path}", code=1)
    return data


def _build_ledger_net_spec(net: dict[str, Any]) -> dict[str, Any]:
    """Translate `v4-net.py` compiled net JSON into `v4-ledger.py` flat-token spec."""
    initial_marking = net["initial_marking"]
    tokens: list[str] = []
    unlimited_places: list[str] = []

    for sid in initial_marking.get("P_pending", []):
        tokens.append(f"P_pending:{sid}")

    for lock in initial_marking.get("P_lock", []):
        proj, path = lock[0], lock[1]
        tokens.append(f"P_lock:{proj}:{path}")

    for pool, cap in (initial_marking.get("P_permit") or {}).items():
        tok = f"P_permit:{pool}"
        if cap == "infinity" or cap == 0:
            unlimited_places.append(tok)
        elif isinstance(cap, int) and cap > 0:
            tokens.extend([tok] * cap)

    workspaces = net.get("workspaces") or {}
    streams_meta: dict[str, dict[str, Any]] = {}
    for sid, stream in net["streams"].items():
        ws = workspaces.get(stream.get("project", "")) or {}
        entry: dict[str, Any] = {
            "attempt": 0,
            "repeat_count": 0,
            "pid": None,
            "digests": {},
            "verdict": None,
            "error_hash": None,
            "failure_class": None,
            "recovery_hint": None,
            "last_failure": None,
            "landed_sha": None,
            "base_sha": stream.get("base") or None,
        }
        repo_root = (stream.get("repo") or ws.get("repo_root") or "").strip()
        default_branch = (ws.get("default_branch") or "").strip()
        if repo_root:
            entry["repo_root"] = repo_root
        if default_branch:
            entry["target_branch"] = default_branch
            entry["base_branch"] = default_branch
        streams_meta[sid] = entry

    return {
        "version": "v4-ledger",
        "tokens": sorted(tokens),
        "unlimited_places": sorted(set(unlimited_places)),
        "streams": streams_meta,
    }


def _stream_lock_tokens(stream: dict[str, Any]) -> list[str]:
    return [f"P_lock:{proj}:{path}" for proj, path in stream.get("locks", [])]


def _stream_permit_tokens(stream: dict[str, Any], limits: dict[str, Any]) -> list[str]:
    finite = v4_net._stream_finite_permit_tokens(stream, limits)
    tokens: list[str] = []
    for pool in sorted(finite):
        count = int(finite[pool])
        if count > 0:
            tokens.extend([f"P_permit:{pool}"] * count)
    return tokens


def _dependency_maps(net: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, list[str]], list[str]]:
    """Return `(adj, parents, topo_order)` using `v4-net.py`'s graph resolver."""
    streams = net["streams"]
    ok, topo, adj, errs = v4_net._check_acyclicity(streams)
    if not ok:
        raise DriverError(f"net dependency graph is invalid or cyclic: {errs}", code=2)
    parents: dict[str, list[str]] = {sid: [] for sid in streams}
    for u, targets in adj.items():
        for v in targets:
            parents[v].append(u)
    for sid in parents:
        parents[sid].sort()
    return adj, parents, topo


def _require_initialized_marking(ledger: Any) -> dict[str, Any]:
    marking = ledger.status()
    if not marking.get("initialized"):
        raise DriverError(f"ledger not initialized in {ledger.state_dir}; run init first", code=1)
    return marking


def _require_stream(net: dict[str, Any], sid: str) -> dict[str, Any]:
    stream = net["streams"].get(sid)
    if stream is None:
        raise DriverError(f"unknown stream {sid!r}", code=1)
    return stream


def _cmd_init(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    if args.validate_workspaces and not args.workspaces:
        raise DriverError("--validate-workspaces requires --workspaces <file>", code=2)
    try:
        plan = v4_net.parse_plan(args.plan, workspaces_path=args.workspaces)
        limits = v4_net._parse_limits_json_arg(args.limits_json)
        net = v4_net.compile_net(plan, limits=limits)
        report = v4_net.verify_net(net)
    except (v4_net.ValidationError, v4_net.VerificationError) as exc:
        raise DriverError(str(exc), code=2, payload={"ok": False, "error": str(exc)}) from exc

    if not report["ok"]:
        raise DriverError(
            "compiled CWF-net failed structural soundness verification",
            code=2,
            payload={"ok": False, "verification": report},
        )

    plan_workspaces = plan.get("workspaces") or {}
    if args.validate_workspaces and args.workspaces:
        _validate_workspaces_real(Path(args.workspaces), plan_workspaces)

    if plan_workspaces:
        net["workspaces"] = {
            pid: {
                "repo_root": (ws.get("repo_root") or "").strip(),
                "default_branch": (ws.get("default_branch") or "").strip(),
                "common_dir": (ws.get("common_dir") or "").strip(),
                "account": (ws.get("account") or "").strip(),
            }
            for pid, ws in sorted(plan_workspaces.items())
        }

    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    net_path = state_dir / NET_FILENAME
    ledger_net_path = state_dir / LEDGER_NET_FILENAME

    ledger = v4_ledger.NetLedger(state_dir)
    if not args.force and (ledger.events_path.exists() or ledger.marking_path.exists()):
        raise DriverError(
            f"state directory already initialized: {state_dir}; pass --force to overwrite",
            code=1,
        )

    _atomic_write_json_0600(net_path, net)
    _atomic_write_json_0600(ledger_net_path, _build_ledger_net_spec(net))
    init_evt = ledger.init(ledger_net_path, force=args.force)

    result: dict[str, Any] = {
        "ok": True,
        "state_dir": str(state_dir),
        "streams": list(net["streams"].keys()),
        "limits": net["limits"],
        "verification": report,
        "init_event": init_evt,
    }
    if net.get("workspaces"):
        result["workspaces"] = net["workspaces"]
    return 0, result


def _cmd_spawn(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    created_wt: tuple[str, str, str] | None = None

    def _txn(ctx: Any) -> dict[str, Any]:
        nonlocal created_wt
        net = _load_net(state_dir)
        stream = _require_stream(net, args.stream)
        sid = stream["id"]

        marking = ctx.marking
        tokens = marking.get("tokens") or []
        unlimited_set = set(marking.get("unlimited_places") or [])

        pending_tok = f"P_pending:{sid}"
        if pending_tok not in tokens:
            raise DriverError(f"stream {sid!r} is not in P_pending", code=1)

        _, parents, _ = _dependency_maps(net)
        upstream_digests: dict[str, str] = {}
        for up in parents.get(sid, []):
            up_ready = f"P_ready_to_land:{up}" in tokens or f"P_landed:{up}" in tokens
            contract_tok = f"P_contract:{up}->{sid}"
            if not up_ready or contract_tok not in tokens:
                raise DriverError(
                    f"upstream dependency {up!r} for stream {sid!r} is not satisfied "
                    f"(ready={up_ready}, contract={contract_tok in tokens})",
                    code=1,
                )
            up_meta = (marking.get("streams") or {}).get(up, {})
            up_export = (up_meta.get("digests") or {}).get("export")
            if up_export:
                upstream_digests[f"upstream:{up}"] = up_export

        locks = _stream_lock_tokens(stream)
        permits = _stream_permit_tokens(stream, net["limits"])
        consumed = [pending_tok] + locks + permits
        produced = [f"P_active:{sid}"]

        # Verify all required tokens are available before creating any worktree on disk.
        avail = Counter(tokens)
        req = Counter(tok for tok in consumed if tok not in unlimited_set)
        for tok, needed in req.items():
            if avail[tok] < needed:
                raise v4_ledger.TokenConservationError(
                    f"transition 'T_spawn' cannot consume missing token {tok!r}"
                )

        meta: dict[str, Any] = {"pid": args.pid, **_CLEAR_WAIT_META}
        if upstream_digests:
            meta["digests"] = upstream_digests

        wt_meta: dict[str, Any] = {}
        if args.repo_root:
            repo_root = os.path.realpath(args.repo_root)
            ws_default_branch = (
                ((net.get("workspaces") or {}).get(stream["project"]) or {}).get("default_branch")
                or None
            )
            base_branch, base_sha = _parse_base_spec(
                repo_root,
                args.base or stream.get("base") or None,
                default_branch=ws_default_branch,
            )
            task_id = (
                _sanitize_task_id(args.task_id)
                if args.task_id
                else _sanitize_task_id(state_dir.name)
            )
            wt_cmd = [
                sys.executable,
                str(_WORKTREE_PLACEMENT_SCRIPT),
                "--repo",
                repo_root,
                "create",
                "stream",
                "--task",
                task_id,
                "--stream",
                sid,
                "--commit",
                base_sha,
            ]
            wt_proc = _run_subprocess(wt_cmd)
            if wt_proc.returncode != 0:
                detail = (wt_proc.stderr or wt_proc.stdout).strip()
                raise DriverError(
                    f"worktree-placement.py create failed for {sid!r}: {detail}", code=1
                )
            try:
                wt_info = json.loads(wt_proc.stdout)
            except json.JSONDecodeError as exc:
                raise DriverError(
                    f"malformed JSON from worktree-placement.py: {exc}", code=1
                ) from exc
            created_wt = (repo_root, wt_info["worktree"], wt_info["branch"])
            wt_meta = {
                "repo_root": repo_root,
                "worktree_path": wt_info["worktree"],
                "base_branch": base_branch,
                "target_branch": base_branch,
                "base_sha": base_sha,
                "stream_branch": wt_info["branch"],
            }
            meta.update(wt_meta)

        evt = ctx.emit(
            tx="T_spawn",
            stream=sid,
            project=stream["project"],
            consumed=consumed,
            produced=produced,
            meta=meta,
        )
        resp: dict[str, Any] = {
            "ok": True,
            "stream": sid,
            "transition": "T_spawn",
            "state": f"P_active:{sid}",
            "pid": args.pid,
            "event": evt,
        }
        resp.update(wt_meta)
        return resp

    try:
        _, resp = ledger.run_locked_transaction(_txn)
    except BaseException:
        if created_wt is not None:
            _cleanup_spawn_worktree(*created_wt)
        raise

    return 0, resp


def _stream_state_token(tokens: list[str], sid: str, states: tuple[str, ...]) -> str | None:
    for prefix in states:
        tok = f"{prefix}:{sid}"
        if tok in tokens:
            return tok
    return None


def _classify_failure(
    detail: str | None,
    *,
    explicit: str | None = None,
    default: str = "unknown",
) -> str:
    if explicit is not None:
        validated = v4_ledger.validate_failure_class(explicit)
        if validated is not None:
            return validated
    text = (detail or "").lower()
    if text:
        if any(kw in text for kw in ("flake", "flaky", "timeout", "timed out")):
            return "flake"
        if any(
            kw in text
            for kw in (
                "test command failed",
                "lint command failed",
                "mech command failed",
                "pytest",
                "unittest",
                "assertionerror",
                "traceback (most recent call last)",
            )
        ):
            return "test_fail"
        if any(
            kw in text
            for kw in (
                "merge conflict",
                "non-fast-forward",
                "not fast-forward",
                "not a descendant",
                "does not descend",
                "base ref stale",
            )
        ):
            return "merge_conflict"
        if any(kw in text for kw in ("contract", "digest", "manifest")):
            return "contract_drift"
        if any(
            kw in text
            for kw in (
                "ownership",
                "out of scope",
                "out-of-scope",
                "readonly",
                "is not clean",
                "linear commits",
            )
        ):
            return "ownership"
        if "conflict" in text:
            return "merge_conflict"
        if any(kw in text for kw in ("test", "lint", "assert")):
            return "test_fail"
    validated_default = v4_ledger.validate_failure_class(default)
    return validated_default or "unknown"


def _run_shell_gate_cmd(
    cmd: str,
    cwd: str,
    timeout: int = DEFAULT_MECH_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return subprocess.CompletedProcess(
            args=[cmd],
            returncode=2,
            stdout="",
            stderr=f"invalid mechanical command syntax: {exc}",
        )
    if not argv:
        return subprocess.CompletedProcess(
            args=[],
            returncode=2,
            stdout="",
            stderr="empty mechanical command",
        )
    try:
        return subprocess.run(
            argv,
            shell=False,
            cwd=cwd,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            args=argv,
            returncode=124,
            stdout=exc.stdout if isinstance(exc.stdout, str) else "",
            stderr=f"mechanical command timed out after {timeout}s: {cmd}",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=argv,
            returncode=127,
            stdout="",
            stderr=f"failed to execute mechanical command {argv[0]!r}: {exc}",
        )


def _run_mechanical_gates(
    *,
    sid: str,
    project: str | None,
    worktree: str,
    base_arg: str,
    writes: list[str],
    export_globs: list[str],
    contract_manifest: str | None,
    lint_cmds: list[str],
    test_cmds: list[str],
    mech_cmds: list[str],
    mech_timeout: int = DEFAULT_MECH_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Stage 1 deterministic mechanical gates (always run before Vera)."""
    checks: list[dict[str, Any]] = []
    computed_digest: str | None = None

    # 1a. Ownership & worktree hygiene via v2-gate.py (NO Vera verdict flags)
    gate_cmd = [
        sys.executable,
        str(_V2_GATE_SCRIPT),
        "verify-stream",
        "--stream",
        sid,
        "--worktree",
        worktree,
        "--base",
        base_arg,
    ]
    for w in writes:
        gate_cmd.extend(["--write", w])
    if project:
        gate_cmd.extend(["--project", project])

    gate_proc = _run_subprocess(gate_cmd)
    if gate_proc.returncode != 0:
        detail = (gate_proc.stderr or gate_proc.stdout or f"exit:{gate_proc.returncode}").strip()
        fc = _classify_failure(detail, default="ownership")
        checks.append(
            {
                "name": "v2-gate:ownership",
                "ok": False,
                "returncode": gate_proc.returncode,
                "failure_class": fc,
                "detail": detail,
            }
        )
        return {
            "ok": False,
            "checks": checks,
            "failure_class": fc,
            "detail": detail,
            "error_hash": hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest(),
            "computed_digest": None,
        }
    checks.append({"name": "v2-gate:ownership", "ok": True, "returncode": 0})

    # 1b. Contract manifest verification (if provided)
    if contract_manifest:
        mpath = Path(contract_manifest)
        if not mpath.is_file():
            detail = f"contract manifest not found: {mpath}"
            checks.append(
                {
                    "name": "v2-contract:verify-manifest",
                    "ok": False,
                    "failure_class": "contract_drift",
                    "detail": detail,
                }
            )
            return {
                "ok": False,
                "checks": checks,
                "failure_class": "contract_drift",
                "detail": detail,
                "error_hash": hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest(),
                "computed_digest": None,
            }
        ok_m, _mpayload, mdetail = _verify_contract_manifest_real(mpath, worktree)
        if not ok_m:
            detail = mdetail or f"contract manifest verification failed: {mpath}"
            checks.append(
                {
                    "name": "v2-contract:verify-manifest",
                    "ok": False,
                    "failure_class": "contract_drift",
                    "detail": detail,
                }
            )
            return {
                "ok": False,
                "checks": checks,
                "failure_class": "contract_drift",
                "detail": detail,
                "error_hash": hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest(),
                "computed_digest": None,
            }
        checks.append({"name": "v2-contract:verify-manifest", "ok": True})

    # 1c. Contract export digest verification (if export globs declared)
    if export_globs:
        try:
            computed_digest = _compute_real_contract_digest(worktree, export_globs)
            checks.append({"name": "v2-contract:digest", "ok": True, "digest": computed_digest})
        except DriverError as exc:
            detail = str(exc)
            checks.append(
                {
                    "name": "v2-contract:digest",
                    "ok": False,
                    "failure_class": "contract_drift",
                    "detail": detail,
                }
            )
            return {
                "ok": False,
                "checks": checks,
                "failure_class": "contract_drift",
                "detail": detail,
                "error_hash": hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest(),
                "computed_digest": None,
            }

    # 1d. Optional repeatable lint / test / mechanical commands inside worktree
    cmd_queue: list[tuple[str, str]] = (
        [("lint", c) for c in lint_cmds]
        + [("test", c) for c in test_cmds]
        + [("mech", c) for c in mech_cmds]
    )
    for kind, cmd_str in cmd_queue:
        proc = _run_shell_gate_cmd(cmd_str, worktree, timeout=mech_timeout)
        if proc.returncode != 0:
            out = (proc.stderr or proc.stdout or f"exit:{proc.returncode}").strip()
            detail = f"{kind} command failed (exit {proc.returncode}): {cmd_str}\n{out}".strip()
            fc_cmd = "flake" if proc.returncode == 124 else "test_fail"
            checks.append(
                {
                    "name": f"cmd:{kind}",
                    "cmd": cmd_str,
                    "ok": False,
                    "returncode": proc.returncode,
                    "failure_class": fc_cmd,
                    "detail": out,
                }
            )
            return {
                "ok": False,
                "checks": checks,
                "failure_class": fc_cmd,
                "detail": detail,
                "error_hash": hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest(),
                "computed_digest": computed_digest,
            }
        checks.append(
            {
                "name": f"cmd:{kind}",
                "cmd": cmd_str,
                "ok": True,
                "returncode": 0,
            }
        )

    return {
        "ok": True,
        "checks": checks,
        "failure_class": None,
        "detail": None,
        "error_hash": None,
        "computed_digest": computed_digest,
    }


def _cmd_verify(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    smeta = (marking.get("streams") or {}).get(sid, {})

    active_tok = f"P_active:{sid}"
    ready_tok = f"P_ready_to_land:{sid}"
    verifying_tok = f"P_verifying:{sid}"

    explicit_failure_class = v4_ledger.validate_failure_class(
        getattr(args, "failure_class", None)
    )
    mechanical_only = bool(getattr(args, "mechanical_only", False))
    lint_cmds = list(getattr(args, "lint_cmd", None) or [])
    test_cmds = list(getattr(args, "test_cmd", None) or [])
    mech_cmds = list(getattr(args, "mech_cmd", None) or [])
    contract_manifest = getattr(args, "contract_manifest", None)
    failure_message = getattr(args, "failure_message", None)

    real_mode = bool(args.worktree or args.exec or mechanical_only)
    real_head_sha: str | None = None
    real_worktree: str | None = None
    real_export_globs: list[str] = []
    real_repo_root: str | None = None
    real_base_branch: str | None = None
    real_base_sha: str | None = None
    real_error_hash: str | None = None
    real_gate_detail: str | None = None
    stage1_result: dict[str, Any] | None = None
    verify_stage = "synthetic"
    vera_skipped = False
    resolved_failure_class: str | None = None

    if real_mode:
        if not mechanical_only and not args.verdict_file and not args.verdict:
            raise DriverError(
                "real verify (--exec / --worktree) requires --verdict-file, --verdict, or --mechanical-only",
                code=2,
            )
        raw_wt = args.worktree or smeta.get("worktree_path")
        if not raw_wt:
            raise DriverError(
                f"stream {sid!r} has no recorded worktree_path; pass --worktree",
                code=2,
            )
        real_worktree = os.path.realpath(raw_wt)
        real_head_sha = _run_git(real_worktree, "rev-parse", "--verify", "HEAD").stdout.strip()
        sym_proc = _run_git(real_worktree, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        wt_branch = (
            sym_proc.stdout.strip()
            if sym_proc.returncode == 0 and sym_proc.stdout.strip()
            else smeta.get("stream_branch")
        )

        # Resolve repo_root if not already recorded on stream meta
        real_repo_root = smeta.get("repo_root")
        if not real_repo_root:
            ws_repo = (
                ((net.get("workspaces") or {}).get(stream["project"]) or {}).get("repo_root")
                or stream.get("repo")
                or ""
            ).strip()
            if ws_repo:
                real_repo_root = os.path.realpath(ws_repo)

        # Determine base spec for v2-gate.py verify-stream
        if args.base:
            base_arg = args.base
            if "@" in args.base:
                real_base_branch, _, raw_bsha = args.base.rpartition("@")
                real_base_sha = _run_git(
                    real_worktree, "rev-parse", "--verify", "--end-of-options", f"{raw_bsha}^{{commit}}"
                ).stdout.strip()
        elif smeta.get("base_branch") and smeta.get("base_sha"):
            base_arg = f"{smeta['base_branch']}@{smeta['base_sha']}"
            real_base_branch = smeta["base_branch"]
            real_base_sha = smeta["base_sha"]
        elif smeta.get("base_sha"):
            base_arg = str(smeta["base_sha"])
            real_base_sha = base_arg
        elif stream.get("base"):
            base_arg = str(stream["base"])
        else:
            raise DriverError(
                f"real verify for stream {sid!r} requires --base or recorded base_sha",
                code=2,
            )

        writes = list(args.write) if args.write else list(stream.get("write") or [])
        if not writes:
            raise DriverError(
                f"real verify for stream {sid!r} requires --write or stream write globs in net.json",
                code=2,
            )

        real_export_globs = (
            list(args.export_globs)
            if args.export_globs
            else list(stream.get("contract_exports") or [])
        )

        # Stage 1: Deterministic mechanical gates (ALWAYS before Vera)
        mech_timeout = int(getattr(args, "mech_timeout", DEFAULT_MECH_TIMEOUT_SEC) or DEFAULT_MECH_TIMEOUT_SEC)
        stage1_result = _run_mechanical_gates(
            sid=sid,
            project=stream.get("project"),
            worktree=real_worktree,
            base_arg=base_arg,
            writes=writes,
            export_globs=real_export_globs,
            contract_manifest=contract_manifest,
            lint_cmds=lint_cmds,
            test_cmds=test_cmds,
            mech_cmds=mech_cmds,
            mech_timeout=mech_timeout,
        )

        if mechanical_only:
            ok_s1 = bool(stage1_result["ok"])
            fc_s1 = None if ok_s1 else (explicit_failure_class or stage1_result["failure_class"] or "unknown")
            mech_resp: dict[str, Any] = {
                "ok": ok_s1,
                "stream": sid,
                "stage": "mechanical",
                "mechanical_only": True,
                "verdict": "PASS" if ok_s1 else "FAIL",
                "failure_class": fc_s1,
                "error_hash": stage1_result["error_hash"],
                "recovery_hint": v4_ledger.recovery_hint_for(fc_s1),
                "checks": stage1_result["checks"],
                "ref": real_head_sha,
            }
            if stage1_result["detail"]:
                mech_resp["gate_detail"] = stage1_result["detail"]
            if stage1_result["computed_digest"]:
                mech_resp["digest"] = stage1_result["computed_digest"]
            return (0 if ok_s1 else 1), mech_resp

        if not stage1_result["ok"]:
            # Fail fast before evaluating Vera's verdict
            verdict = "FAIL"
            verify_stage = "mechanical"
            vera_skipped = True
            real_gate_detail = stage1_result["detail"]
            real_error_hash = stage1_result["error_hash"]
            resolved_failure_class = explicit_failure_class or stage1_result["failure_class"] or "unknown"
        else:
            # Stage 2: Vera verdict evaluation (only after Stage 1 passes)
            if args.verdict_file:
                verify_stage = "vera"
                expected_ref = f"{wt_branch}@{real_head_sha}" if wt_branch else real_head_sha
                vera_cmd = [
                    sys.executable,
                    str(_V2_GATE_SCRIPT),
                    "verify-stream",
                    "--stream",
                    sid,
                    "--worktree",
                    real_worktree,
                    "--base",
                    base_arg,
                    "--landing",
                    "--expected-ref",
                    expected_ref,
                    "--verdict-file",
                    args.verdict_file,
                ]
                for w in writes:
                    vera_cmd.extend(["--write", w])
                if stream.get("project"):
                    vera_cmd.extend(["--project", stream["project"]])
                vera_proc = _run_subprocess(vera_cmd)
                if vera_proc.returncode == 0:
                    verdict = "PASS"
                else:
                    verdict = "FAIL"
                    real_gate_detail = (
                        vera_proc.stderr or vera_proc.stdout or f"exit:{vera_proc.returncode}"
                    ).strip()
                    real_error_hash = hashlib.sha256(
                        real_gate_detail.encode("utf-8", errors="replace")
                    ).hexdigest()
                    resolved_failure_class = _classify_failure(
                        real_gate_detail,
                        explicit=explicit_failure_class,
                        default="unknown",
                    )
            elif args.verdict:
                verify_stage = "vera"
                verdict = args.verdict
                if verdict == "FAIL":
                    resolved_failure_class = _classify_failure(
                        failure_message,
                        explicit=explicit_failure_class,
                        default="unknown",
                    )
            else:
                raise DriverError(
                    "real verify (--exec / --worktree) requires --verdict-file, --verdict, or --mechanical-only",
                    code=2,
                )
    else:
        if not args.verdict:
            raise DriverError(
                "--verdict is required when not running in real execution mode (--worktree / --exec)",
                code=2,
            )
        verdict = args.verdict
        if verdict == "FAIL":
            resolved_failure_class = _classify_failure(
                failure_message,
                explicit=explicit_failure_class,
                default="unknown",
            )

    def _txn(ctx: Any) -> dict[str, Any]:
        cur_net = _load_net(state_dir)
        cur_stream = _require_stream(cur_net, sid)
        cur_marking = ctx.marking
        cur_tokens = cur_marking.get("tokens") or []
        cur_smeta = (cur_marking.get("streams") or {}).get(sid, {})

        if verdict == "PASS":
            is_reverify = False
            if active_tok in cur_tokens:
                source_tok = active_tok
            elif ready_tok in cur_tokens:
                source_tok = ready_tok
                is_reverify = True
            else:
                raise DriverError(
                    f"stream {sid!r} must be in P_active or P_ready_to_land to verify PASS",
                    code=1,
                )

            old_export_digest = (cur_smeta.get("digests") or {}).get("export")
            if args.digest and args.digest.strip():
                new_digest = args.digest.strip()
            elif stage1_result and stage1_result.get("computed_digest"):
                new_digest = str(stage1_result["computed_digest"])
            elif real_mode and real_worktree and real_export_globs:
                new_digest = _compute_real_contract_digest(real_worktree, real_export_globs)
            else:
                new_digest = hashlib.sha256(f"{sid}:pass".encode("utf-8")).hexdigest()

            ctx.emit(
                tx="T_verify",
                stream=sid,
                project=cur_stream["project"],
                consumed=[source_tok],
                produced=[verifying_tok],
                meta={"verdict": "PASS"},
            )

            adj, _, _ = _dependency_maps(cur_net)
            live_tokens = cur_marking.get("tokens") or []
            contract_tokens = [
                f"P_contract:{sid}->{consumer}"
                for consumer in adj.get(sid, [])
                if f"P_contract:{sid}->{consumer}" not in live_tokens
            ]
            released_permits = [] if is_reverify else _stream_permit_tokens(cur_stream, cur_net["limits"])

            accept_meta: dict[str, Any] = {
                "verdict": "PASS",
                "pid": None,
                "error_hash": None,
                "failure_class": None,
                "recovery_hint": None,
                "last_failure": None,
                "repeat_count": 0,
                "digests": {"export": new_digest},
            }
            if real_mode:
                accept_meta["ref"] = real_head_sha
                accept_meta["worktree_path"] = real_worktree
                if real_repo_root:
                    accept_meta["repo_root"] = real_repo_root
                if real_base_branch:
                    accept_meta["base_branch"] = real_base_branch
                    accept_meta["target_branch"] = real_base_branch
                if real_base_sha:
                    accept_meta["base_sha"] = real_base_sha
                if real_export_globs:
                    accept_meta["export_globs"] = real_export_globs

            accept_evt = ctx.emit(
                tx="T_accept",
                stream=sid,
                project=cur_stream["project"],
                consumed=[verifying_tok],
                produced=[ready_tok] + released_permits + contract_tokens,
                meta=accept_meta,
            )

            cutoff_results: list[dict[str, Any]] = []
            to_invalidate: deque[str] = deque()
            seen_invalidate: set[str] = set()

            for consumer in adj.get(sid, []):
                cur_toks = cur_marking.get("tokens") or []
                c_state = _stream_state_token(cur_toks, consumer, _INFLIGHT_STREAM_STATES)
                if c_state is None:
                    continue
                c_meta = (cur_marking.get("streams") or {}).get(consumer, {})
                verified_digest = (c_meta.get("digests") or {}).get(f"upstream:{sid}") or old_export_digest
                if not verified_digest:
                    continue
                res = v4_net.eval_early_cutoff(verified_digest, new_digest)
                if not res["invalidate"]:
                    ctx.emit(
                        tx="T_early_cutoff",
                        stream=consumer,
                        project=cur_net["streams"][consumer]["project"],
                        consumed=[],
                        produced=[],
                        meta={"digests": {f"upstream:{sid}": new_digest}},
                    )
                    cutoff_results.append(
                        {"stream": consumer, "transition": "T_early_cutoff", "invalidate": False}
                    )
                else:
                    if consumer not in seen_invalidate:
                        seen_invalidate.add(consumer)
                        to_invalidate.append(consumer)

            while to_invalidate:
                target = to_invalidate.popleft()
                cur_toks = cur_marking.get("tokens") or []
                t_state = _stream_state_token(cur_toks, target, _INFLIGHT_STREAM_STATES)
                if t_state is None:
                    continue
                t_meta = (cur_marking.get("streams") or {}).get(target, {})
                held_reclaimable = [
                    tok
                    for tok in (t_meta.get("held_tokens") or [])
                    if tok.startswith(("P_lock:", "P_permit:"))
                ]
                out_contracts = [
                    f"P_contract:{target}->{nxt}"
                    for nxt in adj.get(target, [])
                    if f"P_contract:{target}->{nxt}" in cur_toks
                ]
                ctx.emit(
                    tx="T_invalidate",
                    stream=target,
                    project=cur_net["streams"][target]["project"],
                    consumed=[t_state] + out_contracts,
                    produced=[f"P_pending:{target}"] + held_reclaimable,
                    meta={"verdict": None, "pid": None, **_CLEAR_WAIT_META},
                )
                cutoff_results.append(
                    {"stream": target, "transition": "T_invalidate", "invalidate": True}
                )
                for nxt in adj.get(target, []):
                    if nxt not in seen_invalidate:
                        seen_invalidate.add(nxt)
                        to_invalidate.append(nxt)

            resp: dict[str, Any] = {
                "ok": True,
                "stream": sid,
                "verdict": "PASS",
                "stage": verify_stage,
                "transition": "T_accept",
                "state": ready_tok,
                "digest": new_digest,
                "cutoff": cutoff_results,
                "event": accept_evt,
            }
            if stage1_result is not None:
                resp["mechanical_checks"] = stage1_result["checks"]
            if real_mode and real_head_sha:
                resp["ref"] = real_head_sha
            return resp

        # verdict == "FAIL"
        if active_tok not in cur_tokens:
            raise DriverError(f"stream {sid!r} must be in P_active to verify FAIL", code=1)

        attempt = int(cur_smeta.get("attempt") or 0) + 1
        error_hash = args.error_hash or real_error_hash
        if error_hash is not None:
            prev_hash = cur_smeta.get("error_hash")
            prev_repeat = int(cur_smeta.get("repeat_count") or 0)
            repeat_count = prev_repeat + 1 if prev_hash == error_hash else 1
        else:
            repeat_count = 0

        failure_class = resolved_failure_class or "unknown"
        recovery_hint = v4_ledger.recovery_hint_for(failure_class)
        last_failure = failure_message or real_gate_detail

        limits = cur_net.get("limits") or {}
        attempt_limit = int(limits.get("attempt_limit", 0))
        stagnation_limit = int(limits.get("stagnation_limit", 0))

        ctx.emit(
            tx="T_verify",
            stream=sid,
            project=cur_stream["project"],
            consumed=[active_tok],
            produced=[verifying_tok],
            meta={
                "verdict": "FAIL",
                "failure_class": failure_class,
                "error_hash": error_hash,
                "recovery_hint": recovery_hint,
                "last_failure": last_failure,
            },
        )

        can_recover = (attempt_limit == 0 or attempt < attempt_limit) and (
            stagnation_limit == 0 or repeat_count < stagnation_limit
        )

        fail_meta: dict[str, Any] = {
            "attempt": attempt,
            "repeat_count": repeat_count,
            "error_hash": error_hash,
            "failure_class": failure_class,
            "recovery_hint": recovery_hint,
            "last_failure": last_failure,
            "verdict": "FAIL",
            "pid": None,
            **_CLEAR_WAIT_META,
        }
        if real_mode and real_head_sha:
            fail_meta["ref"] = real_head_sha
        if real_mode and real_worktree:
            fail_meta["worktree_path"] = real_worktree

        if can_recover:
            rec_evt = ctx.emit(
                tx="T_recover",
                stream=sid,
                project=cur_stream["project"],
                consumed=[verifying_tok],
                produced=[f"P_recovering:{sid}"],
                meta=dict(fail_meta),
            )
            fail_resp: dict[str, Any] = {
                "ok": True,
                "stream": sid,
                "verdict": "FAIL",
                "stage": verify_stage,
                "vera_skipped": vera_skipped,
                "transition": "T_recover",
                "state": f"P_recovering:{sid}",
                "attempt": attempt,
                "repeat_count": repeat_count,
                "error_hash": error_hash,
                "failure_class": failure_class,
                "recovery_hint": recovery_hint,
                "halted": False,
                "event": rec_evt,
            }
            if stage1_result is not None:
                fail_resp["mechanical_checks"] = stage1_result["checks"]
            if real_mode and real_head_sha:
                fail_resp["ref"] = real_head_sha
            if real_gate_detail:
                fail_resp["gate_detail"] = real_gate_detail
            if last_failure:
                fail_resp["last_failure"] = last_failure
            return fail_resp

        # Halt: release all held locks and permits
        cur_meta = (cur_marking.get("streams") or {}).get(sid, {})
        held_all = sorted(cur_meta.get("held_tokens") or [])
        halt_evt = ctx.emit(
            tx="T_halt",
            stream=sid,
            project=cur_stream["project"],
            consumed=[verifying_tok],
            produced=[f"P_failed:{sid}"] + held_all,
            meta=dict(fail_meta),
        )
        halt_resp: dict[str, Any] = {
            "ok": True,
            "stream": sid,
            "verdict": "FAIL",
            "stage": verify_stage,
            "vera_skipped": vera_skipped,
            "transition": "T_halt",
            "state": f"P_failed:{sid}",
            "attempt": attempt,
            "repeat_count": repeat_count,
            "error_hash": error_hash,
            "failure_class": failure_class,
            "recovery_hint": recovery_hint,
            "halted": True,
            "released": held_all,
            "event": halt_evt,
        }
        if stage1_result is not None:
            halt_resp["mechanical_checks"] = stage1_result["checks"]
        if real_mode and real_head_sha:
            halt_resp["ref"] = real_head_sha
        if real_gate_detail:
            halt_resp["gate_detail"] = real_gate_detail
        if last_failure:
            halt_resp["last_failure"] = last_failure
        return halt_resp

    _, resp = ledger.run_locked_transaction(_txn)
    if resp.get("transition") == "T_halt":
        _maybe_prune_board_claims(state_dir, sid, "T_halt")
    return 0, resp


def _cmd_recover(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    def _txn(ctx: Any) -> dict[str, Any]:
        marking = ctx.marking
        tokens = marking.get("tokens") or []

        recovering_tok = f"P_recovering:{sid}"
        if recovering_tok not in tokens:
            raise DriverError(f"stream {sid!r} is not in P_recovering", code=1)

        smeta = (marking.get("streams") or {}).get(sid, {})
        held_counts = Counter(smeta.get("held_tokens") or [])
        required_counts = Counter(
            _stream_lock_tokens(stream) + _stream_permit_tokens(stream, net["limits"])
        )
        missing_counts = required_counts - held_counts
        to_reacquire: list[str] = []
        for tok in sorted(missing_counts):
            to_reacquire.extend([tok] * missing_counts[tok])

        evt = ctx.emit(
            tx="T_retry",
            stream=sid,
            project=stream["project"],
            consumed=[recovering_tok] + to_reacquire,
            produced=[f"P_active:{sid}"],
            meta={"pid": args.pid},
        )
        return {"to_reacquire": to_reacquire, "event": evt}

    _, tx_res = ledger.run_locked_transaction(_txn)
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_retry",
        "state": f"P_active:{sid}",
        "pid": args.pid,
        "reacquired": tx_res["to_reacquire"],
        "event": tx_res["event"],
    }


def _maybe_prune_board_claims(state_dir: Path, stream_id: str, reason: str) -> None:
    """Best-effort prune open claim notes in v4-board.py when a board exists."""
    if not (state_dir / "board-events.jsonl").is_file():
        return
    board_script = Path(__file__).resolve().parent / "v4-board.py"
    if not board_script.is_file():
        return
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(board_script),
                "prune-stream",
                "--run-dir",
                str(state_dir),
                "--stream",
                stream_id,
                "--actor",
                "v4-driver",
                "--reason",
                reason,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"v4-driver: warning: board claim prune failed for {stream_id!r} ({reason}): {exc}",
            file=sys.stderr,
        )
        return
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        print(
            f"v4-driver: warning: board claim prune exited {proc.returncode} "
            f"for {stream_id!r} ({reason}): {detail}",
            file=sys.stderr,
        )


def _cmd_wait(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    normalized_wait_until: str | None = None
    if args.wait_until is not None:
        try:
            wait_until_dt = _parse_utc_iso8601(args.wait_until)
        except ValueError as exc:
            raise DriverError(f"invalid --wait-until timestamp: {exc}", code=2) from exc
        if wait_until_dt <= datetime.now(timezone.utc):
            raise DriverError(
                f"--wait-until timestamp must be in the future: {args.wait_until!r}",
                code=2,
            )
        normalized_wait_until = _format_utc_iso8601(wait_until_dt)

    def _txn(ctx: Any) -> dict[str, Any]:
        marking = ctx.marking
        tokens = marking.get("tokens") or []
        active_tok = f"P_active:{sid}"
        if active_tok not in tokens:
            raise DriverError(f"stream {sid!r} is not in P_active", code=1)

        smeta = (marking.get("streams") or {}).get(sid, {})
        held_counts = Counter(smeta.get("held_tokens") or [])
        permit_counts = Counter(_stream_permit_tokens(stream, net["limits"]))
        released_permits: list[str] = []
        for tok in sorted(permit_counts):
            release_n = min(permit_counts[tok], held_counts.get(tok, 0))
            released_permits.extend([tok] * release_n)

        evt = ctx.emit(
            tx="T_wait",
            stream=sid,
            project=stream["project"],
            consumed=[active_tok],
            produced=[f"P_waiting:{sid}"] + released_permits,
            meta={
                "wait_reason": args.reason,
                "wake_on": args.wake_on,
                "wait_until": normalized_wait_until,
            },
        )
        return {"released_permits": released_permits, "event": evt}

    _, tx_res = ledger.run_locked_transaction(_txn)
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_wait",
        "state": f"P_waiting:{sid}",
        "released_permits": tx_res["released_permits"],
        "wait_reason": args.reason,
        "wake_on": args.wake_on,
        "wait_until": normalized_wait_until,
        "event": tx_res["event"],
    }


def _cmd_wake(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    def _txn(ctx: Any) -> dict[str, Any]:
        marking = ctx.marking
        tokens = marking.get("tokens") or []
        waiting_tok = f"P_waiting:{sid}"
        if waiting_tok not in tokens:
            raise DriverError(f"stream {sid!r} is not in P_waiting", code=1)

        smeta = (marking.get("streams") or {}).get(sid, {})
        held_counts = Counter(smeta.get("held_tokens") or [])
        required_permits = Counter(_stream_permit_tokens(stream, net["limits"]))
        missing_permits = required_permits - held_counts
        to_reacquire: list[str] = []
        for tok in sorted(missing_permits):
            to_reacquire.extend([tok] * missing_permits[tok])

        meta: dict[str, Any] = {
            "wait_reason": None,
            "wake_on": None,
            "wait_until": None,
        }
        if args.pid is not None:
            meta["pid"] = args.pid
        evt = ctx.emit(
            tx="T_wake",
            stream=sid,
            project=stream["project"],
            consumed=[waiting_tok] + to_reacquire,
            produced=[f"P_active:{sid}"],
            meta=meta,
        )
        return {"reacquired_permits": to_reacquire, "event": evt}

    _, tx_res = ledger.run_locked_transaction(_txn)
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_wake",
        "state": f"P_active:{sid}",
        "reacquired_permits": tx_res["reacquired_permits"],
        "event": tx_res["event"],
    }


def _cmd_preflight_all(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)
    with ledger._locked():
        return _cmd_preflight_all_locked(args, state_dir, net, ledger)


def _cmd_preflight_all_locked(
    args: argparse.Namespace,
    state_dir: Path,
    net: dict[str, Any],
    ledger: Any,
) -> tuple[int, dict[str, Any]]:
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []
    streams_meta = marking.get("streams") or {}

    adj, _, order = _dependency_maps(net)
    conflicts: list[dict[str, Any]] = []

    for sid in order:
        if f"P_ready_to_land:{sid}" not in tokens:
            conflicts.append({"stream": sid, "reason": "not_ready_to_land"})

    for u, targets in adj.items():
        u_export = (streams_meta.get(u, {}).get("digests") or {}).get("export")
        for v in targets:
            ctok = f"P_contract:{u}->{v}"
            if ctok not in tokens:
                conflicts.append({"stream": v, "upstream": u, "reason": "missing_contract_token"})
            v_verified = (streams_meta.get(v, {}).get("digests") or {}).get(f"upstream:{u}")
            if u_export and v_verified and u_export != v_verified:
                conflicts.append(
                    {
                        "stream": v,
                        "upstream": u,
                        "reason": "stale_contract_digest",
                        "expected": u_export,
                        "actual": v_verified,
                    }
                )

    if args.conflict_stream:
        conflicts.append({"stream": args.conflict_stream, "reason": "preflight_conflict"})

    has_real_bindings = any(
        bool((streams_meta.get(sid) or {}).get("repo_root") and (streams_meta.get(sid) or {}).get("ref"))
        for sid in order
    )
    run_real = bool(args.exec or (has_real_bindings and not args.conflict_stream))

    if run_real:
        workspaces = net.get("workspaces") or {}
        real_groups: dict[tuple[str, str], list[str]] = {}
        group_tips: dict[tuple[str, str], str] = {}
        live_digests: dict[str, str] = {}
        verified_groups_meta: list[dict[str, Any]] = []

        for sid in order:
            smeta = streams_meta.get(sid) or {}
            repo_root = smeta.get("repo_root")
            ref_sha = smeta.get("ref")
            if not (repo_root and ref_sha):
                if args.exec:
                    conflicts.append(
                        {
                            "stream": sid,
                            "reason": "missing_real_binding",
                            "detail": f"stream {sid!r} is missing repo_root or ref under --exec",
                        }
                    )
                continue
            repo_real = os.path.realpath(repo_root)
            if not os.path.isdir(repo_real):
                conflicts.append({"stream": sid, "reason": "missing_repo_root", "repo_root": repo_root})
                continue

            # 1. Target repo is clean
            status_proc = _run_git(repo_real, "status", "--porcelain", check=False)
            if status_proc.returncode != 0 or status_proc.stdout.strip() != "":
                conflicts.append({"stream": sid, "reason": "dirty_target_repo", "repo_root": repo_root})

            # 2 & 3. Target branch tip matches base_sha (or ancestor of ref) and ff-only holds
            proj = net["streams"][sid]["project"]
            target_branch = (
                smeta.get("target_branch")
                or smeta.get("base_branch")
                or (workspaces.get(proj) or {}).get("default_branch")
                or "main"
            )
            gkey = (repo_real, target_branch)
            real_groups.setdefault(gkey, []).append(sid)

            tip_proc = _run_git(
                repo_real, "show-ref", "--verify", "--hash", f"refs/heads/{target_branch}", check=False
            )
            if tip_proc.returncode != 0 or not tip_proc.stdout.strip():
                conflicts.append(
                    {"stream": sid, "reason": "missing_target_branch", "target_branch": target_branch}
                )
            else:
                target_tip = tip_proc.stdout.strip()
                group_tips[gkey] = target_tip
                is_anc = (
                    _run_git(
                        repo_real, "merge-base", "--is-ancestor", target_tip, ref_sha, check=False
                    ).returncode
                    == 0
                )
                recorded_base = smeta.get("base_sha")
                if recorded_base and target_tip != recorded_base and not is_anc:
                    conflicts.append(
                        {
                            "stream": sid,
                            "reason": "base_sha_mismatch",
                            "expected": recorded_base,
                            "actual": target_tip,
                        }
                    )
                if not is_anc:
                    conflicts.append(
                        {
                            "stream": sid,
                            "reason": "not_fast_forwardable",
                            "target_tip": target_tip,
                            "ref": ref_sha,
                        }
                    )

            # 4. No other linked worktree has target_branch checked out if repo_root is on another branch
            try:
                primary_on_target, other_wt = _worktree_checked_out_branch(repo_real, target_branch)
                if not primary_on_target and other_wt is not None:
                    conflicts.append(
                        {
                            "stream": sid,
                            "reason": "target_branch_checked_out_elsewhere",
                            "target_branch": target_branch,
                            "worktree": other_wt,
                        }
                    )
            except DriverError as exc:
                conflicts.append(
                    {"stream": sid, "reason": "worktree_inspection_failed", "detail": str(exc)}
                )

            # 5. Live contract digest matches recorded export digest
            recorded_export = (smeta.get("digests") or {}).get("export")
            export_globs = smeta.get("export_globs") or net["streams"][sid].get("contract_exports") or []
            worktree_path = smeta.get("worktree_path")
            if recorded_export and export_globs and worktree_path:
                try:
                    live_digest = _compute_real_contract_digest(worktree_path, list(export_globs))
                    live_digests[sid] = live_digest
                    if live_digest != recorded_export:
                        conflicts.append(
                            {
                                "stream": sid,
                                "reason": "live_contract_digest_mismatch",
                                "expected": recorded_export,
                                "actual": live_digest,
                            }
                        )
                except DriverError as exc:
                    conflicts.append(
                        {
                            "stream": sid,
                            "reason": "live_contract_digest_error",
                            "detail": str(exc),
                        }
                    )

        # 6. Combined Vera JOIN verdict verification (fail-closed)
        explicit_verdicts = list(getattr(args, "join_verdict", None) or []) + list(
            getattr(args, "verdict_file", None) or []
        )
        verdicts, verdict_errors = _load_join_verdicts(state_dir, explicit_verdicts)
        conflicts.extend(verdict_errors)

        if not real_groups:
            conflicts.append(
                {
                    "reason": "no_real_streams",
                    "detail": "preflight-all --exec found no real-bound streams to verify",
                }
            )
            if not verdicts:
                conflicts.append(
                    {
                        "reason": "missing_join_verdict",
                        "detail": "preflight-all --exec requires Vera JOIN verdict(s)",
                    }
                )
            elif not all(v["verdict"] == "PASS" for v in verdicts):
                conflicts.append(
                    {
                        "reason": "join_verdict_not_pass",
                        "detail": "all JOIN verdicts must have VERDICT PASS",
                    }
                )
        else:
            for gkey, group_sids in real_groups.items():
                repo_real, target_branch = gkey
                group_projects = {net["streams"][sid]["project"] for sid in group_sids}
                group_sid_set = set(group_sids)

                matched: list[dict[str, Any]] = []
                for v in verdicts:
                    if v["project"] is not None:
                        if v["project"] in group_projects:
                            matched.append(v)
                    elif set(v["input_refs"].keys()) & group_sid_set:
                        matched.append(v)
                    elif len(real_groups) == 1:
                        matched.append(v)

                if not matched:
                    conflicts.append(
                        {
                            "reason": "missing_join_verdict",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "streams": group_sids,
                        }
                    )
                    continue
                if len(matched) > 1:
                    conflicts.append(
                        {
                            "reason": "ambiguous_join_verdict",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "streams": group_sids,
                            "count": len(matched),
                        }
                    )
                    continue

                jv = matched[0]
                if jv["verdict"] != "PASS":
                    conflicts.append(
                        {
                            "reason": "join_verdict_not_pass",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "streams": group_sids,
                            "verdict": jv["verdict"],
                        }
                    )

                target_tip = group_tips.get(gkey)
                if target_tip:
                    base_proc = _run_git(
                        repo_real,
                        "rev-parse",
                        "--verify",
                        "--end-of-options",
                        f"{jv['base']}^{{commit}}",
                        check=False,
                    )
                    resolved_base = base_proc.stdout.strip() if base_proc.returncode == 0 else None
                    if resolved_base != target_tip:
                        conflicts.append(
                            {
                                "reason": "join_verdict_base_mismatch",
                                "repo_root": repo_real,
                                "target_branch": target_branch,
                                "expected": target_tip,
                                "actual": resolved_base or jv["base"],
                            }
                        )

                # Verify INTEGRATION_REF resolves, differs from target_branch, is not stale, and covers base + inputs
                int_branch = jv["integration_branch"]
                int_sha_raw = jv["integration_sha_raw"]
                if int_branch == target_branch:
                    conflicts.append(
                        {
                            "reason": "join_verdict_integration_ref_invalid",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "detail": f"INTEGRATION_REF branch must differ from target branch {target_branch!r}",
                        }
                    )
                int_proc = _run_git(
                    repo_real,
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    f"{int_sha_raw}^{{commit}}",
                    check=False,
                )
                resolved_int = int_proc.stdout.strip() if int_proc.returncode == 0 else None
                if not resolved_int:
                    conflicts.append(
                        {
                            "reason": "join_verdict_integration_ref_invalid",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "detail": f"INTEGRATION_REF commit not found: {jv['integration_ref']}",
                        }
                    )
                else:
                    branch_chk = _run_git(
                        repo_real,
                        "show-ref",
                        "--verify",
                        "--hash",
                        f"refs/heads/{int_branch}",
                        check=False,
                    )
                    if branch_chk.returncode != 0:
                        conflicts.append(
                            {
                                "reason": "join_verdict_integration_ref_missing",
                                "repo_root": repo_real,
                                "target_branch": target_branch,
                                "detail": f"INTEGRATION_REF branch refs/heads/{int_branch} not found",
                            }
                        )
                    elif branch_chk.stdout.strip() != resolved_int:
                        conflicts.append(
                            {
                                "reason": "join_verdict_integration_ref_stale",
                                "repo_root": repo_real,
                                "target_branch": target_branch,
                                "expected": resolved_int,
                                "actual": branch_chk.stdout.strip(),
                            }
                        )
                    if target_tip and (
                        _run_git(
                            repo_real,
                            "merge-base",
                            "--is-ancestor",
                            target_tip,
                            resolved_int,
                            check=False,
                        ).returncode
                        != 0
                    ):
                        conflicts.append(
                            {
                                "reason": "join_verdict_integration_ref_invalid",
                                "repo_root": repo_real,
                                "target_branch": target_branch,
                                "detail": f"INTEGRATION_REF {resolved_int} is not a descendant of {target_branch}@{target_tip}",
                            }
                        )

                # Verify INPUT_REFS matches exact group streams and recorded verified SHAs
                verdict_sids = set(jv["input_refs"].keys())
                if verdict_sids != group_sid_set:
                    conflicts.append(
                        {
                            "reason": "join_verdict_input_refs_mismatch",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "expected_streams": sorted(group_sid_set),
                            "actual_streams": sorted(verdict_sids),
                        }
                    )
                for sid in group_sids:
                    if sid not in jv["input_refs"]:
                        continue
                    smeta = streams_meta.get(sid) or {}
                    expected_ref_sha = smeta.get("ref")
                    raw_in_ref = jv["input_refs"][sid]
                    in_sha_raw = raw_in_ref.rpartition("@")[2] if "@" in raw_in_ref else raw_in_ref
                    in_proc = _run_git(
                        repo_real,
                        "rev-parse",
                        "--verify",
                        "--end-of-options",
                        f"{in_sha_raw}^{{commit}}",
                        check=False,
                    )
                    resolved_in = in_proc.stdout.strip() if in_proc.returncode == 0 else None
                    if not resolved_in or resolved_in != expected_ref_sha:
                        conflicts.append(
                            {
                                "reason": "join_verdict_input_refs_mismatch",
                                "stream": sid,
                                "expected": expected_ref_sha,
                                "actual": resolved_in or raw_in_ref,
                            }
                        )
                    elif resolved_int and (
                        _run_git(
                            repo_real,
                            "merge-base",
                            "--is-ancestor",
                            resolved_in,
                            resolved_int,
                            check=False,
                        ).returncode
                        != 0
                    ):
                        conflicts.append(
                            {
                                "reason": "join_verdict_integration_ref_invalid",
                                "stream": sid,
                                "detail": f"INTEGRATION_REF {resolved_int} does not include input commit {resolved_in}",
                            }
                        )

                # Verify CONTRACT_DIGESTS against recorded and live contract digests
                exporting_sids = [
                    sid
                    for sid in group_sids
                    if (streams_meta.get(sid) or {}).get("export_globs")
                    or net["streams"][sid].get("contract_exports")
                ]
                cd_map = jv["contract_digests"]
                if exporting_sids and cd_map is None:
                    conflicts.append(
                        {
                            "reason": "missing_join_contract_digests",
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "streams": exporting_sids,
                        }
                    )
                elif cd_map is not None:
                    for sid in exporting_sids:
                        expected_dig = live_digests.get(sid) or (
                            (streams_meta.get(sid) or {}).get("digests") or {}
                        ).get("export")
                        actual_dig = cd_map.get(sid)
                        if not actual_dig or not expected_dig or actual_dig != expected_dig:
                            conflicts.append(
                                {
                                    "reason": "join_verdict_contract_digest_mismatch",
                                    "stream": sid,
                                    "expected": expected_dig,
                                    "actual": actual_dig,
                                }
                            )
                    for cd_sid, cd_val in cd_map.items():
                        if cd_sid not in net["streams"]:
                            conflicts.append(
                                {
                                    "reason": "join_verdict_contract_digest_mismatch",
                                    "stream": cd_sid,
                                    "detail": f"unknown stream {cd_sid!r} in CONTRACT_DIGESTS",
                                }
                            )
                            continue
                        rec_dig = live_digests.get(cd_sid) or (
                            (streams_meta.get(cd_sid) or {}).get("digests") or {}
                        ).get("export")
                        if not rec_dig or cd_val != rec_dig:
                            conflicts.append(
                                {
                                    "reason": "join_verdict_contract_digest_mismatch",
                                    "stream": cd_sid,
                                    "expected": rec_dig,
                                    "actual": cd_val,
                                }
                            )

                if target_tip and resolved_int:
                    verified_groups_meta.append(
                        {
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "base_sha": target_tip,
                            "integration_sha": resolved_int,
                            "integration_ref": jv["integration_ref"],
                            "streams": list(group_sids),
                        }
                    )

        # 7. Contract manifest verification (fail-closed for all exporting streams + explicit manifests)
        explicit_manifests = list(getattr(args, "contract_manifest", None) or [])
        manifests, manifest_errors = _load_contract_manifests(state_dir, explicit_manifests)
        conflicts.extend(manifest_errors)

        verified_manifest_sids: set[str] = set()
        for sid in order:
            smeta = streams_meta.get(sid) or {}
            repo_root = smeta.get("repo_root")
            ref_sha = smeta.get("ref")
            export_globs = smeta.get("export_globs") or net["streams"][sid].get("contract_exports") or []
            if not (repo_root and ref_sha and export_globs):
                continue
            verified_manifest_sids.add(sid)
            if sid not in manifests:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "missing_contract_manifest",
                        "detail": f"stream {sid!r} declares contract_exports but has no contract manifest",
                    }
                )
                continue
            mpath, mdata = manifests[sid]
            proj = net["streams"][sid]["project"]
            if mdata.get("stream") != sid:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_mismatch",
                        "detail": f"manifest stream {mdata.get('stream')!r} != {sid!r}",
                    }
                )
                continue
            if mdata.get("project") != proj:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_mismatch",
                        "detail": f"manifest project {mdata.get('project')!r} != {proj!r}",
                    }
                )
                continue
            mref = str(mdata.get("ref") or "")
            mref_sha = mref.rpartition("@")[2] if "@" in mref else mref
            if mref_sha:
                mref_proc = _run_git(
                    repo_root,
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    f"{mref_sha}^{{commit}}",
                    check=False,
                )
                resolved_mref = mref_proc.stdout.strip() if mref_proc.returncode == 0 else None
            else:
                resolved_mref = None
            if resolved_mref != ref_sha:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_mismatch",
                        "expected": ref_sha,
                        "actual": resolved_mref or mref,
                    }
                )
                continue
            recorded_export = (smeta.get("digests") or {}).get("export")
            if recorded_export and mdata.get("contract_digest") != recorded_export:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_mismatch",
                        "expected": recorded_export,
                        "actual": mdata.get("contract_digest"),
                    }
                )
                continue
            worktree_path = smeta.get("worktree_path") or mdata.get("worktree")
            if not worktree_path or not os.path.isdir(str(worktree_path)):
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_invalid",
                        "detail": f"worktree not found for manifest verification: {worktree_path!r}",
                    }
                )
                continue
            ok_manifest, mpayload, mdetail = _verify_contract_manifest_real(mpath, str(worktree_path))
            if not ok_manifest:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_drift",
                        "detail": mdetail,
                        "payload": mpayload,
                    }
                )

        for sid, (mpath, _) in manifests.items():
            if sid not in verified_manifest_sids and sid not in net["streams"]:
                conflicts.append(
                    {
                        "stream": sid,
                        "reason": "contract_manifest_invalid",
                        "source": str(mpath),
                        "detail": f"contract manifest references unknown stream {sid!r}",
                    }
                )

    if conflicts:
        return 1, {
            "ok": False,
            "phase": "prepare_aborted",
            "conflicts": conflicts,
            "order": order,
        }

    anchor = order[0]
    anchor_proj = net["streams"][anchor]["project"]
    commit_meta: dict[str, Any] = {}
    if run_real and verified_groups_meta:
        commit_meta["preflight_verified_groups"] = verified_groups_meta
    ledger.append_batch(
        [
            {
                "tx": "T_saga_prepare",
                "stream": anchor,
                "project": anchor_proj,
                "consumed": [],
                "produced": ["P_saga_prepare"],
                "meta": {},
            },
            {
                "tx": "T_saga_commit",
                "stream": anchor,
                "project": anchor_proj,
                "consumed": ["P_saga_prepare"],
                "produced": ["P_saga_commit"],
                "meta": commit_meta,
            },
        ]
    )
    return 0, {
        "ok": True,
        "phase": "commit",
        "order": order,
    }


def _safe_rollback_target_branch(
    repo_root: str,
    target_branch: str,
    base_sha: str,
    expected_landed_sha: str | None,
) -> None:
    """Safely roll back target_branch to base_sha using CAS + cleanliness checks.

    Never destroys uncommitted user work or concurrent commits that moved
    target_branch past expected_landed_sha; raises DriverError with manual
    recovery instructions instead.
    """
    cur_tip_proc = _run_git(
        repo_root, "rev-parse", "--verify", f"refs/heads/{target_branch}", check=False
    )
    if cur_tip_proc.returncode != 0 or not cur_tip_proc.stdout.strip():
        raise DriverError(
            f"cannot rollback {target_branch!r} in {repo_root}: target branch ref not found; "
            f"manual recovery required (expected base {base_sha})",
            code=1,
        )
    cur_tip = cur_tip_proc.stdout.strip()
    if cur_tip == base_sha:
        return
    if not expected_landed_sha:
        raise DriverError(
            f"refusing blind rollback of {target_branch!r} in {repo_root}: missing expected "
            f"landed SHA (current tip {cur_tip}, base {base_sha}); manual recovery required",
            code=1,
        )
    if cur_tip != expected_landed_sha:
        raise DriverError(
            f"refusing destructive rollback of {target_branch!r} in {repo_root}: branch moved "
            f"concurrently to {cur_tip} (expected landed SHA {expected_landed_sha}); "
            f"manual recovery required: inspect commits in {base_sha}..{cur_tip} and revert manually",
            code=1,
        )

    primary_on_target, other_wt = _worktree_checked_out_branch(repo_root, target_branch)
    if primary_on_target:
        status_proc = _run_git(repo_root, "status", "--porcelain", check=False)
        if status_proc.returncode != 0 or status_proc.stdout.strip() != "":
            raise DriverError(
                f"refusing destructive git reset --hard on {target_branch!r} in {repo_root}: "
                f"worktree has uncommitted changes; manual recovery required: stash/commit local "
                f"changes, then reset or revert {expected_landed_sha} back to {base_sha}",
                code=1,
            )
        head_proc = _run_git(repo_root, "rev-parse", "--verify", "HEAD", check=False)
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        if head_sha != expected_landed_sha:
            raise DriverError(
                f"refusing destructive git reset --hard on {target_branch!r} in {repo_root}: "
                f"HEAD is {head_sha} (expected {expected_landed_sha}); manual recovery required",
                code=1,
            )
        _run_git(repo_root, "reset", "--hard", base_sha, "--")
    elif other_wt is None:
        _run_git(
            repo_root,
            "update-ref",
            f"refs/heads/{target_branch}",
            base_sha,
            expected_landed_sha,
        )
    else:
        raise DriverError(
            f"cannot rollback {target_branch!r} in {repo_root}: checked out in {other_wt}; "
            f"manual recovery required",
            code=1,
        )


def _execute_compensation(
    net: dict[str, Any],
    ledger: Any,
    order: list[str],
    failed_stream: str | None = None,
    *,
    terminal_streams_out: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    compensated: list[str] = []
    released_locks: list[str] = []
    rolled_back_targets: set[tuple[str, str, str | None]] = set()

    with ledger._locked():
        # 1. Reverse-topological compensation over already-landed streams
        for sid in reversed(order):
            cur_marking = ledger.status()
            cur_toks = cur_marking.get("tokens") or []
            landed_tok = f"P_landed:{sid}"
            if landed_tok in cur_toks:
                smeta = (cur_marking.get("streams") or {}).get(sid, {})
                repo_root = smeta.get("repo_root")
                base_sha = smeta.get("base_sha")
                target_branch = smeta.get("target_branch") or smeta.get("base_branch")
                expected_landed_sha = smeta.get("landed_sha")
                rollback_meta: dict[str, Any] = {"landed_sha": None, "pending_land": None}
                if repo_root and base_sha and target_branch and os.path.isdir(repo_root):
                    repo_real = os.path.realpath(repo_root)
                    target_key = (repo_real, target_branch, expected_landed_sha)
                    if target_key not in rolled_back_targets:
                        _safe_rollback_target_branch(
                            repo_real, target_branch, base_sha, expected_landed_sha
                        )
                        rolled_back_targets.add(target_key)
                    rollback_meta["rolled_back_to"] = base_sha
                ledger.append(
                    tx="T_compensate",
                    stream=sid,
                    project=net["streams"][sid]["project"],
                    consumed=[landed_tok],
                    produced=[f"P_compensated:{sid}"],
                    meta=rollback_meta,
                )
                compensated.append(sid)
                if terminal_streams_out is not None:
                    terminal_streams_out.append(sid)

        # 2. Release all remaining locks and permits on unlanded streams
        #    (and roll back any pending_land recorded before a crash between git move and T_land)
        for sid in reversed(order):
            cur_marking = ledger.status()
            smeta = (cur_marking.get("streams") or {}).get(sid, {})
            pending_land = smeta.get("pending_land")
            if isinstance(pending_land, dict):
                p_repo = pending_land.get("repo_root")
                p_branch = pending_land.get("target_branch")
                p_base = pending_land.get("base_sha")
                p_target = pending_land.get("target_commit")
                if p_repo and p_branch and p_base and p_target and os.path.isdir(str(p_repo)):
                    p_repo_real = os.path.realpath(str(p_repo))
                    p_key = (p_repo_real, str(p_branch), str(p_target))
                    if p_key not in rolled_back_targets:
                        _safe_rollback_target_branch(
                            p_repo_real, str(p_branch), str(p_base), str(p_target)
                        )
                        rolled_back_targets.add(p_key)

        for sid in order:
            cur_marking = ledger.status()
            cur_toks = cur_marking.get("tokens") or []
            smeta = (cur_marking.get("streams") or {}).get(sid, {})
            held_reclaimable = [
                tok
                for tok in (smeta.get("held_tokens") or [])
                if tok.startswith(("P_lock:", "P_permit:"))
            ]
            held_locks = [tok for tok in held_reclaimable if tok.startswith("P_lock:")]
            state_tok = _stream_state_token(cur_toks, sid, _INFLIGHT_STREAM_STATES)
            if not held_reclaimable and state_tok is None:
                continue
            consumed = [state_tok] if state_tok is not None else []
            target_place = f"P_failed:{sid}" if sid == failed_stream else f"P_compensated:{sid}"
            produced = ([target_place] if consumed else []) + held_reclaimable
            if consumed or produced:
                ledger.append(
                    tx="T_compensate",
                    stream=sid,
                    project=net["streams"][sid]["project"],
                    consumed=consumed,
                    produced=produced,
                    meta={
                        "landed_sha": None,
                        "pid": None,
                        "pending_land": None,
                        **_CLEAR_WAIT_META,
                    },
                )
                released_locks.extend(held_locks)
                if consumed and terminal_streams_out is not None:
                    terminal_streams_out.append(sid)

        # 3. Consume P_saga_compensate token on completion so it never leaks
        cur_marking = ledger.status()
        if "P_saga_compensate" in (cur_marking.get("tokens") or []) and order:
            anchor = failed_stream if failed_stream in net["streams"] else order[0]
            ledger.append(
                tx="T_saga_compensate_done",
                stream=anchor,
                project=net["streams"][anchor]["project"],
                consumed=["P_saga_compensate"],
                produced=[],
                meta={},
            )

    return compensated, sorted(released_locks)


def _cmd_land(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)
    prune_targets: list[tuple[str, str]] = []
    with ledger._locked():
        rc, payload = _cmd_land_locked(args, state_dir, net, ledger, prune_targets=prune_targets)
    prune_reasons: dict[str, str] = {}
    for p_sid, p_reason in prune_targets:
        prune_reasons[p_sid] = p_reason
    for p_sid, p_reason in prune_reasons.items():
        _maybe_prune_board_claims(state_dir, p_sid, p_reason)
    return rc, payload


def _cmd_land_locked(
    args: argparse.Namespace,
    state_dir: Path,
    net: dict[str, Any],
    ledger: Any,
    *,
    prune_targets: list[tuple[str, str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    if "P_saga_commit" not in tokens:
        raise DriverError("cannot land without P_saga_commit; run preflight-all first", code=1)

    _, parents, order = _dependency_maps(net)
    streams_meta_init = marking.get("streams") or {}
    for sid in order:
        if f"P_ready_to_land:{sid}" not in tokens:
            raise DriverError(f"stream {sid!r} is not in P_ready_to_land during landing", code=1)

    has_real_bindings = any(
        bool(
            (streams_meta_init.get(sid) or {}).get("repo_root")
            and (streams_meta_init.get(sid) or {}).get("ref")
        )
        for sid in order
    )
    run_real = bool(args.exec or has_real_bindings)
    if args.exec:
        for sid in order:
            smeta = streams_meta_init.get(sid) or {}
            if not (smeta.get("repo_root") and smeta.get("ref")):
                raise DriverError(
                    f"stream {sid!r} is missing repo_root or ref under --exec", code=1
                )

    workspaces = net.get("workspaces") or {}
    landed: list[dict[str, Any]] = []

    # Load verified preflight group bindings (Vera's INTEGRATION_REF + verified BASE)
    verified_groups_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for smeta_val in streams_meta_init.values():
        if not isinstance(smeta_val, dict):
            continue
        for vg in smeta_val.get("preflight_verified_groups") or []:
            if isinstance(vg, dict) and vg.get("repo_root") and vg.get("target_branch"):
                vg_key = (os.path.realpath(str(vg["repo_root"])), str(vg["target_branch"]))
                verified_groups_by_key[vg_key] = vg

    def _fail_and_compensate(failed_sid: str, detail: str | None = None) -> tuple[int, dict[str, Any]]:
        fc = _classify_failure(detail, default="merge_conflict" if detail else "unknown")
        hint = v4_ledger.recovery_hint_for(fc)
        err_hash = (
            hashlib.sha256(detail.encode("utf-8", errors="replace")).hexdigest()
            if detail
            else None
        )
        comp_meta: dict[str, Any] = {
            "failure_class": fc,
            "recovery_hint": hint,
            "error_hash": err_hash,
        }
        if detail:
            comp_meta["error"] = detail
            comp_meta["last_failure"] = detail
        ledger.append(
            tx="T_saga_compensate",
            stream=failed_sid,
            project=net["streams"][failed_sid]["project"],
            consumed=["P_saga_commit"],
            produced=["P_saga_compensate"],
            meta=comp_meta,
        )
        comp_streams: list[str] = []
        compensated, released_locks = _execute_compensation(
            net, ledger, order, failed_stream=failed_sid, terminal_streams_out=comp_streams
        )
        if prune_targets is not None:
            for p_sid in comp_streams:
                prune_targets.append((p_sid, "T_compensate"))
        payload: dict[str, Any] = {
            "ok": False,
            "phase": "compensated",
            "failed_stream": failed_sid,
            "failure_class": fc,
            "error_hash": err_hash,
            "recovery_hint": hint,
            "compensated": compensated,
            "released_locks": released_locks,
        }
        if detail:
            payload["error"] = detail
        return 1, payload

    # Compute transitive ancestors so we only fold same-repo streams into the same landing wave
    # when doing so does not violate any cross-repo topological dependency (e.g. A(r1)->B(r2)->C(r1)).
    ancestors: dict[str, set[str]] = {}
    for sid in order:
        anc: set[str] = set()
        for p in parents.get(sid, []):
            anc.add(p)
            anc.update(ancestors.get(p, set()))
        ancestors[sid] = anc

    units: list[dict[str, Any]] = []
    last_unit_for_gkey: dict[tuple[str, str], int] = {}
    unit_idx_of: dict[str, int] = {}
    for sid in order:
        smeta = streams_meta_init.get(sid) or {}
        repo_root = smeta.get("repo_root")
        ref_sha = smeta.get("ref")
        max_anc_unit = max((unit_idx_of[a] for a in ancestors[sid]), default=-1)
        if run_real and repo_root and ref_sha:
            repo_real = os.path.realpath(repo_root)
            proj = net["streams"][sid]["project"]
            target_branch = (
                smeta.get("target_branch")
                or smeta.get("base_branch")
                or (workspaces.get(proj) or {}).get("default_branch")
                or "main"
            )
            gkey = (repo_real, target_branch)
            prev_idx = last_unit_for_gkey.get(gkey)
            if prev_idx is not None and prev_idx >= max_anc_unit:
                units[prev_idx]["streams"].append((sid, ref_sha))
                unit_idx_of[sid] = prev_idx
            else:
                new_idx = len(units)
                last_unit_for_gkey[gkey] = new_idx
                unit_idx_of[sid] = new_idx
                units.append(
                    {
                        "real": True,
                        "repo_root": repo_real,
                        "target_branch": target_branch,
                        "streams": [(sid, ref_sha)],
                    }
                )
        else:
            new_idx = len(units)
            unit_idx_of[sid] = new_idx
            units.append({"real": False, "streams": [(sid, None)]})

    seen_real_gkeys: set[tuple[str, str]] = set()
    remaining_waves_for_gkey: Counter[tuple[str, str]] = Counter(
        (u["repo_root"], u["target_branch"]) for u in units if u["real"]
    )

    for unit_idx, unit in enumerate(units):
        unit_sids = [sid for sid, _ in unit["streams"]]
        if args.fail_stream and args.fail_stream in unit_sids:
            return _fail_and_compensate(args.fail_stream)

        cur_marking = ledger.status()
        cur_toks = cur_marking.get("tokens") or []
        for sid in unit_sids:
            if f"P_ready_to_land:{sid}" not in cur_toks:
                raise DriverError(f"stream {sid!r} is not in P_ready_to_land during landing", code=1)

        if unit["real"]:
            repo_real = unit["repo_root"]
            target_branch = unit["target_branch"]
            gkey = (repo_real, target_branch)
            is_first_wave_for_gkey = gkey not in seen_real_gkeys
            seen_real_gkeys.add(gkey)
            is_final_wave_for_gkey = remaining_waves_for_gkey[gkey] == 1
            remaining_waves_for_gkey[gkey] -= 1
            stream_refs = unit["streams"]
            try:
                pre_land_base_sha = _run_git(
                    repo_real, "rev-parse", "--verify", f"refs/heads/{target_branch}"
                ).stdout.strip()

                verified_group = verified_groups_by_key.get(gkey)
                if verified_group and is_first_wave_for_gkey:
                    verified_base = verified_group.get("base_sha")
                    if verified_base and pre_land_base_sha != verified_base:
                        raise DriverError(
                            f"target branch {target_branch!r} drifted ahead of verified BASE "
                            f"(expected {verified_base}, actual {pre_land_base_sha})",
                            code=1,
                        )

                primary_on_target, other_wt = _worktree_checked_out_branch(repo_real, target_branch)
                if not primary_on_target and other_wt is not None:
                    raise DriverError(
                        f"target branch {target_branch!r} is checked out in worktree {other_wt}",
                        code=1,
                    )

                if (
                    verified_group
                    and verified_group.get("integration_sha")
                    and (
                        set(unit_sids) == set(verified_group.get("streams") or [])
                        or (
                            is_final_wave_for_gkey
                            and set(unit_sids).issubset(set(verified_group.get("streams") or []))
                        )
                    )
                ):
                    target_commit = str(verified_group["integration_sha"])
                    if (
                        _run_git(
                            repo_real,
                            "merge-base",
                            "--is-ancestor",
                            pre_land_base_sha,
                            target_commit,
                            check=False,
                        ).returncode
                        != 0
                    ):
                        raise DriverError(
                            f"verified INTEGRATION_REF {target_commit} is not a descendant of "
                            f"{target_branch}@{pre_land_base_sha}",
                            code=1,
                        )
                    for sid, ref_sha in stream_refs:
                        if (
                            _run_git(
                                repo_real,
                                "merge-base",
                                "--is-ancestor",
                                ref_sha,
                                target_commit,
                                check=False,
                            ).returncode
                            != 0
                        ):
                            raise DriverError(
                                f"verified INTEGRATION_REF {target_commit} does not include "
                                f"stream {sid!r} ref {ref_sha}",
                                code=1,
                            )
                elif len(stream_refs) == 1:
                    single_sid, single_ref = stream_refs[0]
                    if (
                        _run_git(
                            repo_real,
                            "merge-base",
                            "--is-ancestor",
                            pre_land_base_sha,
                            single_ref,
                            check=False,
                        ).returncode
                        != 0
                    ):
                        raise DriverError(
                            f"stream {single_sid!r} ref {single_ref} is not a descendant of "
                            f"{target_branch}@{pre_land_base_sha}",
                            code=1,
                        )
                    target_commit = single_ref
                else:
                    target_commit = _integrate_streams_in_temp_worktree(
                        repo_real,
                        target_branch,
                        pre_land_base_sha,
                        stream_refs,
                    )

                # Re-verify worktree cleanliness and CAS right before mutating git
                cur_ref_before_move = _run_git(
                    repo_real, "rev-parse", "--verify", f"refs/heads/{target_branch}"
                ).stdout.strip()
                if cur_ref_before_move != pre_land_base_sha:
                    raise DriverError(
                        f"target branch {target_branch!r} moved concurrently before landing "
                        f"(expected {pre_land_base_sha}, actual {cur_ref_before_move})",
                        code=1,
                    )
                if primary_on_target:
                    st_proc = _run_git(repo_real, "status", "--porcelain", check=False)
                    if st_proc.returncode != 0 or st_proc.stdout.strip() != "":
                        raise DriverError(
                            f"target repo {repo_real} is dirty before landing {target_branch!r}",
                            code=1,
                        )
                    head_before_move = _run_git(
                        repo_real, "rev-parse", "--verify", "HEAD"
                    ).stdout.strip()
                    if head_before_move != pre_land_base_sha:
                        raise DriverError(
                            f"HEAD in {repo_real} moved concurrently before landing "
                            f"(expected {pre_land_base_sha}, actual {head_before_move})",
                            code=1,
                        )

                # Persist pre-mutation landing intent so a crash between git ref move and
                # T_land still leaves a deterministic rollback target for compensation.
                intent_sid = stream_refs[0][0]
                ledger.append(
                    tx="T_land_intent",
                    stream=intent_sid,
                    project=net["streams"][intent_sid]["project"],
                    consumed=[],
                    produced=[],
                    meta={
                        "pending_land": {
                            "repo_root": repo_real,
                            "target_branch": target_branch,
                            "base_sha": pre_land_base_sha,
                            "target_commit": target_commit,
                            "streams": list(unit_sids),
                        }
                    },
                )

                if primary_on_target:
                    _run_git(repo_real, "merge", "--ff-only", "--", target_commit)
                else:
                    _run_git(
                        repo_real,
                        "update-ref",
                        f"refs/heads/{target_branch}",
                        target_commit,
                        pre_land_base_sha,
                    )
                landed_sha = _run_git(
                    repo_real, "rev-parse", "--verify", f"refs/heads/{target_branch}"
                ).stdout.strip()
            except DriverError as exc:
                return _fail_and_compensate(stream_refs[0][0], detail=str(exc))

            batch_specs: list[dict[str, Any]] = []
            for s_idx, (sid, _) in enumerate(stream_refs):
                smeta = (cur_marking.get("streams") or {}).get(sid, {})
                held_locks = [
                    tok for tok in (smeta.get("held_tokens") or []) if tok.startswith("P_lock:")
                ]
                consumed = [f"P_ready_to_land:{sid}"]
                if unit_idx == len(units) - 1 and s_idx == len(stream_refs) - 1:
                    consumed.append("P_saga_commit")
                land_meta: dict[str, Any] = {
                    "landed_sha": landed_sha,
                    "base_sha": pre_land_base_sha,
                    "repo_root": repo_real,
                    "target_branch": target_branch,
                    "pending_land": None,
                }
                batch_specs.append(
                    {
                        "tx": "T_land",
                        "stream": sid,
                        "project": net["streams"][sid]["project"],
                        "consumed": consumed,
                        "produced": [f"P_landed:{sid}"] + held_locks,
                        "meta": land_meta,
                    }
                )
                landed.append(
                    {
                        "stream": sid,
                        "landed_sha": landed_sha,
                        "base_sha": pre_land_base_sha,
                        "repo_root": repo_real,
                        "target_branch": target_branch,
                    }
                )
            try:
                ledger.append_batch(batch_specs)
            except BaseException:
                try:
                    _safe_rollback_target_branch(
                        repo_real, target_branch, pre_land_base_sha, landed_sha
                    )
                except BaseException:
                    pass
                raise
            if prune_targets is not None:
                for sid, _ in stream_refs:
                    prune_targets.append((sid, "T_land"))
        else:
            sid = unit_sids[0]
            smeta = (cur_marking.get("streams") or {}).get(sid, {})
            held_locks = [
                tok for tok in (smeta.get("held_tokens") or []) if tok.startswith("P_lock:")
            ]
            landed_sha = hashlib.sha256(f"land:{sid}:{cur_marking['seq']}".encode("utf-8")).hexdigest()[:40]
            consumed = [f"P_ready_to_land:{sid}"]
            if unit_idx == len(units) - 1:
                consumed.append("P_saga_commit")
            ledger.append(
                tx="T_land",
                stream=sid,
                project=net["streams"][sid]["project"],
                consumed=consumed,
                produced=[f"P_landed:{sid}"] + held_locks,
                meta={"landed_sha": landed_sha},
            )
            landed.append({"stream": sid, "landed_sha": landed_sha})
            if prune_targets is not None:
                prune_targets.append((sid, "T_land"))

    return 0, {
        "ok": True,
        "phase": "landed",
        "order": order,
        "landed": landed,
    }


def _cmd_compensate(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)
    comp_streams: list[str] = []
    with ledger._locked():
        marking = _require_initialized_marking(ledger)
        tokens = marking.get("tokens") or []

        _, _, order = _dependency_maps(net)
        if "P_saga_commit" in tokens:
            anchor = order[0]
            ledger.append(
                tx="T_saga_compensate",
                stream=anchor,
                project=net["streams"][anchor]["project"],
                consumed=["P_saga_commit"],
                produced=["P_saga_compensate"],
                meta={},
            )

        compensated, released_locks = _execute_compensation(
            net, ledger, order, failed_stream=None, terminal_streams_out=comp_streams
        )
    for p_sid in dict.fromkeys(comp_streams):
        _maybe_prune_board_claims(state_dir, p_sid, "T_compensate")
    return 0, {
        "ok": True,
        "phase": "compensated",
        "compensated": compensated,
        "released_locks": released_locks,
    }


def _cmd_extend(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    add_streams: list[dict[str, Any]] = []
    for raw_prop in getattr(args, "propose_stream", None) or []:
        prop_path = Path(raw_prop)
        try:
            is_prop_file = prop_path.is_file()
        except OSError:
            is_prop_file = False
        prop_text = prop_path.read_text(encoding="utf-8") if is_prop_file else raw_prop
        try:
            parsed_prop = json.loads(prop_text)
        except json.JSONDecodeError as exc:
            raise DriverError(f"malformed --propose-stream: {exc}", code=2) from exc
        items = parsed_prop if isinstance(parsed_prop, list) else [parsed_prop]
        for item in items:
            if not isinstance(item, dict):
                raise DriverError("--propose-stream entry must be a JSON object", code=2)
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
            raise DriverError(f"malformed --add-stream-json: {exc}", code=2) from exc
        if isinstance(parsed, dict):
            add_streams.append(parsed)
        elif isinstance(parsed, list):
            add_streams.extend(parsed)
        else:
            raise DriverError("--add-stream-json must decode to a JSON object or array", code=2)
    if args.add_plan:
        existing_net = _load_net(state_dir)
        try:
            plan_data = v4_net.parse_plan(
                args.add_plan, workspaces=existing_net.get("workspaces") or None
            )
        except v4_net.V4NetError as exc:
            raise DriverError(str(exc), code=2, payload={"ok": False, "error": str(exc)}) from exc
        add_streams.extend(plan_data["streams"])

    net_path = state_dir / NET_FILENAME
    ledger_net_path = state_dir / LEDGER_NET_FILENAME

    def _txn(ctx: Any) -> dict[str, Any]:
        net = _load_net(state_dir)
        try:
            updated, report = v4_net.extend_net(
                net,
                add_edges=args.add_edge or [],
                add_locks=args.add_lock or [],
                add_streams=add_streams,
            )
        except v4_net.V4NetError as exc:
            payload = (
                exc.details.get("report")
                if isinstance(getattr(exc, "details", None), dict)
                else None
            )
            raise DriverError(
                str(exc), code=2, payload=payload or {"ok": False, "error": str(exc)}
            ) from exc

        old_spec = _build_ledger_net_spec(net)
        new_spec = _build_ledger_net_spec(updated)

        old_tokens = Counter(old_spec["tokens"])
        new_tokens = Counter(new_spec["tokens"])
        delta = new_tokens - old_tokens
        minted: list[str] = []
        for tok in sorted(delta):
            minted.extend([tok] * delta[tok])

        cur_marking = ctx.marking
        cur_tokens = cur_marking.get("tokens") or []
        new_stream_ids = [sid for sid in updated["streams"] if sid not in net["streams"]]

        old_adj, _, _ = _dependency_maps(net)
        new_adj, _, _ = _dependency_maps(updated)

        old_edges: set[tuple[str, str]] = {
            (u, v) for u, targets in old_adj.items() for v in targets
        }
        new_edges: list[tuple[str, str]] = sorted(
            (u, v)
            for u, targets in new_adj.items()
            for v in targets
            if (u, v) not in old_edges
        )

        to_invalidate: deque[str] = deque()
        seen_invalidate: set[str] = set()
        for u, v in new_edges:
            up_ready = f"P_ready_to_land:{u}" in cur_tokens or f"P_landed:{u}" in cur_tokens
            ctok = f"P_contract:{u}->{v}"
            if up_ready:
                if ctok not in cur_tokens and ctok not in minted:
                    minted.append(ctok)
            else:
                v_state = _stream_state_token(cur_tokens, v, _INFLIGHT_STREAM_STATES)
                if v_state is not None and v not in seen_invalidate:
                    seen_invalidate.add(v)
                    to_invalidate.append(v)

        minted.sort()
        anchor = new_stream_ids[0] if new_stream_ids else next(iter(updated["streams"]))
        evt = ctx.emit(
            tx="T_extend",
            stream=anchor,
            project=updated["streams"][anchor]["project"],
            consumed=[],
            produced=minted,
            meta={
                "add_edge": list(args.add_edge or []),
                "add_lock": list(args.add_lock or []),
                "added_streams": new_stream_ids,
                "minted": minted,
            },
        )

        invalidated: list[str] = []
        while to_invalidate:
            target = to_invalidate.popleft()
            live_toks = cur_marking.get("tokens") or []
            t_state = _stream_state_token(live_toks, target, _INFLIGHT_STREAM_STATES)
            if t_state is None:
                continue
            t_meta = (cur_marking.get("streams") or {}).get(target, {})
            held_reclaimable = [
                tok
                for tok in (t_meta.get("held_tokens") or [])
                if tok.startswith(("P_lock:", "P_permit:"))
            ]
            out_contracts = [
                f"P_contract:{target}->{nxt}"
                for nxt in new_adj.get(target, [])
                if f"P_contract:{target}->{nxt}" in live_toks
            ]
            ctx.emit(
                tx="T_invalidate",
                stream=target,
                project=updated["streams"][target]["project"],
                consumed=[t_state] + out_contracts,
                produced=[f"P_pending:{target}"] + held_reclaimable,
                meta={
                    "verdict": None,
                    "pid": None,
                    "invalidated_by": "T_extend",
                    **_CLEAR_WAIT_META,
                },
            )
            invalidated.append(target)
            for nxt in new_adj.get(target, []):
                if nxt not in seen_invalidate:
                    seen_invalidate.add(nxt)
                    to_invalidate.append(nxt)

        return {
            "updated": updated,
            "new_spec": new_spec,
            "added_streams": new_stream_ids,
            "minted": minted,
            "invalidated": invalidated,
            "report": report,
            "event": evt,
        }

    def _persist(_marking: dict[str, Any], _events: list[dict[str, Any]], tx_res: dict[str, Any]) -> None:
        old_net_bytes = net_path.read_bytes() if net_path.is_file() else None
        old_ledger_net_bytes = ledger_net_path.read_bytes() if ledger_net_path.is_file() else None
        try:
            _atomic_write_json_0600(net_path, tx_res["updated"])
            _atomic_write_json_0600(ledger_net_path, tx_res["new_spec"])
        except BaseException:
            if old_net_bytes is not None:
                try:
                    _atomic_write_json_0600(net_path, json.loads(old_net_bytes.decode("utf-8")))
                except BaseException:
                    pass
            if old_ledger_net_bytes is not None:
                try:
                    _atomic_write_json_0600(
                        ledger_net_path, json.loads(old_ledger_net_bytes.decode("utf-8"))
                    )
                except BaseException:
                    pass
            raise

    _, tx_res = ledger.run_locked_transaction(_txn, on_persist=_persist)
    return 0, {
        "ok": True,
        "transition": "T_extend",
        "added_streams": tx_res["added_streams"],
        "minted": tx_res["minted"],
        "invalidated": tx_res["invalidated"],
        "report": tx_res["report"],
        "event": tx_res["event"],
    }


def _cmd_replay(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.replay(reclaim_dead_pids=args.reclaim_dead_pids)
    return 0, marking


def _cmd_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.status()
    streams = marking.get("streams")
    if isinstance(streams, dict):
        for smeta in streams.values():
            if isinstance(smeta, dict):
                fc = smeta.get("failure_class")
                if fc and not smeta.get("recovery_hint"):
                    smeta["recovery_hint"] = v4_ledger.recovery_hint_for(fc)
    return 0, marking


_INFLIGHT_STREAM_STATES = (
    "P_ready_to_land",
    "P_active",
    "P_waiting",
    "P_verifying",
    "P_recovering",
)

_CLEAR_WAIT_META: dict[str, Any] = {
    "wait_reason": None,
    "wake_on": None,
    "wait_until": None,
}

_ALL_STREAM_STATES = (
    "P_pending",
    "P_active",
    "P_waiting",
    "P_verifying",
    "P_recovering",
    "P_ready_to_land",
    "P_landed",
    "P_compensated",
    "P_failed",
)


def _infer_brief_transition(state_token: str | None) -> str:
    if not state_token:
        return "T_spawn"
    prefix = state_token.split(":", 1)[0]
    if prefix == "P_pending":
        return "T_spawn"
    if prefix == "P_waiting":
        return "T_wake"
    if prefix in ("P_recovering", "P_failed"):
        return "T_retry"
    if prefix in ("P_active", "P_verifying", "P_ready_to_land"):
        return "T_verify"
    return "T_spawn"


def _collect_upstream_diff(
    repo_root: str,
    base_sha: str,
    tip_sha: str,
) -> dict[str, Any] | None:
    if not (repo_root and base_sha and tip_sha and os.path.isdir(repo_root)):
        return None
    stat_proc = _run_git(repo_root, "diff", "--stat", f"{base_sha}..{tip_sha}", "--", check=False)
    if stat_proc.returncode != 0:
        return None
    names_proc = _run_git(
        repo_root, "diff", "--name-only", f"{base_sha}..{tip_sha}", "--", check=False
    )
    if names_proc.returncode != 0:
        return None
    changed_files = [ln.strip() for ln in names_proc.stdout.splitlines() if ln.strip()]
    diff_stat = stat_proc.stdout.strip()
    if not changed_files and not diff_stat:
        return None
    return {
        "base": base_sha,
        "tip": tip_sha,
        "changed_files": changed_files,
        "diff_stat": diff_stat,
    }


def _format_brief_markdown(brief: dict[str, Any]) -> str:
    sid = brief["stream"]
    tx = brief["transition"]
    checkout = brief.get("checkout") or brief.get("workspace") or "(unassigned)"
    branch_label = brief.get("stream_branch") or brief.get("target_branch") or ""
    checkout_part = f"{checkout} ({branch_label})" if branch_label else str(checkout)

    lines: list[str] = [
        f"WORKFLOW: v4  STREAM {sid}  TRANSITION {tx}  CHECKOUT {checkout_part}",
        f"PROJECT: {brief['project']}",
    ]
    if brief.get("workspace"):
        lines.append(f"WORKSPACE: {brief['workspace']}")
    if brief.get("target_branch"):
        lines.append(f"TARGET_BRANCH: {brief['target_branch']}")
    if brief.get("state"):
        lines.append(f"STATE: {brief['state']}")
    if brief.get("ref"):
        lines.append(f"REF: {brief['ref']}")
    if brief.get("base_sha"):
        lines.append(f"BASE: {brief['base_sha']}")

    if brief.get("goal"):
        lines.append(f"GOAL: {brief['goal']}")

    writes = brief.get("write_ownership") or []
    lines.append(f"WRITE OWNERSHIP: {', '.join(writes) if writes else 'none'}")

    reads = brief.get("reads") or []
    if reads:
        lines.append(f"READS: {', '.join(reads)}")

    do_not_edit = brief.get("do_not_edit") or []
    if do_not_edit:
        lines.append(f"DO NOT EDIT: {', '.join(do_not_edit)}")

    if brief.get("accept"):
        lines.append(f"ACCEPT: {brief['accept']}")

    exports = brief.get("contract_exports") or []
    if exports:
        lines.append(f"CONTRACT_EXPORTS: {', '.join(exports)}")

    bindings = brief.get("contract_bindings") or []
    if bindings:
        rendered_bindings: list[str] = []
        for b in bindings:
            paths_str = ",".join(b.get("paths") or []) or "*"
            dig = b.get("expected_digest") or "pending"
            rendered_bindings.append(f"{b['upstream']}({paths_str})={dig}")
        lines.append(f"CONTRACT_BINDINGS: {'; '.join(rendered_bindings)}")

    up_diffs = brief.get("upstream_diffs") or []
    if up_diffs:
        lines.append("")
        lines.append("## UPSTREAM_DIFFS")
        for ud in up_diffs:
            lines.append(f"### {ud['stream']} ({ud['base'][:12]}..{ud['tip'][:12]})")
            if ud.get("changed_files"):
                lines.append(f"Changed files: {', '.join(ud['changed_files'])}")
            if ud.get("diff_stat"):
                lines.append("```")
                lines.append(ud["diff_stat"])
                lines.append("```")

    last_fail = brief.get("last_failure")
    if isinstance(last_fail, dict):
        lines.append("")
        lines.append("## LAST_FAILURE")
        lines.append(f"- failure_class: {last_fail.get('failure_class') or 'unknown'}")
        if last_fail.get("error_hash"):
            lines.append(f"- error_hash: {last_fail['error_hash']}")
        lines.append(
            f"- attempt: {last_fail.get('attempt', 0)} (repeat_count: {last_fail.get('repeat_count', 0)})"
        )
        if last_fail.get("recovery_hint"):
            lines.append(f"- recovery_hint: {last_fail['recovery_hint']}")
        if last_fail.get("message"):
            lines.append(f"- message: {last_fail['message']}")

    return "\n".join(lines)


def _cmd_brief(args: argparse.Namespace) -> tuple[int, Any]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []
    streams_meta = marking.get("streams") or {}
    smeta = streams_meta.get(sid) or {}

    state_tok = _stream_state_token(tokens, sid, _ALL_STREAM_STATES)
    transition = args.transition or _infer_brief_transition(state_tok)

    project = stream["project"]
    ws = (net.get("workspaces") or {}).get(project) or {}
    workspace = (
        smeta.get("repo_root")
        or ws.get("repo_root")
        or stream.get("repo")
        or None
    )
    target_branch = (
        smeta.get("target_branch")
        or smeta.get("base_branch")
        or ws.get("default_branch")
        or stream.get("base")
        or None
    )

    _, parents, _ = _dependency_maps(net)
    upstream_ids = sorted(parents.get(sid, []))

    contract_bindings: list[dict[str, Any]] = []
    upstream_diffs: list[dict[str, Any]] = []
    for up in upstream_ids:
        up_stream = net["streams"][up]
        up_meta = streams_meta.get(up) or {}
        up_paths = list(up_meta.get("export_globs") or up_stream.get("contract_exports") or [])
        expected_digest = (
            (smeta.get("digests") or {}).get(f"upstream:{up}")
            or (up_meta.get("digests") or {}).get("export")
            or None
        )
        contract_bindings.append(
            {
                "upstream": up,
                "project": up_stream["project"],
                "paths": up_paths,
                "expected_digest": expected_digest,
                "ref": up_meta.get("ref") or up_meta.get("landed_sha"),
            }
        )

        up_repo = (
            up_meta.get("repo_root")
            or ((net.get("workspaces") or {}).get(up_stream["project"]) or {}).get("repo_root")
            or up_stream.get("repo")
            or ""
        )
        up_base = up_meta.get("base_sha")
        up_tip = up_meta.get("ref") or up_meta.get("landed_sha")
        if up_repo and up_base and up_tip:
            diff_info = _collect_upstream_diff(str(up_repo), str(up_base), str(up_tip))
            if diff_info is not None:
                diff_entry = {"stream": up}
                diff_entry.update(diff_info)
                upstream_diffs.append(diff_entry)

    fc = smeta.get("failure_class")
    err_hash = smeta.get("error_hash")
    last_msg = smeta.get("last_failure")
    hint = smeta.get("recovery_hint") or v4_ledger.recovery_hint_for(fc)
    last_failure: dict[str, Any] | None = None
    if any(v is not None for v in (fc, err_hash, last_msg)):
        last_failure = {
            "attempt": int(smeta.get("attempt") or 0),
            "repeat_count": int(smeta.get("repeat_count") or 0),
            "failure_class": fc or "unknown",
            "error_hash": err_hash,
            "recovery_hint": hint or v4_ledger.recovery_hint_for(fc or "unknown"),
            "message": last_msg,
        }

    brief_data: dict[str, Any] = {
        "ok": True,
        "stream": sid,
        "transition": transition,
        "context_mode": str(smeta.get("context_mode") or stream.get("context_mode") or "fresh"),
        "state": state_tok,
        "project": project,
        "workspace": workspace,
        "checkout": smeta.get("worktree_path"),
        "stream_branch": smeta.get("stream_branch"),
        "target_branch": target_branch,
        "base_sha": smeta.get("base_sha"),
        "ref": smeta.get("ref"),
        "goal": stream.get("goal") or None,
        "write_ownership": list(stream.get("write") or []),
        "reads": list(stream.get("reads") or stream.get("read") or []),
        "do_not_edit": list(stream.get("do_not_edit") or []),
        "accept": stream.get("accept") or None,
        "contract_exports": list(stream.get("contract_exports") or []),
        "contract_bindings": contract_bindings,
        "upstream_diffs": upstream_diffs,
        "last_failure": last_failure,
    }

    if args.format == "json":
        return 0, brief_data
    return 0, _format_brief_markdown(brief_data)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v4-driver.py",
        description="Workflow v4 CWF-net orchestration driver.",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Compile, verify, and initialize a v4 workflow net.")
    p_init.add_argument("--plan", required=True, help="Path to plan file (kv or JSON).")
    p_init.add_argument("--state-dir", required=True, help="Directory holding net and ledger state.")
    p_init.add_argument("--workspaces", default=None, help="Optional path to workspaces.json.")
    p_init.add_argument(
        "--validate-workspaces",
        action="store_true",
        help="Validate workspaces via v2-workspace.py and verify real non-overlapping git repos.",
    )
    p_init.add_argument("--limits-json", default=None, help="Optional JSON limits override.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing state.")

    p_spawn = sub.add_parser("spawn", help="Spawn a stream worker (T_spawn).")
    p_spawn.add_argument("--state-dir", required=True, help="State directory.")
    p_spawn.add_argument("--stream", required=True, help="Stream identifier.")
    p_spawn.add_argument("--pid", type=int, default=None, help="Optional worker PID.")
    p_spawn.add_argument("--repo-root", default=None, help="Real Git repository root for worktree creation.")
    p_spawn.add_argument("--base", default=None, help="Base branch@sha or branch for real worktree.")
    p_spawn.add_argument("--task-id", default=None, help="Task identifier for worktree placement.")

    p_verify = sub.add_parser("verify", help="Record verification verdict (PASS or FAIL).")
    p_verify.add_argument("--state-dir", required=True, help="State directory.")
    p_verify.add_argument("--stream", required=True, help="Stream identifier.")
    p_verify.add_argument("--verdict", default=None, choices=["PASS", "FAIL"], help="Synthetic or Vera verdict.")
    p_verify.add_argument("--digest", default=None, help="Contract export SHA-256 digest.")
    p_verify.add_argument("--error-hash", default=None, help="Failure error hash for stagnation tracking.")
    p_verify.add_argument(
        "--failure-class",
        default=None,
        choices=list(v4_ledger.VALID_FAILURE_CLASSES),
        help="Typed failure class (auto-classified from mechanical/merge failures when omitted).",
    )
    p_verify.add_argument("--failure-message", default=None, help="Optional concise failure summary for T_retry brief.")
    p_verify.add_argument("--worktree", default=None, help="Real Git worktree path for v2-gate.py verification.")
    p_verify.add_argument("--base", default=None, help="Base branch@sha for v2-gate.py verification.")
    p_verify.add_argument("--write", action="append", default=[], help="Write ownership glob (repeatable).")
    p_verify.add_argument("--verdict-file", default=None, help="Optional Vera verdict file for Stage 2 v2-gate.py.")
    p_verify.add_argument("--export-globs", action="append", default=[], help="Exported contract glob (repeatable).")
    p_verify.add_argument("--contract-manifest", default=None, help="Optional contract manifest JSON to verify in Stage 1.")
    p_verify.add_argument(
        "--mechanical-only",
        action="store_true",
        help="Run Stage 1 deterministic mechanical gates only without evaluating Vera verdict or mutating ledger.",
    )
    p_verify.add_argument("--mech-cmd", action="append", default=[], help="Repeatable mechanical gate command in worktree.")
    p_verify.add_argument("--lint-cmd", action="append", default=[], help="Repeatable lint gate command in worktree.")
    p_verify.add_argument("--test-cmd", action="append", default=[], help="Repeatable test gate command in worktree.")
    p_verify.add_argument(
        "--mech-timeout",
        type=int,
        default=DEFAULT_MECH_TIMEOUT_SEC,
        help=f"Timeout in seconds per mechanical gate command (default: {DEFAULT_MECH_TIMEOUT_SEC}).",
    )
    p_verify.add_argument("--exec", action="store_true", help="Execute real v2-gate.py and v2-contract.py checks.")

    p_recover = sub.add_parser("recover", help="Retry a recovering stream (T_retry).")
    p_recover.add_argument("--state-dir", required=True, help="State directory.")
    p_recover.add_argument("--stream", required=True, help="Stream identifier.")
    p_recover.add_argument("--pid", type=int, default=None, help="Optional new worker PID.")

    p_pre = sub.add_parser("preflight-all", help="Phase 1 Saga AND-join preflight.")
    p_pre.add_argument("--state-dir", required=True, help="State directory.")
    p_pre.add_argument("--conflict-stream", default=None, help="Inject preflight conflict on stream.")
    p_pre.add_argument(
        "--join-verdict",
        action="append",
        default=[],
        help="Path (or project=path) to Vera JOIN verdict file (repeatable).",
    )
    p_pre.add_argument(
        "--verdict-file",
        action="append",
        default=[],
        help="Alias for --join-verdict (repeatable).",
    )
    p_pre.add_argument(
        "--contract-manifest",
        action="append",
        default=[],
        help="Path (or stream=path) to JSON contract manifest emitted by v2-contract.py (repeatable).",
    )
    p_pre.add_argument("--exec", action="store_true", help="Run real Git/contract/JOIN preflight checks.")

    p_land = sub.add_parser("land", help="Phase 2 Saga topological landing.")
    p_land.add_argument("--state-dir", required=True, help="State directory.")
    p_land.add_argument("--fail-stream", default=None, help="Inject mid-landing failure on stream.")
    p_land.add_argument("--exec", action="store_true", help="Execute real Git fast-forward landing.")

    p_comp = sub.add_parser("compensate", help="Run reverse-topological Saga compensation.")
    p_comp.add_argument("--state-dir", required=True, help="State directory.")

    p_replay = sub.add_parser("replay", help="Replay ledger journal and optionally reclaim dead PIDs.")
    p_replay.add_argument("--state-dir", required=True, help="State directory.")
    p_replay.add_argument("--reclaim-dead-pids", action="store_true", help="Reclaim orphaned tokens.")

    p_extend = sub.add_parser("extend", help="Dynamically extend net and mint new tokens.")
    p_extend.add_argument("--state-dir", required=True, help="State directory.")
    p_extend.add_argument("--add-edge", action="append", default=[], help="Directed edge 'u:v'.")
    p_extend.add_argument("--add-lock", action="append", default=[], help="Write lock 'stream:project:path'.")
    p_extend.add_argument("--add-stream-json", action="append", default=[], help="JSON object/array of new stream(s).")
    p_extend.add_argument("--add-plan", default=None, help="Plan file containing new stream(s).")
    p_extend.add_argument("--propose-stream", action="append", default=[], help="Worker-proposed stream spec (JSON string or path) validated fail-closed.")

    p_wait = sub.add_parser("wait", help="Suspend an active stream into P_waiting, releasing permits.")
    p_wait.add_argument("--state-dir", required=True, help="State directory.")
    p_wait.add_argument("--stream", required=True, help="Stream identifier.")
    p_wait.add_argument("--reason", default="blocked", help="Reason for waiting.")
    p_wait.add_argument("--wake-on", default=None, help="Optional upstream contract or event trigger.")
    p_wait.add_argument("--wait-until", default=None, help="Optional UTC ISO-8601 expiry timestamp.")

    p_wake = sub.add_parser("wake", help="Resume a waiting stream into P_active, re-acquiring permits.")
    p_wake.add_argument("--state-dir", required=True, help="State directory.")
    p_wake.add_argument("--stream", required=True, help="Stream identifier.")
    p_wake.add_argument("--pid", type=int, default=None, help="Optional worker PID on wake.")

    p_status = sub.add_parser("status", help="Print current marking snapshot.")
    p_status.add_argument("--state-dir", required=True, help="State directory.")

    p_brief = sub.add_parser("brief", help="Compile a compact, deterministic per-transition worker brief.")
    p_brief.add_argument("--run-dir", "--state-dir", dest="state_dir", required=True, help="Run/state directory.")
    p_brief.add_argument("--stream", required=True, help="Stream identifier.")
    p_brief.add_argument(
        "--transition",
        default=None,
        choices=["T_spawn", "T_retry", "T_verify", "T_wake"],
        help="Target transition (inferred from current stream state when omitted).",
    )
    p_brief.add_argument(
        "--format",
        default="markdown",
        choices=["markdown", "json"],
        help="Output format (default: markdown).",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    dispatch = {
        "init": _cmd_init,
        "spawn": _cmd_spawn,
        "verify": _cmd_verify,
        "recover": _cmd_recover,
        "wait": _cmd_wait,
        "wake": _cmd_wake,
        "preflight-all": _cmd_preflight_all,
        "land": _cmd_land,
        "compensate": _cmd_compensate,
        "extend": _cmd_extend,
        "replay": _cmd_replay,
        "status": _cmd_status,
        "brief": _cmd_brief,
    }

    try:
        rc, payload = dispatch[args.cmd](args)
    except DriverError as exc:
        if exc.payload is not None:
            print(json.dumps(exc.payload, sort_keys=True, indent=2, ensure_ascii=True))
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except v4_ledger.LedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code

    if isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
