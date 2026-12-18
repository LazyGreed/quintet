#!/usr/bin/env python3
"""V2 cross-repo contract digest and manifest gate (Python >= 3.8 stdlib).

Subcommands:
  digest           Compute deterministic sha256 digest over exported globs in a git worktree.
  emit-manifest    Atomically write a JSON contract manifest for an upstream stream.
  verify-manifest  Recompute digest for a manifest's exports and detect drift.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tokenize
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import (  # noqa: E402
    atomic_write_text as _atomic_write,
    clean_git_env as _clean_git_env,
    has_control_chars as _has_control_chars,
    match_glob,
    split_glob_components,
)

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CHUNK_SIZE = 65536
HASH_MODES = ("semantic", "raw")


class ContractError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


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
    comps = split_glob_components(pattern)
    if not comps:
        raise ContractError(f"export glob resolves to empty path: {pattern!r}", code=2)
    return comps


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


_TYPE_COMMENT_RE = re.compile(r"^#\s*type\s*:")
_TRIPLE_SLASH_DIRECTIVE_RE = re.compile(
    r"^///\s*<(?:reference|amd-[a-z0-9-]+)\b[^>]*/>\s*$",
    re.IGNORECASE,
)
_MERGEABLE_PUNCT_PAIRS = frozenset({
    "--", "++", "==", "!=", "<=", ">=", "<<", ">>",
    "&&", "||", "=>", "??", "?.", "..", "**",
    "//", "/*", "*/",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "::",
})


def _normalize_python(raw: bytes) -> bytes:
    """Normalize Python source via AST dump plus # type: comments; fall back to raw bytes on error."""
    try:
        src = raw.decode("utf-8")
        tree = ast.parse(src)
        type_comments: List[str] = []
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                stripped = tok.string.strip()
                if _TYPE_COMMENT_RE.match(stripped):
                    type_comments.append(" ".join(stripped.split()))
        dumped = ast.dump(tree, include_attributes=False)
        if type_comments:
            dumped = dumped + "\n" + "\n".join(type_comments)
        return dumped.encode("utf-8")
    except (UnicodeDecodeError, SyntaxError, ValueError, TypeError, tokenize.TokenError):
        return raw


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "$")


