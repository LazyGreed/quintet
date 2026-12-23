#!/usr/bin/env python3
"""Mutable, KV-cache-safe shared coordination board for Quintet Workflow v4.

Pure Python >= 3.8 stdlib (ADR 0001, ADR 0011). Stores an flock-locked
append-only audit journal (``board-events.jsonl``, mode 0o600) with a SHA-256
hash chain plus a materialized live index (``board-live.json``) so:

- ``search`` returns only active (non-deleted) latest note revisions (0 stale
  claims) without mutating callers' earlier conversation prefixes.
- ``edit`` and ``delete`` update notes in place by any active peer, even after
  the original author retires.
- ``prune-stream`` removes open ``claim`` notes for a finished/halted stream
  while preserving ``finding``, ``interface``, and ``blocker`` notes.
- ``replay`` deterministically reconstructs ``board-live.json`` from
  ``board-events.jsonl`` with torn-tail recovery.

Exit codes: 0 ok, 1 domain/not-found/integrity error, 2 malformed input.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _quintet_common import atomic_write_json, has_control_chars  # noqa: E402

EXIT_OK = 0
EXIT_DOMAIN = 1
EXIT_USAGE = 2

BOARD_SCHEMA_VERSION = 1
VALID_NOTE_TYPES = ("claim", "finding", "interface", "blocker")
VALID_NOTE_STATUSES = ("open", "resolved", "superseded")

EVENTS_FILENAME = "board-events.jsonl"
LIVE_FILENAME = "board-live.json"
LOCK_FILENAME = "board.lock"


class BoardError(Exception):
    """Fail-closed domain or I/O error."""

    def __init__(self, message: str, code: int = EXIT_DOMAIN) -> None:
        super().__init__(message)
        self.code = code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _compute_event_hash(event: Dict[str, Any]) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _validate_token(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BoardError(f"{label} must be a non-empty string", code=EXIT_USAGE)
    cleaned = value.strip()
    if has_control_chars(cleaned):
        raise BoardError(f"{label} contains forbidden control characters", code=EXIT_USAGE)
    return cleaned


def _validate_note_type(value: str) -> str:
    cleaned = _validate_token(value, "note type").lower()
    if cleaned not in VALID_NOTE_TYPES:
        raise BoardError(
            f"invalid note type {value!r}; expected one of {', '.join(VALID_NOTE_TYPES)}",
            code=EXIT_USAGE,
        )
    return cleaned


def _validate_note_status(value: str) -> str:
    cleaned = _validate_token(value, "status").lower()
    if cleaned not in VALID_NOTE_STATUSES:
        raise BoardError(
            f"invalid status {value!r}; expected one of {', '.join(VALID_NOTE_STATUSES)}",
            code=EXIT_USAGE,
        )
    return cleaned


def _parse_paths(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    for item in raw.split(","):
        tok = item.strip()
        if not tok:
            continue
        if has_control_chars(tok):
            raise BoardError(f"path {tok!r} contains control characters", code=EXIT_USAGE)
        if tok not in out:
            out.append(tok)
    return out


def _board_paths(run_dir: Path) -> Tuple[Path, Path, Path]:
    return (
        run_dir / EVENTS_FILENAME,
        run_dir / LIVE_FILENAME,
        run_dir / LOCK_FILENAME,
    )


@contextmanager
def _board_lock(run_dir: Path) -> Iterator[None]:
    run_dir.mkdir(parents=True, exist_ok=True)
    _, _, lock_path = _board_paths(run_dir)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _empty_live_state() -> Dict[str, Any]:
    return {
        "schema_version": BOARD_SCHEMA_VERSION,
        "seq": 0,
        "last_hash": "genesis",
        "next_note_seq": 1,
        "notes": {},
    }


def _apply_event(state: Dict[str, Any], event: Dict[str, Any]) -> None:
    op = event.get("op")
    notes = state["notes"]
    if op == "init":
        pass
    elif op == "post":
        note_id = event["note_id"]
        if note_id in notes:
            raise BoardError(f"duplicate note_id {note_id!r} in event log", code=EXIT_DOMAIN)
        notes[note_id] = {
            "note_id": note_id,
            "type": event["type"],
            "stream": event["stream"],
            "author": event["actor"],
            "title": event["title"],
            "body": event["body"],
            "paths": list(event.get("paths", [])),
            "status": event.get("status", "open"),
            "version": 1,
            "deleted": False,
            "delete_reason": None,
            "created_at": event["ts"],
            "updated_at": event["ts"],
            "updated_by": event["actor"],
        }
        state["next_note_seq"] = max(int(state["next_note_seq"]), int(event.get("note_seq", 0)) + 1)
    elif op == "edit":
        note_id = event["note_id"]
        note = notes.get(note_id)
        if note is None:
            raise BoardError(f"note {note_id!r} not found", code=EXIT_DOMAIN)
        if note.get("deleted"):
            raise BoardError(f"cannot edit deleted note {note_id!r}", code=EXIT_DOMAIN)
        patch = event.get("patch", {})
        for field in ("title", "body", "paths", "status"):
            if field in patch:
                note[field] = list(patch[field]) if field == "paths" else patch[field]
        note["version"] = int(note["version"]) + 1
        note["updated_at"] = event["ts"]
        note["updated_by"] = event["actor"]
    elif op == "delete":
        note_id = event["note_id"]
        note = notes.get(note_id)
        if note is None:
            raise BoardError(f"note {note_id!r} not found", code=EXIT_DOMAIN)
        note["deleted"] = True
        note["delete_reason"] = event.get("reason")
        note["version"] = int(note["version"]) + 1
        note["updated_at"] = event["ts"]
        note["updated_by"] = event["actor"]
    elif op == "prune_stream":
        target_stream = event["stream"]
        reason = event.get("reason") or "stream_pruned"
        for note in notes.values():
            if (
                not note.get("deleted")
                and note.get("stream") == target_stream
                and note.get("type") == "claim"
            ):
                note["deleted"] = True
                note["delete_reason"] = reason
                note["version"] = int(note["version"]) + 1
                note["updated_at"] = event["ts"]
                note["updated_by"] = event["actor"]
    else:
        raise BoardError(f"unknown board event op {op!r}", code=EXIT_DOMAIN)

    state["seq"] = int(event["seq"])
    state["last_hash"] = str(event["hash"])


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_live_state(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and isinstance(data.get("notes"), dict)
        and _is_non_bool_int(data.get("seq"))
        and isinstance(data.get("last_hash"), str)
        and _is_non_bool_int(data.get("next_note_seq"))
    )


def _read_tail_event_locked(events_path: Path) -> Optional[Dict[str, Any]]:
    if not events_path.is_file():
        return None
    try:
        with events_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                return None
            chunk_size = min(size, 65536)
            while True:
                fh.seek(max(0, size - chunk_size))
                data = fh.read(chunk_size)
                lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
                if len(lines) >= 2 or chunk_size >= size:
                    break
                chunk_size = min(size, chunk_size * 2)
            if not lines:
                return None
            parsed = json.loads(lines[-1].decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _read_events(events_path: Path, *, allow_torn_tail: bool = False) -> Tuple[List[Dict[str, Any]], int]:
    if not events_path.exists():
        raise BoardError(f"board not initialized at {events_path.parent}", code=EXIT_DOMAIN)
    raw_bytes = events_path.read_bytes()
    if not raw_bytes:
        raise BoardError(f"board event journal is empty: {events_path}", code=EXIT_DOMAIN)
    lines = raw_bytes.splitlines(keepends=True)
    last_nonempty_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip():
            last_nonempty_idx = idx
            break
    events: List[Dict[str, Any]] = []
    valid_bytes = 0
    truncated_tail = 0

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped:
            valid_bytes += len(raw_line)
            continue
        is_last = idx == last_nonempty_idx
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if allow_torn_tail and is_last:
                truncated_tail = len(raw_bytes) - valid_bytes
                break
            raise BoardError(f"corrupt event at line {idx + 1}: {exc}", code=EXIT_DOMAIN) from exc
        if not isinstance(obj, dict):
            raise BoardError(f"event at line {idx + 1} is not a JSON object", code=EXIT_DOMAIN)
        expected_seq = len(events) + 1
        expected_prev = events[-1]["hash"] if events else "genesis"
        seq = obj.get("seq")
        if not _is_non_bool_int(seq) or seq != expected_seq:
            raise BoardError(
                f"integrity check failed at event line {idx + 1} (seq={seq!r})",
                code=EXIT_DOMAIN,
            )
        if expected_seq == 1 and obj.get("op") != "init":
            raise BoardError(
                f"first event must be init, got {obj.get('op')!r}",
                code=EXIT_DOMAIN,
            )
        if (
            obj.get("prev_hash") != expected_prev
            or obj.get("hash") != _compute_event_hash(obj)
        ):
            raise BoardError(
                f"integrity check failed at event line {idx + 1} (seq={seq!r})",
                code=EXIT_DOMAIN,
            )
        events.append(obj)
        valid_bytes += len(raw_line)

    if not events:
        raise BoardError(f"board event journal is empty: {events_path}", code=EXIT_DOMAIN)

    if truncated_tail > 0 and allow_torn_tail:
        with open(str(events_path), "r+b") as fh:
            fh.truncate(valid_bytes)
            fh.flush()
            os.fsync(fh.fileno())
    return events, truncated_tail


def _append_event_locked(run_dir: Path, payload: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    events_path, live_path, _ = _board_paths(run_dir)
    event = dict(payload)
    event["seq"] = int(state["seq"]) + 1
    event["ts"] = _utc_now_iso()
    event["prev_hash"] = str(state["last_hash"])
    event["hash"] = _compute_event_hash(event)

    # Validate transition against a shallow copy before touching disk
    next_state = json.loads(json.dumps(state))
    _apply_event(next_state, event)

    line_bytes = (_canonical_json(event) + "\n").encode("utf-8")
    fd = os.open(str(events_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        start_pos = os.lseek(fd, 0, os.SEEK_END)
        try:
            written = 0
            while written < len(line_bytes):
                n = os.write(fd, line_bytes[written:])
                if n <= 0:
                    raise OSError("short write appending board event")
                written += n
            os.fsync(fd)
            atomic_write_json(live_path, next_state, indent=2, sort_keys=True, mode=0o600)
        except BaseException:
            try:
                os.ftruncate(fd, start_pos)
                os.fsync(fd)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)

    return event


def _load_live_locked(run_dir: Path) -> Dict[str, Any]:
    events_path, live_path, _ = _board_paths(run_dir)
    if not events_path.exists():
        raise BoardError(f"board not initialized at {run_dir}", code=EXIT_DOMAIN)
    if live_path.is_file():
        try:
            data = json.loads(live_path.read_text(encoding="utf-8"))
            if _is_valid_live_state(data):
                tail = _read_tail_event_locked(events_path)
                if (
                    isinstance(tail, dict)
                    and _is_non_bool_int(tail.get("seq"))
                    and isinstance(tail.get("hash"), str)
                    and tail["seq"] == data["seq"]
                    and tail["hash"] == data["last_hash"]
                ):
                    return data
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
    events, _ = _read_events(events_path, allow_torn_tail=False)
    state = _empty_live_state()
    for ev in events:
        _apply_event(state, ev)
    atomic_write_json(live_path, state, indent=2, sort_keys=True, mode=0o600)
    return state


def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    actor = _validate_token(args.actor, "actor")
    with _board_lock(run_dir):
        events_path, live_path, _ = _board_paths(run_dir)
        if events_path.exists() and not args.force:
            raise BoardError(f"board already initialized at {run_dir} (use --force to reset)", code=EXIT_DOMAIN)
        if args.force:
            for p in (events_path, live_path):
                if p.exists():
                    p.unlink()
        state = _empty_live_state()
        ev = _append_event_locked(run_dir, {"op": "init", "actor": actor}, state)
        return {"ok": True, "op": "init", "run_dir": str(run_dir), "seq": ev["seq"]}


def cmd_post(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    stream = _validate_token(args.stream, "stream")
    actor = _validate_token(args.actor or stream, "actor")
    note_type = _validate_note_type(args.type)
    title = _validate_token(args.title, "title")
    body = args.body if args.body is not None else ""
    paths = _parse_paths(args.paths)

    with _board_lock(run_dir):
        state = _load_live_locked(run_dir)
        note_seq = int(state["next_note_seq"])
        note_id = f"note-{note_seq:04d}"
        ev = _append_event_locked(
            run_dir,
            {
                "op": "post",
                "note_id": note_id,
                "note_seq": note_seq,
                "type": note_type,
                "stream": stream,
                "actor": actor,
                "title": title,
                "body": body,
                "paths": paths,
                "status": "open",
            },
            state,
        )
        live = _load_live_locked(run_dir)
        return {"ok": True, "op": "post", "seq": ev["seq"], "note": live["notes"][note_id]}


def cmd_edit(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    note_id = _validate_token(args.note_id, "note_id")
    actor = _validate_token(args.actor, "actor")
    patch: Dict[str, Any] = {}
    if args.title is not None:
        patch["title"] = _validate_token(args.title, "title")
    if args.body is not None:
        patch["body"] = args.body
    if args.paths is not None:
        patch["paths"] = _parse_paths(args.paths)
    if args.status is not None:
        patch["status"] = _validate_note_status(args.status)
    if not patch:
        raise BoardError("edit requires at least one of --title, --body, --paths, or --status", code=EXIT_USAGE)

    with _board_lock(run_dir):
        state = _load_live_locked(run_dir)
        ev = _append_event_locked(
            run_dir,
            {"op": "edit", "note_id": note_id, "actor": actor, "patch": patch},
            state,
        )
        live = _load_live_locked(run_dir)
        return {"ok": True, "op": "edit", "seq": ev["seq"], "note": live["notes"][note_id]}


def cmd_delete(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    note_id = _validate_token(args.note_id, "note_id")
    actor = _validate_token(args.actor, "actor")
    if args.reason is not None and has_control_chars(args.reason):
        raise BoardError("reason contains forbidden control characters", code=EXIT_USAGE)
    reason = args.reason.strip() if args.reason else "deleted"
    if not reason:
        reason = "deleted"

    with _board_lock(run_dir):
        state = _load_live_locked(run_dir)
        ev = _append_event_locked(
            run_dir,
            {"op": "delete", "note_id": note_id, "actor": actor, "reason": reason},
            state,
        )
        return {"ok": True, "op": "delete", "seq": ev["seq"], "note_id": note_id, "reason": reason}


def cmd_prune_stream(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    stream = _validate_token(args.stream, "stream")
    actor = _validate_token(args.actor, "actor")
    if args.reason is not None and has_control_chars(args.reason):
        raise BoardError("reason contains forbidden control characters", code=EXIT_USAGE)
    reason = args.reason.strip() if args.reason else "stream_retired"
    if not reason:
        reason = "stream_retired"

    with _board_lock(run_dir):
        state = _load_live_locked(run_dir)
        pruned_ids = sorted(
            nid
            for nid, note in state["notes"].items()
            if not note.get("deleted")
            and note.get("stream") == stream
            and note.get("type") == "claim"
        )
        ev = _append_event_locked(
            run_dir,
            {"op": "prune_stream", "stream": stream, "actor": actor, "reason": reason},
            state,
        )
        return {
            "ok": True,
            "op": "prune_stream",
            "seq": ev["seq"],
            "stream": stream,
            "pruned_note_ids": pruned_ids,
            "pruned_count": len(pruned_ids),
        }


def cmd_search(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    note_type = _validate_note_type(args.type) if args.type else None
    stream_filter = _validate_token(args.stream, "stream") if args.stream else None
    query = args.query.strip().lower() if args.query else ""

    with _board_lock(run_dir):
        state = _load_live_locked(run_dir)
        matches: List[Dict[str, Any]] = []
        for note_id in sorted(state["notes"].keys()):
            note = state["notes"][note_id]
            if note.get("deleted") and not args.include_deleted:
                continue
            if note_type and note.get("type") != note_type:
                continue
            if stream_filter and note.get("stream") != stream_filter:
                continue
            if query:
                haystack = " ".join(
                    [
                        str(note.get("note_id", "")),
                        str(note.get("title", "")),
                        str(note.get("body", "")),
                        " ".join(note.get("paths", [])),
                    ]
                ).lower()
                if query not in haystack:
                    continue
            matches.append(note)
        return {"ok": True, "op": "search", "count": len(matches), "notes": matches}


def cmd_replay(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = Path(args.run_dir).resolve()
    with _board_lock(run_dir):
        events_path, live_path, _ = _board_paths(run_dir)
        events, truncated_bytes = _read_events(events_path, allow_torn_tail=True)
        state = _empty_live_state()
        for ev in events:
            _apply_event(state, ev)
        atomic_write_json(live_path, state, indent=2, sort_keys=True, mode=0o600)
        active_count = sum(1 for n in state["notes"].values() if not n.get("deleted"))
        return {
            "ok": True,
            "op": "replay",
            "events_replayed": len(events),
            "truncated_tail_bytes": truncated_bytes,
            "active_notes": active_count,
            "total_notes": len(state["notes"]),
            "seq": state["seq"],
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Quintet v4 mutable shared coordination board")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a board in --run-dir")
    p_init.add_argument("--run-dir", required=True)
    p_init.add_argument("--actor", default="coordinator")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_post = sub.add_parser("post", help="Post a new note to the board")
    p_post.add_argument("--run-dir", required=True)
    p_post.add_argument("--stream", required=True)
    p_post.add_argument("--actor", default=None)
    p_post.add_argument("--type", required=True, choices=VALID_NOTE_TYPES)
    p_post.add_argument("--title", required=True)
    p_post.add_argument("--body", default="")
    p_post.add_argument("--paths", default=None, help="Comma-separated paths")
    p_post.set_defaults(func=cmd_post)

    p_search = sub.add_parser("search", help="Search active board notes")
    p_search.add_argument("--run-dir", required=True)
    p_search.add_argument("--query", default=None)
    p_search.add_argument("--type", default=None, choices=VALID_NOTE_TYPES)
    p_search.add_argument("--stream", default=None)
    p_search.add_argument("--include-deleted", action="store_true")
    p_search.set_defaults(func=cmd_search)

    p_edit = sub.add_parser("edit", help="Edit a note in place")
    p_edit.add_argument("--run-dir", required=True)
    p_edit.add_argument("--note-id", required=True)
    p_edit.add_argument("--actor", required=True)
    p_edit.add_argument("--title", default=None)
    p_edit.add_argument("--body", default=None)
    p_edit.add_argument("--paths", default=None)
    p_edit.add_argument("--status", default=None, choices=VALID_NOTE_STATUSES)
    p_edit.set_defaults(func=cmd_edit)

    p_del = sub.add_parser("delete", help="Delete a stale or duplicate note from searches")
    p_del.add_argument("--run-dir", required=True)
    p_del.add_argument("--note-id", required=True)
    p_del.add_argument("--actor", required=True)
    p_del.add_argument("--reason", default="deleted")
    p_del.set_defaults(func=cmd_delete)

    p_prune = sub.add_parser("prune-stream", help="Delete open claim notes for a stream, keeping findings/interfaces")
    p_prune.add_argument("--run-dir", required=True)
    p_prune.add_argument("--stream", required=True)
    p_prune.add_argument("--actor", default="coordinator")
    p_prune.add_argument("--reason", default="stream_retired")
    p_prune.set_defaults(func=cmd_prune_stream)

    p_replay = sub.add_parser("replay", help="Deterministically rebuild live view from event log")
    p_replay.add_argument("--run-dir", required=True)
    p_replay.set_defaults(func=cmd_replay)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        result = args.func(args)
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    except BoardError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return exc.code
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
