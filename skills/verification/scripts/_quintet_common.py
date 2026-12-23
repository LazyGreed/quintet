"""Shared stdlib-only helpers for Quintet verification scripts (Python >= 3.8).

Centralizes low-level git environment sanitization, atomic file/JSON writes,
control-character validation, segment-level glob helpers, and strict UTC
ISO-8601 timestamp helpers so scripts do not drift out of sync.
"""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union
import unicodedata

_ISO8601_TS_RE = re.compile(
    r"\A(\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(Z|z|[+-](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?)?\Z",
    re.ASCII,
)

GIT_ENV_DROP = frozenset({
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


def clean_git_env(
    extra: Optional[Mapping[str, str]] = None,
    *,
    drop_all_git: bool = False,
) -> Dict[str, str]:
    """Return a sanitized environment for deterministic git subprocess calls.

    Strips repository-overriding git variables (or all ``GIT_*`` variables when
    ``drop_all_git=True``) and enforces ``LC_ALL="C"`` alongside non-interactive
    git flags.
    """
    if drop_all_git:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    else:
        env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ADVICE="0",
    )
    if extra:
        env.update(extra)
    return env


def has_control_chars(value: str) -> bool:
    """Return True if ``value`` contains ASCII or Unicode Cc control characters."""
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or unicodedata.category(ch) == "Cc":
            return True
    return False


def atomic_write_text(
    path: Union[str, os.PathLike],
    content: str,
    *,
    mode: Optional[int] = 0o600,
    encoding: str = "utf-8",
    resolve_path: bool = False,
) -> None:
    """Atomically write UTF-8 text to ``path`` via tempfile + fsync + os.replace."""
    target = Path(path).resolve() if resolve_path else Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.tmp-",
    )
    fd_owned = True
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fd_owned = False
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(
    path: Union[str, os.PathLike],
    payload: Any,
    *,
    indent: Optional[int] = 2,
    sort_keys: bool = False,
    trailing_newline: bool = True,
    mode: Optional[int] = 0o600,
    resolve_path: bool = False,
) -> None:
    """Atomically serialize ``payload`` as JSON and write it to ``path``."""
    serialized = json.dumps(payload, indent=indent, sort_keys=sort_keys)
    if trailing_newline:
        serialized += "\n"
    atomic_write_text(
        path,
        serialized,
        mode=mode,
        encoding="utf-8",
        resolve_path=resolve_path,
    )


def split_glob_components(pattern: str) -> Tuple[str, ...]:
    """Normalize a relative glob pattern into slash-separated path components."""
    norm = pattern.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.endswith("/") and norm != "/":
        norm += "**"
    return tuple(c for c in norm.split("/") if c not in ("", "."))


def match_glob(relpath: str, pat_comps: Sequence[str]) -> bool:
    """Match a relative file path against normalized glob components."""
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
        elif (
            i < len(pat_comps)
            and j < len(path_comps)
            and fnmatch.fnmatchcase(path_comps[j], pat_comps[i])
        ):
            ans = _match(i + 1, j + 1)
        else:
            ans = False
        memo[key] = ans
        return ans

    return _match(0, 0)


def parse_utc_iso8601(raw: str) -> datetime:
    """Parse a strict timezone-aware ISO-8601 timestamp into UTC.

    Accepts a string with a date and time component and an explicit timezone
    (trailing ``Z``/``z`` or ``±HH:MM``/``±HH:MM:SS``). Normalizes fractional
    seconds to 6 digits for Python 3.8-3.10 ``datetime.fromisoformat()``
    compatibility. Raises ``ValueError`` for non-strings, empty/malformed
    values, date-only strings, or naive timestamps.
    """
    if not isinstance(raw, str):
        raise ValueError(f"ISO-8601 timestamp must be a string, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise ValueError("ISO-8601 timestamp must not be empty")
    match = _ISO8601_TS_RE.match(text)
    if match is None:
        raise ValueError(f"Invalid ISO-8601 timestamp: {raw!r}")
    base, seconds, frac, tz = match.groups()
    if tz is None:
        raise ValueError(f"ISO-8601 timestamp must be timezone-aware: {raw!r}")
    if int(base[11:13]) >= 24:
        raise ValueError(f"Invalid ISO-8601 hour in timestamp: {raw!r}")
    normalized = base
    if seconds is not None:
        normalized += f":{seconds}"
        if frac is not None:
            normalized += "." + (frac + "000000")[:6]
    normalized += "+00:00" if tz in ("Z", "z") else tz
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"ISO-8601 timestamp must be timezone-aware: {raw!r}")
    return dt.astimezone(timezone.utc)


def format_utc_iso8601(dt: datetime) -> str:
    """Format a timezone-aware ``datetime`` as a UTC ISO-8601 ``...Z`` string."""
    if not isinstance(dt, datetime):
        raise ValueError(f"Expected datetime instance, got {type(dt).__name__}")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