def _tokenize_c_like(
    src: str,
    *,
    preserve_triple_slash: bool = False,
) -> Optional[List[Tuple[str, str, bool]]]:
    """Tokenize .proto / .d.ts source, stripping comments and outside-string whitespace.

    Preserves single-quoted, double-quoted, and backtick string literals verbatim
    (with backslash escapes) so comment markers inside strings are never stripped.
    When ``preserve_triple_slash`` is True (.d.ts), preserves TypeScript triple-slash
    directives (``/// <reference .../>`` and ``/// <amd-.../>``).
    Returns None on unterminated string literals or unterminated block comments.
    """
    tokens: List[Tuple[str, str, bool]] = []
    i = 0
    n = len(src)
    had_sep = False

    while i < n:
        ch = src[i]

        # Skip outside-string whitespace.
        if ch.isspace():
            had_sep = True
            i += 1
            continue

        # Line comment: //...
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            start = i
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            comment_text = src[start:i].rstrip("\r").strip()
            if preserve_triple_slash and _TRIPLE_SLASH_DIRECTIVE_RE.match(comment_text):
                tokens.append(("DIRECTIVE", comment_text, had_sep))
                had_sep = True
            else:
                had_sep = True
            continue

        # Block comment: /*...*/
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            closed = False
            while i + 1 < n:
                if src[i] == "*" and src[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                i += 1
            if not closed:
                return None
            had_sep = True
            continue

        # String literal: '...', "...", or `...`
        if ch in ("'", '"', "`"):
            quote = ch
            start = i
            i += 1
            closed = False
            while i < n:
                cur = src[i]
                if cur == "\\":
                    if i + 1 >= n:
                        return None
                    i += 2
                    continue
                if cur == quote:
                    i += 1
                    closed = True
                    break
                if quote in ("'", '"') and cur in ("\n", "\r"):
                    return None
                i += 1
            if not closed:
                return None
            tokens.append(("STR", src[start:i], had_sep))
            had_sep = False
            continue

        # Word token (identifier, keyword, or number).
        if _is_word_char(ch):
            start = i
            i += 1
            while i < n and _is_word_char(src[i]):
                i += 1
            tokens.append(("WORD", src[start:i], had_sep))
            had_sep = False
            continue

        # Single punctuation / operator character.
        tokens.append(("PUNCT", ch, had_sep))
        had_sep = False
        i += 1

    return tokens


def _normalize_c_like(raw: bytes, *, preserve_triple_slash: bool = False) -> bytes:
    """Normalize .proto / .d.ts source; fall back to raw bytes on decode/lexer error."""
    try:
        src = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    tokens = _tokenize_c_like(src, preserve_triple_slash=preserve_triple_slash)
    if tokens is None:
        return raw
    parts: List[str] = []
    prev_kind = ""
    prev_text = ""
    for kind, text, had_sep in tokens:
        if prev_kind == "WORD" and kind == "WORD":
            parts.append(" ")
        elif parts and (prev_kind == "DIRECTIVE" or kind == "DIRECTIVE"):
            parts.append("\n")
        elif (
            prev_kind == "PUNCT"
            and kind == "PUNCT"
            and had_sep
            and (prev_text + text) in _MERGEABLE_PUNCT_PAIRS
        ):
            parts.append(" ")
        parts.append(text)
        prev_kind = kind
        prev_text = text
    return "".join(parts).encode("utf-8")


def _uses_semantic_normalization(relpath: str, hash_mode: str) -> bool:
    if hash_mode != "semantic":
        return False
    lower = relpath.lower()
    return lower.endswith(".py") or lower.endswith(".proto") or lower.endswith(".d.ts")


def normalize_contract_bytes(relpath: str, raw: bytes, hash_mode: str = "semantic") -> bytes:
    """Return normalized bytes for semantic-aware contract files, or raw bytes."""
    if hash_mode != "semantic":
        return raw
    lower = relpath.lower()
    if lower.endswith(".py"):
        return _normalize_python(raw)
    if lower.endswith(".proto"):
        return _normalize_c_like(raw, preserve_triple_slash=False)
    if lower.endswith(".d.ts"):
        return _normalize_c_like(raw, preserve_triple_slash=True)
    return raw


def compute_contract_digest(
    worktree: str | Path,
    exports: Sequence[str],
    *,
    allow_empty: bool = False,
    hash_mode: str = "semantic",
) -> Dict[str, Any]:
    """Compute deterministic sha256 contract digest for matching files in a git worktree."""
    if hash_mode not in HASH_MODES:
        raise ContractError(f"unsupported hash_mode: {hash_mode!r}", code=2)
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
                if _uses_semantic_normalization(relpath, hash_mode):
                    with open(full_path, "rb") as fh:
                        raw_bytes = fh.read()
                    hasher.update(normalize_contract_bytes(relpath, raw_bytes, hash_mode=hash_mode))
                else:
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


def emit_manifest(
    *,
    worktree: str | Path,
    stream: str,
    project: str,
    ref: str,
    exports: Sequence[str],
    out_path: str | Path,
    allow_empty: bool = False,
    hash_mode: str = "semantic",
) -> Dict[str, Any]:
    """Compute contract digest and atomically emit a JSON manifest."""
    stream_id = _validate_field("stream", stream)
    project_id = _validate_field("project", project)
    bound_ref = _validate_ref(ref)
    result = compute_contract_digest(worktree, exports, allow_empty=allow_empty, hash_mode=hash_mode)
    manifest: Dict[str, Any] = {
        "project": project_id,
        "stream": stream_id,
        "ref": bound_ref,
        "worktree": result["worktree"],
        "exports": result["exports"],
        "exported_files": result["exported_files"],
        "contract_digest": result["contract_digest"],
    }
    if hash_mode != "semantic":
        manifest["hash_mode"] = hash_mode
    _atomic_write(out_path, json.dumps(manifest, indent=2) + "\n")
    return manifest


def verify_manifest(
    manifest_path: str | Path,
    worktree: str | Path,
    *,
    hash_mode: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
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

    effective_mode = hash_mode if hash_mode is not None else data.get("hash_mode", "semantic")
    if not isinstance(effective_mode, str) or effective_mode not in HASH_MODES:
        raise ContractError(f"manifest has invalid 'hash_mode': {effective_mode!r}", code=2)

    computed = compute_contract_digest(worktree, exports, allow_empty=True, hash_mode=effective_mode)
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
    hash_mode = "raw" if args.raw_bytes else "semantic"
    res = compute_contract_digest(
        args.worktree,
        args.export,
        allow_empty=args.allow_empty,
        hash_mode=hash_mode,
    )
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
    hash_mode = "raw" if args.raw_bytes else "semantic"
    manifest = emit_manifest(
        worktree=args.worktree,
        stream=args.stream,
        project=args.project,
        ref=args.ref,
        exports=args.export,
        out_path=args.out,
        allow_empty=args.allow_empty,
        hash_mode=hash_mode,
    )
    print(json.dumps(manifest, indent=2))
    return 0


def cmd_verify_manifest(args: argparse.Namespace) -> int:
    hash_mode = "raw" if args.raw_bytes else None
    rc, payload = verify_manifest(args.manifest, args.worktree, hash_mode=hash_mode)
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
    p_dig.add_argument(
        "--raw-bytes",
        action="store_true",
        help="hash raw file bytes instead of semantic normalization for .py/.proto/.d.ts",
    )
    p_dig.add_argument("--json", action="store_true", help="emit JSON output")

    p_emit = sub.add_parser("emit-manifest", help="atomically emit a JSON contract manifest")
    p_emit.add_argument("--worktree", required=True, help="git worktree root directory")
    p_emit.add_argument("--stream", required=True, help="stream identifier")
    p_emit.add_argument("--project", required=True, help="project identifier")
    p_emit.add_argument("--ref", required=True, help="bound branch@SHA ref")
    p_emit.add_argument("--export", action="append", required=True, help="export glob pattern (repeatable)")
    p_emit.add_argument("--out", required=True, type=Path, help="output manifest JSON path")
    p_emit.add_argument("--allow-empty", action="store_true", help="allow zero matching files")
    p_emit.add_argument(
        "--raw-bytes",
        action="store_true",
        help="hash raw file bytes instead of semantic normalization for .py/.proto/.d.ts",
    )

    p_ver = sub.add_parser("verify-manifest", help="verify a worktree against a contract manifest")
    p_ver.add_argument("--manifest", required=True, type=Path, help="manifest JSON path")
    p_ver.add_argument("--worktree", required=True, help="git worktree root directory")
    p_ver.add_argument(
        "--raw-bytes",
        action="store_true",
        help="hash raw file bytes instead of semantic normalization for .py/.proto/.d.ts",
    )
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
