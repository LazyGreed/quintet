#!/usr/bin/env python3
"""Workflow v4 event-sourced CWF-net marking ledger and crash-replay engine (ADR 0010)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Iterator

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import (  # noqa: E402
    atomic_write_json as _common_atomic_write_json,
    parse_utc_iso8601,
)

ZERO_HASH = "0" * 64
EVENTS_FILENAME = "net-events.jsonl"
MARKING_FILENAME = "net-marking.json"
LOCK_FILENAME = "net.lock"

VALID_FAILURE_CLASSES = (
    "ownership",
    "test_fail",
    "contract_drift",
    "merge_conflict",
    "flake",
    "unknown",
)

RECOVERY_HINTS: dict[str, str] = {
    "flake": "Immediate retry allowed (transient flake).",
    "ownership": "Revert out-of-scope edits to match WRITE OWNERSHIP before retry.",
    "contract_drift": "Re-verify or update upstream contract bindings/manifest before retry.",
    "merge_conflict": "Rebase or re-integrate against the latest target branch tip before retry.",
    "test_fail": "Fix the failing test or lint check before retry.",
    "unknown": "Inspect the last failure detail and root cause before retry.",
}

STREAM_META_DEFAULTS: dict[str, Any] = {
    "attempt": 0,
    "pid": None,
    "digests": {},
    "verdict": None,
    "error_hash": None,
    "failure_class": None,
    "recovery_hint": None,
    "last_failure": None,
    "landed_sha": None,
    "base_sha": None,
    "wait_reason": None,
    "wake_on": None,
    "wait_until": None,
    "context_mode": None,
    "proposer_stream": None,
}

RECLAIMABLE_PREFIXES = ("P_permit:", "P_lock:")


class LedgerError(Exception):
    """Domain error raised on fail-closed ledger validation or I/O failures."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class LedgerInitializedError(LedgerError):
    """Raised when initializing an already-initialized ledger without force."""


class LedgerNotInitializedError(LedgerError):
    """Raised when operating on an uninitialized ledger."""


class TokenConservationError(LedgerError):
    """Raised when a transition attempts to consume a missing token."""


