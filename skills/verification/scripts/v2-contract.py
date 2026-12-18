#!/usr/bin/env python3
"""V2 cross-repo contract digest and manifest gate (Python >= 3.8 stdlib).

Subcommands:
  digest           Compute deterministic sha256 digest over exported globs in a git worktree.
  emit-manifest    Atomically write a JSON contract manifest for an upstream stream.
  verify-manifest  Recompute digest for a manifest's exports and detect drift.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Sequence, Tuple

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CHUNK_SIZE = 65536


class ContractError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def _clean_git_env() -> Dict[str, str]:
    drop = {
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
        "GIT_REPLACE_REF_BASE", "GIT_CONFIG", "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
        "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_EXTERNAL_DIFF",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_ADVICE="0")
    return env


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def validate_export_glob(pattern: str) -> Tuple[str, ...]:
    """Validate and split an export glob matching v2-gate.py segment semantics."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ContractError(f"export glob must be non-empty: {pattern!r}", code=2)
    if _has_control_chars(pattern):
        raise ContractError(f"export glob contains control characters: {pattern!r}", code=2)
    norm = pattern.replace("\\", "/").strip()
    if norm.startswith("/"):
        raise ContractError(f"export glob must be relative (leading '/'): {pattern!r}", code=2)
    raw_parts = norm.split("/")
    if any(part == ".." for part in raw_parts):
        raise ContractError(f"export glob must not contain '..': {pattern!r}", code=2)
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.endswith("/"):
        norm += "**"
    comps = tuple(c for c in norm.split("/") if c not in ("", "."))
    if not comps:
        raise ContractError(f"export glob resolves to empty path: {pattern!r}", code=2)
    return comps


