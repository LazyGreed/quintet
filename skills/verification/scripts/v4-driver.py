#!/usr/bin/env python3
"""Workflow v4 Colored Workflow Net (CWF-net) orchestration driver (ADR 0010).

Pure Python 3 stdlib only. Integrates `v4-net.py` (compiler + polynomial
soundness verifier + early-cutoff evaluator) and `v4-ledger.py` (event-sourced
flock-locked marking ledger + crash replay) with zero duplicated net/ledger logic.
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
NET_FILENAME = "net.json"
LEDGER_NET_FILENAME = "ledger-net.json"

_V2_WORKSPACE_SCRIPT = _SCRIPTS_DIR / "v2-workspace.py"
_WORKTREE_PLACEMENT_SCRIPT = _SCRIPTS_DIR / "worktree-placement.py"
_V2_CONTRACT_SCRIPT = _SCRIPTS_DIR / "v2-contract.py"
_V2_GATE_SCRIPT = _SCRIPTS_DIR / "v2-gate.py"

_GIT_ENV_DROP = frozenset({
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_EXTERNAL_DIFF",
})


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


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ADVICE="0",
    )
    return env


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
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp-",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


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
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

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

    meta: dict[str, Any] = {"pid": args.pid}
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
        task_id = _sanitize_task_id(args.task_id) if args.task_id else _sanitize_task_id(state_dir.name)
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
            raise DriverError(f"worktree-placement.py create failed for {sid!r}: {detail}", code=1)
        try:
            wt_info = json.loads(wt_proc.stdout)
        except json.JSONDecodeError as exc:
            raise DriverError(f"malformed JSON from worktree-placement.py: {exc}", code=1) from exc
        wt_meta = {
            "repo_root": repo_root,
            "worktree_path": wt_info["worktree"],
            "base_branch": base_branch,
            "target_branch": base_branch,
            "base_sha": base_sha,
            "stream_branch": wt_info["branch"],
        }
        meta.update(wt_meta)

    evt = ledger.append(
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
    return 0, resp


def _stream_state_token(tokens: list[str], sid: str, states: tuple[str, ...]) -> str | None:
    for prefix in states:
        tok = f"{prefix}:{sid}"
        if tok in tokens:
            return tok
    return None


def _cmd_verify(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []
    smeta = (marking.get("streams") or {}).get(sid, {})

    active_tok = f"P_active:{sid}"
    ready_tok = f"P_ready_to_land:{sid}"
    verifying_tok = f"P_verifying:{sid}"
    inflight_states = ("P_ready_to_land", "P_active", "P_verifying", "P_recovering")

    real_mode = bool(args.worktree or args.exec)
    real_head_sha: str | None = None
    real_worktree: str | None = None
    real_export_globs: list[str] = []
    real_repo_root: str | None = None
    real_base_branch: str | None = None
    real_base_sha: str | None = None
    real_error_hash: str | None = None
    real_gate_detail: str | None = None

    if real_mode:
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

        gate_cmd = [
            sys.executable,
            str(_V2_GATE_SCRIPT),
            "verify-stream",
            "--stream",
            sid,
            "--worktree",
            real_worktree,
            "--base",
            base_arg,
        ]
        for w in writes:
            gate_cmd.extend(["--write", w])
        if stream.get("project"):
            gate_cmd.extend(["--project", stream["project"]])
        if args.verdict_file:
            expected_ref = f"{wt_branch}@{real_head_sha}" if wt_branch else real_head_sha
            gate_cmd.extend(
                [
                    "--landing",
                    "--expected-ref",
                    expected_ref,
                    "--verdict-file",
                    args.verdict_file,
                ]
            )

        gate_proc = _run_subprocess(gate_cmd)
        if gate_proc.returncode == 0:
            verdict = "PASS"
        else:
            verdict = "FAIL"
            real_gate_detail = (gate_proc.stderr or gate_proc.stdout or f"exit:{gate_proc.returncode}").strip()
            real_error_hash = hashlib.sha256(
                real_gate_detail.encode("utf-8", errors="replace")
            ).hexdigest()

        real_export_globs = (
            list(args.export_globs)
            if args.export_globs
            else list(stream.get("contract_exports") or [])
        )
    else:
        if not args.verdict:
            raise DriverError(
                "--verdict is required when not running in real execution mode (--worktree / --exec)",
                code=2,
            )
        verdict = args.verdict

    def _sim_append(
        sim: dict[str, Any],
        batch: list[dict[str, Any]],
        tx: str,
        st: str,
        project: str | None,
        consumed: list[str],
        produced: list[str],
        meta: dict[str, Any],
    ) -> None:
        spec = {
            "tx": tx,
            "stream": st,
            "project": project,
            "consumed": consumed,
            "produced": produced,
            "meta": meta,
        }
        tmp_event = {
            "seq": int(sim["seq"]) + 1,
            "ts": v4_ledger._utc_now_iso(),
            "tx": tx,
            "stream": st,
            "project": project,
            "consumed": consumed,
            "produced": produced,
            "meta": meta,
            "prev_hash": sim["last_hash"],
        }
        tmp_event["hash"] = v4_ledger._compute_event_hash(tmp_event)
        v4_ledger._apply_event_to_marking(sim, tmp_event)
        batch.append(spec)

    if verdict == "PASS":
        is_reverify = False
        if active_tok in tokens:
            source_tok = active_tok
        elif ready_tok in tokens:
            source_tok = ready_tok
            is_reverify = True
        else:
            raise DriverError(
                f"stream {sid!r} must be in P_active or P_ready_to_land to verify PASS",
                code=1,
            )

        old_export_digest = (smeta.get("digests") or {}).get("export")
        if args.digest and args.digest.strip():
            new_digest = args.digest.strip()
        elif real_mode and real_worktree and real_export_globs:
            new_digest = _compute_real_contract_digest(real_worktree, real_export_globs)
        else:
            new_digest = hashlib.sha256(f"{sid}:pass".encode("utf-8")).hexdigest()

        sim = copy.deepcopy(marking)
        batch: list[dict[str, Any]] = []

        _sim_append(
            sim,
            batch,
            tx="T_verify",
            st=sid,
            project=stream["project"],
            consumed=[source_tok],
            produced=[verifying_tok],
            meta={"verdict": "PASS"},
        )

        adj, _, _ = _dependency_maps(net)
        cur_tokens = sim.get("tokens") or []
        contract_tokens = [
            f"P_contract:{sid}->{consumer}"
            for consumer in adj.get(sid, [])
            if f"P_contract:{sid}->{consumer}" not in cur_tokens
        ]
        released_permits = [] if is_reverify else _stream_permit_tokens(stream, net["limits"])

        accept_meta: dict[str, Any] = {
            "verdict": "PASS",
            "pid": None,
            "error_hash": None,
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

        _sim_append(
            sim,
            batch,
            tx="T_accept",
            st=sid,
            project=stream["project"],
            consumed=[verifying_tok],
            produced=[ready_tok] + released_permits + contract_tokens,
            meta=accept_meta,
        )

        cutoff_results: list[dict[str, Any]] = []
        to_invalidate: deque[str] = deque()
        seen_invalidate: set[str] = set()

        for consumer in adj.get(sid, []):
            cur_toks = sim.get("tokens") or []
            c_state = _stream_state_token(cur_toks, consumer, inflight_states)
            if c_state is None:
                continue
            c_meta = (sim.get("streams") or {}).get(consumer, {})
            verified_digest = (c_meta.get("digests") or {}).get(f"upstream:{sid}") or old_export_digest
            if not verified_digest:
                continue
            res = v4_net.eval_early_cutoff(verified_digest, new_digest)
            if not res["invalidate"]:
                _sim_append(
                    sim,
                    batch,
                    tx="T_early_cutoff",
                    st=consumer,
                    project=net["streams"][consumer]["project"],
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
            cur_toks = sim.get("tokens") or []
            t_state = _stream_state_token(cur_toks, target, inflight_states)
            if t_state is None:
                continue
            t_meta = (sim.get("streams") or {}).get(target, {})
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
            _sim_append(
                sim,
                batch,
                tx="T_invalidate",
                st=target,
                project=net["streams"][target]["project"],
                consumed=[t_state] + out_contracts,
                produced=[f"P_pending:{target}"] + held_reclaimable,
                meta={"verdict": None, "pid": None},
            )
            cutoff_results.append(
                {"stream": target, "transition": "T_invalidate", "invalidate": True}
            )
            for nxt in adj.get(target, []):
                if nxt not in seen_invalidate:
                    seen_invalidate.add(nxt)
                    to_invalidate.append(nxt)

        emitted = ledger.append_batch(batch)
        accept_evt = emitted[1]

        resp: dict[str, Any] = {
            "ok": True,
            "stream": sid,
            "verdict": "PASS",
            "transition": "T_accept",
            "state": ready_tok,
            "digest": new_digest,
            "cutoff": cutoff_results,
            "event": accept_evt,
        }
        if real_mode and real_head_sha:
            resp["ref"] = real_head_sha
        return 0, resp

    # verdict == "FAIL"
    if active_tok not in tokens:
        raise DriverError(f"stream {sid!r} must be in P_active to verify FAIL", code=1)

    attempt = int(smeta.get("attempt") or 0) + 1
    error_hash = args.error_hash or real_error_hash
    if error_hash is not None:
        prev_hash = smeta.get("error_hash")
        prev_repeat = int(smeta.get("repeat_count") or 0)
        repeat_count = prev_repeat + 1 if prev_hash == error_hash else 1
    else:
        repeat_count = 0

    limits = net.get("limits") or {}
    attempt_limit = int(limits.get("attempt_limit", 0))
    stagnation_limit = int(limits.get("stagnation_limit", 0))

    sim = copy.deepcopy(marking)
    batch = []
    _sim_append(
        sim,
        batch,
        tx="T_verify",
        st=sid,
        project=stream["project"],
        consumed=[active_tok],
        produced=[verifying_tok],
        meta={"verdict": "FAIL"},
    )

    can_recover = (attempt_limit == 0 or attempt < attempt_limit) and (
        stagnation_limit == 0 or repeat_count < stagnation_limit
    )

    fail_meta: dict[str, Any] = {
        "attempt": attempt,
        "repeat_count": repeat_count,
        "error_hash": error_hash,
        "verdict": "FAIL",
        "pid": None,
    }
    if real_mode and real_head_sha:
        fail_meta["ref"] = real_head_sha
    if real_mode and real_worktree:
        fail_meta["worktree_path"] = real_worktree

    if can_recover:
        _sim_append(
            sim,
            batch,
            tx="T_recover",
            st=sid,
            project=stream["project"],
            consumed=[verifying_tok],
            produced=[f"P_recovering:{sid}"],
            meta=dict(fail_meta),
        )
        emitted = ledger.append_batch(batch)
        fail_resp: dict[str, Any] = {
            "ok": True,
            "stream": sid,
            "verdict": "FAIL",
            "transition": "T_recover",
            "state": f"P_recovering:{sid}",
            "attempt": attempt,
            "repeat_count": repeat_count,
            "halted": False,
            "event": emitted[-1],
        }
        if real_mode and real_head_sha:
            fail_resp["ref"] = real_head_sha
        if real_gate_detail:
            fail_resp["gate_detail"] = real_gate_detail
        return 0, fail_resp

    # Halt: release all held locks and permits
    cur_meta = (sim.get("streams") or {}).get(sid, {})
    held_all = sorted(cur_meta.get("held_tokens") or [])
    _sim_append(
        sim,
        batch,
        tx="T_halt",
        st=sid,
        project=stream["project"],
        consumed=[verifying_tok],
        produced=[f"P_failed:{sid}"] + held_all,
        meta=dict(fail_meta),
    )
    emitted = ledger.append_batch(batch)
    halt_resp: dict[str, Any] = {
        "ok": True,
        "stream": sid,
        "verdict": "FAIL",
        "transition": "T_halt",
        "state": f"P_failed:{sid}",
        "attempt": attempt,
        "repeat_count": repeat_count,
        "halted": True,
        "released": held_all,
        "event": emitted[-1],
    }
    if real_mode and real_head_sha:
        halt_resp["ref"] = real_head_sha
    if real_gate_detail:
        halt_resp["gate_detail"] = real_gate_detail
    return 0, halt_resp


def _cmd_recover(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    stream = _require_stream(net, args.stream)
    sid = stream["id"]

    ledger = v4_ledger.NetLedger(state_dir)
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    recovering_tok = f"P_recovering:{sid}"
    if recovering_tok not in tokens:
        raise DriverError(f"stream {sid!r} is not in P_recovering", code=1)

    smeta = (marking.get("streams") or {}).get(sid, {})
    held_counts = Counter(smeta.get("held_tokens") or [])
    required_counts = Counter(_stream_lock_tokens(stream) + _stream_permit_tokens(stream, net["limits"]))
    missing_counts = required_counts - held_counts
    to_reacquire: list[str] = []
    for tok in sorted(missing_counts):
        to_reacquire.extend([tok] * missing_counts[tok])

    evt = ledger.append(
        tx="T_retry",
        stream=sid,
        project=stream["project"],
        consumed=[recovering_tok] + to_reacquire,
        produced=[f"P_active:{sid}"],
        meta={"pid": args.pid},
    )
    return 0, {
        "ok": True,
        "stream": sid,
        "transition": "T_retry",
        "state": f"P_active:{sid}",
        "pid": args.pid,
        "reacquired": to_reacquire,
        "event": evt,
    }


def _cmd_preflight_all(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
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
        for sid in order:
            smeta = streams_meta.get(sid) or {}
            repo_root = smeta.get("repo_root")
            ref_sha = smeta.get("ref")
            if not (repo_root and ref_sha):
                continue
            if not os.path.isdir(repo_root):
                conflicts.append({"stream": sid, "reason": "missing_repo_root", "repo_root": repo_root})
                continue

            # 1. Target repo is clean
            status_proc = _run_git(repo_root, "status", "--porcelain", check=False)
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
            tip_proc = _run_git(
                repo_root, "show-ref", "--verify", "--hash", f"refs/heads/{target_branch}", check=False
            )
            if tip_proc.returncode != 0 or not tip_proc.stdout.strip():
                conflicts.append(
                    {"stream": sid, "reason": "missing_target_branch", "target_branch": target_branch}
                )
            else:
                target_tip = tip_proc.stdout.strip()
                is_anc = (
                    _run_git(
                        repo_root, "merge-base", "--is-ancestor", target_tip, ref_sha, check=False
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
                primary_on_target, other_wt = _worktree_checked_out_branch(repo_root, target_branch)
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

    if conflicts:
        return 1, {
            "ok": False,
            "phase": "prepare_aborted",
            "conflicts": conflicts,
            "order": order,
        }

    anchor = order[0]
    anchor_proj = net["streams"][anchor]["project"]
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
                "meta": {},
            },
        ]
    )
    return 0, {
        "ok": True,
        "phase": "commit",
        "order": order,
    }


def _execute_compensation(
    net: dict[str, Any],
    ledger: Any,
    order: list[str],
    failed_stream: str | None = None,
) -> tuple[list[str], list[str]]:
    compensated: list[str] = []
    released_locks: list[str] = []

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
            rollback_meta: dict[str, Any] = {"landed_sha": None}
            if repo_root and base_sha and target_branch and os.path.isdir(repo_root):
                primary_on_target, other_wt = _worktree_checked_out_branch(repo_root, target_branch)
                if primary_on_target:
                    _run_git(repo_root, "reset", "--hard", base_sha)
                elif other_wt is None:
                    _run_git(repo_root, "update-ref", f"refs/heads/{target_branch}", base_sha)
                else:
                    raise DriverError(
                        f"cannot rollback {target_branch!r} in {repo_root}: checked out in {other_wt}",
                        code=1,
                    )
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

    # 2. Release all remaining locks and permits on unlanded streams
    unlanded_states = ("P_ready_to_land", "P_active", "P_verifying", "P_recovering")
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
        state_tok = _stream_state_token(cur_toks, sid, unlanded_states)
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
                meta={"landed_sha": None, "pid": None},
            )
            released_locks.extend(held_locks)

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
    marking = _require_initialized_marking(ledger)
    tokens = marking.get("tokens") or []

    if "P_saga_commit" not in tokens:
        raise DriverError("cannot land without P_saga_commit; run preflight-all first", code=1)

    _, _, order = _dependency_maps(net)
    streams_meta_init = marking.get("streams") or {}
    has_real_bindings = any(
        bool(
            (streams_meta_init.get(sid) or {}).get("repo_root")
            and (streams_meta_init.get(sid) or {}).get("ref")
        )
        for sid in order
    )
    run_real = bool(args.exec or has_real_bindings)
    workspaces = net.get("workspaces") or {}
    landed: list[dict[str, Any]] = []

    def _fail_and_compensate(failed_sid: str, detail: str | None = None) -> tuple[int, dict[str, Any]]:
        ledger.append(
            tx="T_saga_compensate",
            stream=failed_sid,
            project=net["streams"][failed_sid]["project"],
            consumed=["P_saga_commit"],
            produced=["P_saga_compensate"],
            meta={"error": detail} if detail else {},
        )
        compensated, released_locks = _execute_compensation(
            net, ledger, order, failed_stream=failed_sid
        )
        payload: dict[str, Any] = {
            "ok": False,
            "phase": "compensated",
            "failed_stream": failed_sid,
            "compensated": compensated,
            "released_locks": released_locks,
        }
        if detail:
            payload["error"] = detail
        return 1, payload

    for idx, sid in enumerate(order):
        if args.fail_stream and sid == args.fail_stream:
            return _fail_and_compensate(sid)

        cur_marking = ledger.status()
        cur_toks = cur_marking.get("tokens") or []
        ready_tok = f"P_ready_to_land:{sid}"
        if ready_tok not in cur_toks:
            raise DriverError(f"stream {sid!r} is not in P_ready_to_land during landing", code=1)

        smeta = (cur_marking.get("streams") or {}).get(sid, {})
        held_locks = [
            tok for tok in (smeta.get("held_tokens") or []) if tok.startswith("P_lock:")
        ]

        repo_root = smeta.get("repo_root")
        ref_sha = smeta.get("ref")
        if run_real and repo_root and ref_sha:
            proj = net["streams"][sid]["project"]
            target_branch = (
                smeta.get("target_branch")
                or smeta.get("base_branch")
                or (workspaces.get(proj) or {}).get("default_branch")
                or "main"
            )
            try:
                pre_land_base_sha = _run_git(
                    repo_root, "rev-parse", "--verify", f"refs/heads/{target_branch}"
                ).stdout.strip()
                primary_on_target, other_wt = _worktree_checked_out_branch(repo_root, target_branch)
                if primary_on_target:
                    _run_git(repo_root, "merge", "--ff-only", ref_sha)
                else:
                    if other_wt is not None:
                        raise DriverError(
                            f"target branch {target_branch!r} is checked out in worktree {other_wt}",
                            code=1,
                        )
                    _run_git(
                        repo_root,
                        "update-ref",
                        f"refs/heads/{target_branch}",
                        ref_sha,
                        pre_land_base_sha,
                    )
                landed_sha = _run_git(
                    repo_root, "rev-parse", "--verify", f"refs/heads/{target_branch}"
                ).stdout.strip()
            except DriverError as exc:
                return _fail_and_compensate(sid, detail=str(exc))

            land_meta: dict[str, Any] = {
                "landed_sha": landed_sha,
                "base_sha": pre_land_base_sha,
                "repo_root": repo_root,
                "target_branch": target_branch,
            }
        else:
            landed_sha = hashlib.sha256(f"land:{sid}:{cur_marking['seq']}".encode("utf-8")).hexdigest()[:40]
            land_meta = {"landed_sha": landed_sha}

        consumed = [ready_tok]
        if idx == len(order) - 1:
            consumed.append("P_saga_commit")
        ledger.append(
            tx="T_land",
            stream=sid,
            project=net["streams"][sid]["project"],
            consumed=consumed,
            produced=[f"P_landed:{sid}"] + held_locks,
            meta=land_meta,
        )
        land_entry: dict[str, Any] = {"stream": sid, "landed_sha": landed_sha}
        if "base_sha" in land_meta:
            land_entry["base_sha"] = land_meta["base_sha"]
            land_entry["repo_root"] = land_meta["repo_root"]
            land_entry["target_branch"] = land_meta["target_branch"]
        landed.append(land_entry)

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

    compensated, released_locks = _execute_compensation(net, ledger, order, failed_stream=None)
    return 0, {
        "ok": True,
        "phase": "compensated",
        "compensated": compensated,
        "released_locks": released_locks,
    }


def _cmd_extend(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    state_dir = Path(args.state_dir)
    net = _load_net(state_dir)
    ledger = v4_ledger.NetLedger(state_dir)
    _require_initialized_marking(ledger)

    add_streams: list[dict[str, Any]] = []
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
        try:
            plan_data = v4_net.parse_plan(args.add_plan)
        except v4_net.V4NetError as exc:
            raise DriverError(str(exc), code=2, payload={"ok": False, "error": str(exc)}) from exc
        add_streams.extend(plan_data["streams"])

    try:
        updated, report = v4_net.extend_net(
            net,
            add_edges=args.add_edge or [],
            add_locks=args.add_lock or [],
            add_streams=add_streams,
        )
    except v4_net.V4NetError as exc:
        payload = exc.details.get("report") if isinstance(getattr(exc, "details", None), dict) else None
        raise DriverError(str(exc), code=2, payload=payload or {"ok": False, "error": str(exc)}) from exc

    old_spec = _build_ledger_net_spec(net)
    new_spec = _build_ledger_net_spec(updated)

    old_tokens = Counter(old_spec["tokens"])
    new_tokens = Counter(new_spec["tokens"])
    delta = new_tokens - old_tokens
    minted: list[str] = []
    for tok in sorted(delta):
        minted.extend([tok] * delta[tok])

    _atomic_write_json_0600(state_dir / NET_FILENAME, updated)
    _atomic_write_json_0600(state_dir / LEDGER_NET_FILENAME, new_spec)

    cur_marking = _require_initialized_marking(ledger)
    cur_tokens = cur_marking.get("tokens") or []
    new_stream_ids = [sid for sid in updated["streams"] if sid not in net["streams"]]
    _, new_parents, _ = _dependency_maps(updated)
    for sid in new_stream_ids:
        for up in new_parents.get(sid, []):
            up_ready = f"P_ready_to_land:{up}" in cur_tokens or f"P_landed:{up}" in cur_tokens
            ctok = f"P_contract:{up}->{sid}"
            if up_ready and ctok not in cur_tokens and ctok not in minted:
                minted.append(ctok)
    minted.sort()

    anchor = new_stream_ids[0] if new_stream_ids else next(iter(updated["streams"]))
    evt = ledger.append(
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
    return 0, {
        "ok": True,
        "transition": "T_extend",
        "added_streams": new_stream_ids,
        "minted": minted,
        "report": report,
        "event": evt,
    }


def _cmd_replay(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.replay(reclaim_dead_pids=args.reclaim_dead_pids)
    return 0, marking


def _cmd_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ledger = v4_ledger.NetLedger(args.state_dir)
    marking = ledger.status()
    return 0, marking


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
    p_verify.add_argument("--verdict", default=None, choices=["PASS", "FAIL"], help="Synthetic verdict.")
    p_verify.add_argument("--digest", default=None, help="Contract export SHA-256 digest.")
    p_verify.add_argument("--error-hash", default=None, help="Failure error hash for stagnation tracking.")
    p_verify.add_argument("--worktree", default=None, help="Real Git worktree path for v2-gate.py verification.")
    p_verify.add_argument("--base", default=None, help="Base branch@sha for v2-gate.py verification.")
    p_verify.add_argument("--write", action="append", default=[], help="Write ownership glob (repeatable).")
    p_verify.add_argument("--verdict-file", default=None, help="Optional Vera verdict file for v2-gate.py.")
    p_verify.add_argument("--export-globs", action="append", default=[], help="Exported contract glob (repeatable).")
    p_verify.add_argument("--exec", action="store_true", help="Execute real v2-gate.py and v2-contract.py checks.")

    p_recover = sub.add_parser("recover", help="Retry a recovering stream (T_retry).")
    p_recover.add_argument("--state-dir", required=True, help="State directory.")
    p_recover.add_argument("--stream", required=True, help="Stream identifier.")
    p_recover.add_argument("--pid", type=int, default=None, help="Optional new worker PID.")

    p_pre = sub.add_parser("preflight-all", help="Phase 1 Saga AND-join preflight.")
    p_pre.add_argument("--state-dir", required=True, help="State directory.")
    p_pre.add_argument("--conflict-stream", default=None, help="Inject preflight conflict on stream.")
    p_pre.add_argument("--exec", action="store_true", help="Run real Git/contract preflight checks.")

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

    p_status = sub.add_parser("status", help="Print current marking snapshot.")
    p_status.add_argument("--state-dir", required=True, help="State directory.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    dispatch = {
        "init": _cmd_init,
        "spawn": _cmd_spawn,
        "verify": _cmd_verify,
        "recover": _cmd_recover,
        "preflight-all": _cmd_preflight_all,
        "land": _cmd_land,
        "compensate": _cmd_compensate,
        "extend": _cmd_extend,
        "replay": _cmd_replay,
        "status": _cmd_status,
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

    print(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