class LedgerIntegrityError(LedgerError):
    """Raised when event log sequence or hash chain verification fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _compute_event_hash(event: dict[str, Any]) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _parse_csv_tokens(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _is_reclaimable_token(token: str) -> bool:
    return token.startswith(RECLAIMABLE_PREFIXES)


def validate_failure_class(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise LedgerError(
            f"invalid failure_class {value!r}; expected one of {', '.join(VALID_FAILURE_CLASSES)}",
            code=2,
        )
    normalized = value.strip().lower()
    if normalized not in VALID_FAILURE_CLASSES:
        raise LedgerError(
            f"invalid failure_class {value!r}; expected one of {', '.join(VALID_FAILURE_CLASSES)}",
            code=2,
        )
    return normalized


def recovery_hint_for(failure_class: str | None) -> str | None:
    if not failure_class:
        return None
    return RECOVERY_HINTS.get(failure_class, RECOVERY_HINTS["unknown"])


def _validate_non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LedgerError(f"{label} must be a non-negative integer, got {value!r}")
    return value


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _common_atomic_write_json(path, data, sort_keys=True, indent=2, mode=0o600)


def _append_jsonl_lines(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    payload = "".join(_canonical_json(rec) + "\n" for rec in records).encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        total = len(payload)
        while written < total:
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write: os.write returned 0 bytes")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)


def _append_jsonl_line(path: Path, record: dict[str, Any]) -> None:
    _append_jsonl_lines(path, [record])


def _write_jsonl_fresh(path: Path, record: dict[str, Any]) -> None:
    line = (_canonical_json(record) + "\n").encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp-",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(line)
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


def _parse_net_spec(net_spec: dict[str, Any]) -> tuple[list[str], list[str], dict[str, dict[str, Any]]]:
    if not isinstance(net_spec, dict):
        raise LedgerError("net specification must be a JSON object")

    unlimited: set[str] = set()
    raw_unlimited = net_spec.get("unlimited_places", [])
    if not isinstance(raw_unlimited, list):
        raise LedgerError("unlimited_places must be a list of place keys")
    for place in raw_unlimited:
        if isinstance(place, str) and place.strip():
            unlimited.add(place.strip())

    for cap_key in ("capacities", "permits", "limits"):
        cap_map = net_spec.get(cap_key)
        if isinstance(cap_map, dict):
            for place, cap in cap_map.items():
                if not isinstance(place, str) or not place.strip():
                    raise LedgerError(f"invalid place key in {cap_key}: {place!r}")
                parsed = _validate_non_negative_int(cap, f"{cap_key}[{place}]")
                if parsed == 0:
                    unlimited.add(place.strip())

    raw_places = net_spec.get("places")
    if isinstance(raw_places, dict):
        for place, cfg in raw_places.items():
            if isinstance(place, str) and place.strip() and isinstance(cfg, dict):
                if cfg.get("unlimited") is True:
                    unlimited.add(place.strip())
                elif "capacity" in cfg and cfg["capacity"] is not None:
                    if _validate_non_negative_int(cfg["capacity"], f"places[{place}].capacity") == 0:
                        unlimited.add(place.strip())

    tokens: list[str] = []
    raw_tokens = None
    for key in ("tokens", "initial_tokens", "initial_marking"):
        if key in net_spec:
            raw_tokens = net_spec[key]
            break

    if isinstance(raw_tokens, list):
        for tok in raw_tokens:
            if not isinstance(tok, str) or not tok.strip():
                raise LedgerError(f"invalid token entry in net spec: {tok!r}")
            t = tok.strip()
            if t not in unlimited:
                tokens.append(t)
    elif isinstance(raw_tokens, dict):
        for place, count in raw_tokens.items():
            if not isinstance(place, str) or not place.strip():
                raise LedgerError(f"invalid place key in initial marking: {place!r}")
            p = place.strip()
            if isinstance(count, str) and count.strip() == "unlimited":
                unlimited.add(p)
            else:
                n = _validate_non_negative_int(count, f"initial_marking[{p}]")
                if n > 0 and p not in unlimited:
                    tokens.extend([p] * n)
    elif raw_tokens is not None:
        raise LedgerError("initial tokens must be a list or object")

    streams: dict[str, dict[str, Any]] = {}
    raw_streams = net_spec.get("streams")
    if isinstance(raw_streams, dict):
        for stream_id, meta in raw_streams.items():
            if not isinstance(stream_id, str) or not stream_id.strip():
                raise LedgerError(f"invalid stream id: {stream_id!r}")
            entry = dict(STREAM_META_DEFAULTS)
            entry["digests"] = {}
            if isinstance(meta, dict):
                entry.update(meta)
            streams[stream_id.strip()] = entry
    elif isinstance(raw_streams, list):
        for stream_id in raw_streams:
            if not isinstance(stream_id, str) or not stream_id.strip():
                raise LedgerError(f"invalid stream id: {stream_id!r}")
            entry = dict(STREAM_META_DEFAULTS)
            entry["digests"] = {}
            streams[stream_id.strip()] = entry

    if raw_tokens is None and streams:
        for stream_id in sorted(streams):
            tok = f"P_pending:{stream_id}"
            if tok not in unlimited:
                tokens.append(tok)

    tokens = [t for t in tokens if t not in unlimited]
    tokens.sort()
    return tokens, sorted(unlimited), streams


def _empty_marking() -> dict[str, Any]:
    return {
        "initialized": True,
        "seq": 0,
        "last_hash": ZERO_HASH,
        "updated_at": None,
        "tokens": [],
        "unlimited_places": [],
        "streams": {},
    }


def _ensure_stream_entry(streams: dict[str, dict[str, Any]], stream_id: str) -> dict[str, Any]:
    if stream_id not in streams:
        entry = dict(STREAM_META_DEFAULTS)
        entry["digests"] = {}
        entry["held_tokens"] = []
        streams[stream_id] = entry
    elif "held_tokens" not in streams[stream_id]:
        streams[stream_id]["held_tokens"] = []
    return streams[stream_id]


def _apply_event_to_marking(marking: dict[str, Any], event: dict[str, Any]) -> None:
    tx = event.get("tx")
    stream = event.get("stream")
    consumed = list(event.get("consumed") or [])
    produced = list(event.get("produced") or [])
    meta = event.get("meta") or {}

    if tx == "T_init":
        unlimited = sorted(set(meta.get("unlimited_places") or []))
        marking["unlimited_places"] = unlimited
        marking["tokens"] = []
        marking["streams"] = {}
        init_streams = meta.get("initial_streams") or {}
        if isinstance(init_streams, dict):
            for sid, smeta in init_streams.items():
                entry = _ensure_stream_entry(marking["streams"], sid)
                if isinstance(smeta, dict):
                    entry.update(smeta)
                    if "held_tokens" not in entry or not isinstance(entry["held_tokens"], list):
                        entry["held_tokens"] = []

    unlimited_set = set(marking.get("unlimited_places") or [])
    tokens = list(marking.get("tokens") or [])

    # Validate and consume non-unlimited tokens atomically on a copy first.
    for tok in consumed:
        if tok in unlimited_set:
            continue
        try:
            tokens.remove(tok)
        except ValueError as exc:
            raise TokenConservationError(
                f"transition {tx!r} (seq={event.get('seq')}) cannot consume missing token {tok!r}"
            ) from exc

    for tok in produced:
        if tok in unlimited_set:
            continue
        tokens.append(tok)

    tokens.sort()
    marking["tokens"] = tokens
    marking["seq"] = event["seq"]
    marking["last_hash"] = event["hash"]
    marking["updated_at"] = event["ts"]

    if stream:
        entry = _ensure_stream_entry(marking["streams"], stream)
        held = list(entry.get("held_tokens") or [])
        for tok in consumed:
            if tok not in unlimited_set and _is_reclaimable_token(tok):
                held.append(tok)
        for tok in produced:
            if tok not in unlimited_set and _is_reclaimable_token(tok):
                try:
                    held.remove(tok)
                except ValueError:
                    pass
        held.sort()
        entry["held_tokens"] = held

        if isinstance(meta, dict):
            for k, v in meta.items():
                if k == "digests" and isinstance(v, dict) and isinstance(entry.get("digests"), dict):
                    merged = dict(entry["digests"])
                    merged.update(v)
                    entry["digests"] = merged
                elif k == "failure_class":
                    fc = validate_failure_class(v)
                    entry["failure_class"] = fc
                    if "recovery_hint" not in meta:
                        entry["recovery_hint"] = recovery_hint_for(fc)
                elif k != "held_tokens":
                    entry[k] = v


class TransactionContext:
    """Mutable transaction handle yielded inside `NetLedger.run_locked_transaction`."""

    def __init__(self, marking: dict[str, Any]) -> None:
        self.marking = marking
        self._events: list[dict[str, Any]] = []

    @property
    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def emit(
        self,
        tx: str,
        stream: str,
        project: str | None = None,
        consumed: list[str] | None = None,
        produced: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not tx or not isinstance(tx, str):
            raise LedgerError("event.tx must be a non-empty string")
        if not stream or not isinstance(stream, str):
            raise LedgerError("event.stream must be a non-empty string")
        if meta is not None and not isinstance(meta, dict):
            raise LedgerError("event.meta must be a JSON object")
        event: dict[str, Any] = {
            "seq": int(self.marking["seq"]) + 1,
            "ts": _utc_now_iso(),
            "tx": tx,
            "stream": stream,
            "project": project,
            "consumed": list(consumed or []),
            "produced": list(produced or []),
            "meta": dict(meta or {}),
            "prev_hash": self.marking["last_hash"],
        }
        event["hash"] = _compute_event_hash(event)
        _apply_event_to_marking(self.marking, event)
        self._events.append(event)
        return event


class NetLedger:
    """Event-sourced CWF-net marking ledger backed by JSONL journal + atomic snapshot."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.events_path = self.state_dir / EVENTS_FILENAME
        self.marking_path = self.state_dir / MARKING_FILENAME
        self.lock_path = self.state_dir / LOCK_FILENAME
        self._lock_depth = 0

    @contextmanager
    def _locked(self) -> Iterator[None]:
        if self._lock_depth > 0:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_marking_unlocked(self) -> dict[str, Any]:
        if not self.events_path.exists() or not self.marking_path.exists():
            raise LedgerNotInitializedError(f"ledger not initialized in {self.state_dir}")
        try:
            with self.marking_path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise LedgerIntegrityError(
                f"corrupted marking snapshot {self.marking_path}: {exc}; run replay"
            ) from exc
        if not isinstance(data, dict) or not data.get("initialized"):
            raise LedgerIntegrityError(f"invalid marking snapshot {self.marking_path}; run replay")
        return data

    def init(self, net_path: str | Path, force: bool = False) -> dict[str, Any]:
        spec_path = Path(net_path)
        if not spec_path.is_file():
            raise LedgerError(f"net spec file not found: {spec_path}")
        try:
            raw_bytes = spec_path.read_bytes()
            net_spec = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LedgerError(f"failed to parse net spec {spec_path}: {exc}") from exc

        tokens, unlimited_places, initial_streams = _parse_net_spec(net_spec)
        net_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        with self._locked():
            if not force and (self.events_path.exists() or self.marking_path.exists()):
                raise LedgerInitializedError(
                    f"ledger already initialized in {self.state_dir}; pass --force to overwrite"
                )

            event: dict[str, Any] = {
                "seq": 1,
                "ts": _utc_now_iso(),
                "tx": "T_init",
                "stream": None,
                "project": net_spec.get("project"),
                "consumed": [],
                "produced": tokens,
                "meta": {
                    "unlimited_places": unlimited_places,
                    "initial_streams": initial_streams,
                    "net_sha256": net_sha256,
                },
                "prev_hash": ZERO_HASH,
            }
            event["hash"] = _compute_event_hash(event)

            marking = _empty_marking()
            _apply_event_to_marking(marking, event)

            _write_jsonl_fresh(self.events_path, event)
            _atomic_write_json(self.marking_path, marking)
            return event

    def _read_tail_event_unlocked(self) -> dict[str, Any] | None:
        if not self.events_path.is_file():
            return None
        try:
            with self.events_path.open("rb") as fh:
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
                return json.loads(lines[-1].decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _sync_marking_unlocked(self) -> dict[str, Any]:
        marking: dict[str, Any] | None = None
        if self.marking_path.is_file():
            try:
                marking = self._read_marking_unlocked()
            except LedgerIntegrityError:
                marking = None
        if marking is not None:
            raw_seq = marking.get("seq")
            last_hash = marking.get("last_hash")
            if (
                isinstance(raw_seq, int)
                and not isinstance(raw_seq, bool)
                and isinstance(last_hash, str)
            ):
                tail = self._read_tail_event_unlocked()
                if (
                    isinstance(tail, dict)
                    and not isinstance(tail.get("seq"), bool)
                    and tail.get("seq") == raw_seq
                    and tail.get("hash") == last_hash
                ):
                    return marking
        if not self.events_path.is_file():
            raise LedgerNotInitializedError(f"ledger not initialized in {self.state_dir}")
        return self._replay_journal_unlocked()

    def run_locked_transaction(
        self,
        callback: Callable[[TransactionContext], Any],
        *,
        on_persist: Callable[[dict[str, Any], list[dict[str, Any]], Any], None] | None = None,
    ) -> tuple[list[dict[str, Any]], Any]:
        """Run a read-compute-commit transition atomically under the ledger flock.

        If `on_persist` raises after journal lines were appended, the journal is
        truncated back to its prior byte offset before releasing the lock so
        side-effect files and the journal never desynchronize.
        """
        with self._locked():
            marking = self._sync_marking_unlocked()
            working = copy.deepcopy(marking)
            ctx = TransactionContext(working)
            result = callback(ctx)
            emitted = list(ctx._events)
            if emitted:
                orig_size = self.events_path.stat().st_size if self.events_path.exists() else 0
                try:
                    _append_jsonl_lines(self.events_path, emitted)
                    if on_persist is not None:
                        on_persist(working, emitted, result)
                    _atomic_write_json(self.marking_path, working)
                except BaseException:
                    try:
                        fd = os.open(str(self.events_path), os.O_WRONLY)
                        try:
                            os.ftruncate(fd, orig_size)
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                    except OSError:
                        pass
                    raise
            elif on_persist is not None:
                on_persist(working, emitted, result)
            return emitted, result

    def append_batch(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate and append multiple transition events atomically under one flock."""
        if not isinstance(events, list) or not events:
            raise LedgerError("events must be a non-empty list")

        normalized: list[dict[str, Any]] = []
        for idx, spec in enumerate(events):
            if not isinstance(spec, dict):
                raise LedgerError(f"event[{idx}] must be a dict")
            tx = spec.get("tx")
            stream = spec.get("stream")
            meta = spec.get("meta")
            if not tx or not isinstance(tx, str):
                raise LedgerError(f"event[{idx}].tx must be a non-empty string")
            if not stream or not isinstance(stream, str):
                raise LedgerError(f"event[{idx}].stream must be a non-empty string")
            if meta is not None and not isinstance(meta, dict):
                raise LedgerError(f"event[{idx}].meta must be a JSON object")
            normalized.append(
                {
                    "tx": tx,
                    "stream": stream,
                    "project": spec.get("project"),
                    "consumed": list(spec.get("consumed") or []),
                    "produced": list(spec.get("produced") or []),
                    "meta": dict(meta or {}),
                }
            )

        with self._locked():
            marking = self._sync_marking_unlocked()
            working = copy.deepcopy(marking)
            built_events: list[dict[str, Any]] = []
            for spec in normalized:
                event: dict[str, Any] = {
                    "seq": int(working["seq"]) + 1,
                    "ts": _utc_now_iso(),
                    "tx": spec["tx"],
                    "stream": spec["stream"],
                    "project": spec["project"],
                    "consumed": spec["consumed"],
                    "produced": spec["produced"],
                    "meta": spec["meta"],
                    "prev_hash": working["last_hash"],
                }
                event["hash"] = _compute_event_hash(event)
                _apply_event_to_marking(working, event)
                built_events.append(event)

            orig_size = self.events_path.stat().st_size if self.events_path.exists() else 0
            try:
                _append_jsonl_lines(self.events_path, built_events)
                _atomic_write_json(self.marking_path, working)
            except BaseException:
                try:
                    fd = os.open(str(self.events_path), os.O_WRONLY)
                    try:
                        os.ftruncate(fd, orig_size)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    pass
                raise
            return built_events

    def append(
        self,
        tx: str,
        stream: str,
        project: str | None = None,
        consumed: list[str] | None = None,
        produced: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.append_batch(
            [
                {
                    "tx": tx,
                    "stream": stream,
                    "project": project,
                    "consumed": consumed,
                    "produced": produced,
                    "meta": meta,
                }
            ]
        )[0]

    def status(self) -> dict[str, Any]:
        if not self.state_dir.is_dir() or not self.marking_path.is_file():
            return {"initialized": False}
        with self._locked():
            if not self.marking_path.is_file():
                return {"initialized": False}
            try:
                with self.marking_path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                raise LedgerIntegrityError(
                    f"corrupted marking snapshot {self.marking_path}: {exc}; run replay"
                ) from exc
            if not isinstance(data, dict):
                raise LedgerIntegrityError(f"invalid marking snapshot {self.marking_path}; run replay")
            return data

    def _replay_journal_unlocked(self) -> dict[str, Any]:
        if not self.events_path.is_file():
            raise LedgerNotInitializedError(f"event journal not found: {self.events_path}")

        marking = _empty_marking()
        expected_seq = 1
        expected_prev_hash = ZERO_HASH
        event_count = 0

        try:
            raw_lines = self.events_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerIntegrityError(f"failed reading journal {self.events_path}: {exc}") from exc

        for line_no, raw_line in enumerate(raw_lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise LedgerIntegrityError(
                    f"malformed JSON at {self.events_path}:{line_no}: {exc}"
                ) from exc
            if not isinstance(event, dict):
                raise LedgerIntegrityError(
                    f"non-object event at {self.events_path}:{line_no}"
                )

            seq = event.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
                raise LedgerIntegrityError(
                    f"seq mismatch at line {line_no}: expected {expected_seq}, got {seq!r}"
                )
            if expected_seq == 1 and event.get("tx") != "T_init":
                raise LedgerIntegrityError(
                    f"first event must be T_init, got {event.get('tx')!r}"
                )
            prev_hash = event.get("prev_hash")
            if prev_hash != expected_prev_hash:
                raise LedgerIntegrityError(
                    f"prev_hash mismatch at seq={seq}: expected {expected_prev_hash}, got {prev_hash!r}"
                )
            actual_hash = event.get("hash")
            computed_hash = _compute_event_hash(event)
            if actual_hash != computed_hash:
                raise LedgerIntegrityError(
                    f"hash mismatch at seq={seq}: expected {computed_hash}, got {actual_hash!r}"
                )

            _apply_event_to_marking(marking, event)
            expected_seq += 1
            expected_prev_hash = actual_hash
            event_count += 1

        if event_count == 0:
            raise LedgerIntegrityError(f"event journal is empty: {self.events_path}")

        return marking

    def replay(self, reclaim_dead_pids: bool = False) -> dict[str, Any]:
        if not self.events_path.is_file():
            raise LedgerNotInitializedError(f"event journal not found: {self.events_path}")

        with self._locked():
            marking = self._replay_journal_unlocked()
            reclaim_events: list[dict[str, Any]] = []
            if reclaim_dead_pids:
                reclaim_events = self._reclaim_dead_pids_unlocked(marking)

            if reclaim_events:
                orig_size = self.events_path.stat().st_size if self.events_path.exists() else 0
                try:
                    _append_jsonl_lines(self.events_path, reclaim_events)
                    _atomic_write_json(self.marking_path, marking)
                except BaseException:
                    try:
                        fd = os.open(str(self.events_path), os.O_WRONLY)
                        try:
                            os.ftruncate(fd, orig_size)
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                    except OSError:
                        pass
                    raise
            else:
                _atomic_write_json(self.marking_path, marking)
            return marking

    def _reclaim_dead_pids_unlocked(self, marking: dict[str, Any]) -> list[dict[str, Any]]:
        unlimited_set = set(marking.get("unlimited_places") or [])
        streams = marking.get("streams") or {}
        now = datetime.now(timezone.utc)
        reclaim_events: list[dict[str, Any]] = []

        for stream_id in sorted(streams):
            active_tok = f"P_active:{stream_id}"
            verifying_tok = f"P_verifying:{stream_id}"
            waiting_tok = f"P_waiting:{stream_id}"
            if active_tok in marking["tokens"]:
                source_tok = active_tok
            elif verifying_tok in marking["tokens"]:
                source_tok = verifying_tok
            elif waiting_tok in marking["tokens"]:
                source_tok = waiting_tok
            else:
                continue
            entry = streams[stream_id]
            pid = entry.get("pid")
            is_dead = False
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    is_dead = True
                except PermissionError:
                    is_dead = False
            wait_expired = False
            if source_tok == waiting_tok and entry.get("wait_until"):
                try:
                    if now >= parse_utc_iso8601(entry["wait_until"]):
                        wait_expired = True
                except (ValueError, TypeError):
                    pass
            if not is_dead and not wait_expired:
                continue

            orphaned = [
                tok
                for tok in (entry.get("held_tokens") or [])
                if tok not in unlimited_set and _is_reclaimable_token(tok)
            ]
            produced = [f"P_recovering:{stream_id}"] + sorted(orphaned)

            reclaim_event: dict[str, Any] = {
                "seq": int(marking["seq"]) + 1,
                "ts": _utc_now_iso(),
                "tx": "T_reclaim",
                "stream": stream_id,
                "project": None,
                "consumed": [source_tok],
                "produced": produced,
                "meta": {
                    "pid": None,
                    "reclaimed_pid": pid,
                    "wait_reason": None,
                    "wake_on": None,
                    "wait_until": None,
                },
                "prev_hash": marking["last_hash"],
            }
            reclaim_event["hash"] = _compute_event_hash(reclaim_event)

            _apply_event_to_marking(marking, reclaim_event)
            reclaim_events.append(reclaim_event)

        return reclaim_events


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v4-ledger.py",
        description="Workflow v4 event-sourced CWF-net marking ledger and crash-replay engine.",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize ledger from a net JSON specification.")
    p_init.add_argument("--state-dir", required=True, help="Directory holding ledger state files.")
    p_init.add_argument("--net", required=True, help="Path to CWF-net JSON specification.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing ledger state.")

    p_append = sub.add_parser("append", help="Append a transition event and update marking.")
    p_append.add_argument("--state-dir", required=True, help="Directory holding ledger state files.")
    p_append.add_argument("--tx", required=True, help="Transition name.")
    p_append.add_argument("--stream", required=True, help="Stream identifier.")
    p_append.add_argument("--project", default=None, help="Optional project identifier.")
    p_append.add_argument("--consumed", default="", help="Comma-separated consumed place keys.")
    p_append.add_argument("--produced", default="", help="Comma-separated produced place keys.")
    p_append.add_argument("--meta-json", default=None, help="JSON object of stream metadata updates.")

    p_status = sub.add_parser("status", help="Print materialized marking snapshot.")
    p_status.add_argument("--state-dir", required=True, help="Directory holding ledger state files.")

    p_replay = sub.add_parser("replay", help="Replay event journal from seq=1 to rebuild marking.")
    p_replay.add_argument("--state-dir", required=True, help="Directory holding ledger state files.")
    p_replay.add_argument(
        "--reclaim-dead-pids",
        action="store_true",
        help="Reclaim orphaned P_permit/P_lock tokens from active streams whose PID exited.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    ledger = NetLedger(args.state_dir)

    try:
        if args.cmd == "init":
            result = ledger.init(args.net, force=args.force)
        elif args.cmd == "append":
            meta: dict[str, Any] | None = None
            if args.meta_json is not None:
                try:
                    meta = json.loads(args.meta_json)
                except json.JSONDecodeError as exc:
                    raise LedgerError(f"invalid --meta-json: {exc}") from exc
                if not isinstance(meta, dict):
                    raise LedgerError("--meta-json must decode to a JSON object")
            result = ledger.append(
                tx=args.tx,
                stream=args.stream,
                project=args.project,
                consumed=_parse_csv_tokens(args.consumed),
                produced=_parse_csv_tokens(args.produced),
                meta=meta,
            )
        elif args.cmd == "status":
            result = ledger.status()
        elif args.cmd == "replay":
            result = ledger.replay(reclaim_dead_pids=args.reclaim_dead_pids)
        else:
            raise LedgerError(f"unknown subcommand: {args.cmd}")
    except LedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code

    print(json.dumps(result, sort_keys=True, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