def match_glob(relpath: str, pat_comps: Tuple[str, ...]) -> bool:
    """Match a relative file path against validated glob components."""
    path_comps = [c for c in relpath.replace("\\", "/").split("/") if c not in ("", ".")]
    memo: Dict[Tuple[int, int], bool] = {}

    def _match(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(pat_comps) and j == len(path_comps):
            ans = True
        elif i < len(pat_comps) and pat_comps[i] == "**":
            ans = _match(i + 1, j) or (j < len(path_comps) and _match(i, j + 1))
        elif i < len(pat_comps) and j < len(path_comps) and fnmatch.fnmatchcase(path_comps[j], pat_comps[i]):
            ans = _match(i + 1, j + 1)
        else:
            ans = False
        memo[key] = ans
        return ans

    return _match(0, 0)


def _validate_field(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be non-empty", code=2)
    if _has_control_chars(value):
        raise ContractError(f"{name} contains control characters: {value!r}", code=2)
    return value.strip()


def _validate_ref(ref: str) -> str:
    ref = _validate_field("ref", ref)
    branch, sep, sha = ref.rpartition("@")
    if not sep or not branch or not SHA_RE.fullmatch(sha):
        raise ContractError(f"invalid branch@SHA ref: {ref!r}", code=2)
    return ref


def _run_git_bytes(repo: str, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        env=_clean_git_env(),
        capture_output=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or proc.stdout.decode("utf-8", errors="replace").strip()
        raise ContractError(f"git {' '.join(args)} in {repo} failed: {err}", code=2)
    return proc.stdout


def resolve_worktree(worktree: str | Path) -> str:
    """Resolve worktree path and verify it is a git worktree root."""
    wt_str = str(worktree)
    if not wt_str or _has_control_chars(wt_str):
        raise ContractError(f"invalid worktree path: {worktree!r}", code=2)
    wt = Path(wt_str)
    if not wt.is_dir():
        raise ContractError(f"worktree does not exist: {worktree}", code=2)
    real = os.path.realpath(wt)
    top_raw = _run_git_bytes(real, "rev-parse", "--show-toplevel").decode("utf-8", errors="surrogateescape").strip()
    top = os.path.realpath(top_raw)
    if top != real:
        raise ContractError(f"worktree {worktree} is not a git worktree root (toplevel is {top})", code=2)
    return real


def enumerate_worktree_files(wt_real: str) -> List[str]:
    """Enumerate tracked and non-ignored untracked paths in a git worktree."""
    raw = _run_git_bytes(wt_real, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    seen = set()
    paths: List[str] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        rel = entry.decode("utf-8", errors="surrogateescape")
        if rel in seen:
            continue
        seen.add(rel)
        paths.append(rel)
    return paths


def _check_within_worktree(wt_real: str, full_path: str, relpath: str) -> None:
    resolved = os.path.realpath(full_path)
    try:
        common = os.path.commonpath([wt_real, resolved])
    except ValueError as exc:
        raise ContractError(f"symlink escapes worktree root: {relpath}", code=2) from exc
    if common != wt_real:
        raise ContractError(f"symlink escapes worktree root: {relpath} -> {resolved}", code=2)


def compute_contract_digest(
    worktree: str | Path,
    exports: Sequence[str],
    *,
    allow_empty: bool = False,
) -> Dict[str, Any]:
    """Compute deterministic sha256 contract digest for matching files in a git worktree."""
    if not exports:
        raise ContractError("at least one --export glob is required", code=2)
    export_list = list(exports)
    compiled = [validate_export_glob(g) for g in export_list]
    wt_real = resolve_worktree(worktree)

    matched: List[str] = []
    for relpath in enumerate_worktree_files(wt_real):
        if any(match_glob(relpath, comps) for comps in compiled):
            full_path = os.path.join(wt_real, relpath)
            if not os.path.lexists(full_path):
                # Tracked file deleted from working tree (unstaged removal).
                continue
            matched.append(relpath)

    matched.sort()
    if not matched and not allow_empty:
        raise ContractError(f"no files matched export globs: {export_list!r}", code=2)

    hasher = hashlib.sha256()
    for relpath in matched:
        if _has_control_chars(relpath) or relpath.startswith("/") or ".." in relpath.split("/"):
            raise ContractError(f"unsafe relative path in worktree: {relpath!r}", code=2)
        full_path = os.path.join(wt_real, relpath)
        _check_within_worktree(wt_real, full_path, relpath)
        try:
            st = os.lstat(full_path)
        except OSError as exc:
            raise ContractError(f"cannot stat exported path {relpath}: {exc}", code=2) from exc

        if stat.S_ISLNK(st.st_mode):
            mode = "120000"
            try:
                content = os.readlink(full_path).encode("utf-8", errors="surrogateescape")
            except OSError as exc:
                raise ContractError(f"cannot read symlink {relpath}: {exc}", code=2) from exc
            hasher.update(relpath.encode("utf-8", errors="surrogateescape"))
            hasher.update(b"\0")
            hasher.update(mode.encode("ascii"))
            hasher.update(b"\0")
            hasher.update(content)
            hasher.update(b"\0")
        elif stat.S_ISREG(st.st_mode):
            mode = "100755" if (st.st_mode & 0o111) else "100644"
            hasher.update(relpath.encode("utf-8", errors="surrogateescape"))
            hasher.update(b"\0")
            hasher.update(mode.encode("ascii"))
            hasher.update(b"\0")
            try:
                with open(full_path, "rb") as fh:
                    while True:
                        chunk = fh.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
            except OSError as exc:
                raise ContractError(f"cannot read exported file {relpath}: {exc}", code=2) from exc
            hasher.update(b"\0")
        else:
            raise ContractError(f"unsupported non-file entry in exports: {relpath}", code=2)

    return {
        "worktree": wt_real,
        "exports": export_list,
        "exported_files": matched,
        "contract_digest": hasher.hexdigest(),
    }


def _atomic_write(path: str | Path, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def emit_manifest(
    *,
    worktree: str | Path,
    stream: str,
    project: str,
    ref: str,
    exports: Sequence[str],
    out_path: str | Path,
    allow_empty: bool = False,
) -> Dict[str, Any]:
    """Compute contract digest and atomically emit a JSON manifest."""
    stream_id = _validate_field("stream", stream)
    project_id = _validate_field("project", project)
    bound_ref = _validate_ref(ref)
    result = compute_contract_digest(worktree, exports, allow_empty=allow_empty)
    manifest = {
        "project": project_id,
        "stream": stream_id,
        "ref": bound_ref,
        "worktree": result["worktree"],
        "exports": result["exports"],
        "exported_files": result["exported_files"],
        "contract_digest": result["contract_digest"],
    }
    _atomic_write(out_path, json.dumps(manifest, indent=2) + "\n")
    return manifest


def verify_manifest(manifest_path: str | Path, worktree: str | Path) -> Tuple[int, Dict[str, Any]]:
    """Recompute digest over a manifest's exports and compare to recorded contract_digest."""
    p = Path(manifest_path)
    if not p.is_file():
        raise ContractError(f"manifest not found: {manifest_path}", code=2)
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(f"malformed manifest {manifest_path}: {exc}", code=2) from exc

    if not isinstance(data, dict):
        raise ContractError(f"manifest must be a JSON object: {manifest_path}", code=2)

    exports = data.get("exports")
    if not isinstance(exports, list) or not exports or not all(isinstance(g, str) for g in exports):
        raise ContractError(f"manifest missing valid non-empty 'exports' list: {manifest_path}", code=2)

    expected = data.get("contract_digest")
    if not isinstance(expected, str) or not SHA256_RE.fullmatch(expected):
        raise ContractError(f"manifest missing valid sha256 'contract_digest': {manifest_path}", code=2)

    computed = compute_contract_digest(worktree, exports, allow_empty=True)
    actual = computed["contract_digest"]
    matched = actual == expected
    payload = {
        "ok": matched,
        "status": "MATCH" if matched else "DRIFT",
        "expected_digest": expected,
        "actual_digest": actual,
        "exports": computed["exports"],
        "exported_files": computed["exported_files"],
    }
    return (0 if matched else 1), payload


def cmd_digest(args: argparse.Namespace) -> int:
    res = compute_contract_digest(args.worktree, args.export, allow_empty=args.allow_empty)
    if args.json:
        out = {
            "contract_digest": res["contract_digest"],
            "exported_files": res["exported_files"],
            "exports": res["exports"],
        }
        print(json.dumps(out, indent=2))
    else:
        print(f"CONTRACT_DIGEST {res['contract_digest']}")
    return 0


def cmd_emit_manifest(args: argparse.Namespace) -> int:
    manifest = emit_manifest(
        worktree=args.worktree,
        stream=args.stream,
        project=args.project,
        ref=args.ref,
        exports=args.export,
        out_path=args.out,
        allow_empty=args.allow_empty,
    )
    print(json.dumps(manifest, indent=2))
    return 0


def cmd_verify_manifest(args: argparse.Namespace) -> int:
    rc, payload = verify_manifest(args.manifest, args.worktree)
    if args.json:
        print(json.dumps(payload, indent=2))
    elif rc == 0:
        print(f"CONTRACT_VERIFY PASS {payload['actual_digest']}")
    else:
        print(
            f"CONTRACT_VERIFY DRIFT expected={payload['expected_digest']} actual={payload['actual_digest']}"
        )
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_dig = sub.add_parser("digest", help="compute sha256 contract digest over exported globs")
    p_dig.add_argument("--worktree", required=True, help="git worktree root directory")
    p_dig.add_argument("--export", action="append", required=True, help="export glob pattern (repeatable)")
    p_dig.add_argument("--allow-empty", action="store_true", help="allow zero matching files")
    p_dig.add_argument("--json", action="store_true", help="emit JSON output")

    p_emit = sub.add_parser("emit-manifest", help="atomically emit a JSON contract manifest")
    p_emit.add_argument("--worktree", required=True, help="git worktree root directory")
    p_emit.add_argument("--stream", required=True, help="stream identifier")
    p_emit.add_argument("--project", required=True, help="project identifier")
    p_emit.add_argument("--ref", required=True, help="bound branch@SHA ref")
    p_emit.add_argument("--export", action="append", required=True, help="export glob pattern (repeatable)")
    p_emit.add_argument("--out", required=True, type=Path, help="output manifest JSON path")
    p_emit.add_argument("--allow-empty", action="store_true", help="allow zero matching files")

    p_ver = sub.add_parser("verify-manifest", help="verify a worktree against a contract manifest")
    p_ver.add_argument("--manifest", required=True, type=Path, help="manifest JSON path")
    p_ver.add_argument("--worktree", required=True, help="git worktree root directory")
    p_ver.add_argument("--json", action="store_true", help="emit JSON output")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "digest": cmd_digest,
        "emit-manifest": cmd_emit_manifest,
        "verify-manifest": cmd_verify_manifest,
    }
    try:
        return handlers[args.command](args)
    except ContractError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        else:
            print(f"v2-contract: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
