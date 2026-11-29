"""Normalized worker events: one JSON object per line, monotonic seq, UTC timestamp."""
import json
import os
import threading
import time

ERROR_CLASSES = ("auth", "rate_limit", "quota", "unavailable", "unsupported", "sandbox",
                 "timeout", "crash", "policy", "other")
FINISH_STATUSES = ("completed", "failed", "cancelled", "timeout", "crashed")
TERMINAL = FINISH_STATUSES
FIELDS = {
    "session.started": ("harness", "native_session_id"),
    "text": ("text",),
    "tool": ("name", "status"),
    "usage": ("input", "output", "cache", "cost_usd"),
    "error": ("class", "message", "retry_at"),
    "session.finished": ("status", "result_text", "native_session_id"),
}
DEFAULTS = {"native_session_id": None, "cost_usd": None, "retry_at": None, "cache": 0,
            "input": 0, "output": 0, "message": "", "result_text": None}


def now():
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % (int(t * 1000) % 1000)


def normalize(ev):
    """Validate an event dict and return it with exactly the schema fields."""
    t = ev.get("type")
    if t not in FIELDS:
        raise ValueError("unknown event type %r" % (t,))
    out = {"type": t}
    for f in FIELDS[t]:
        if f in ev:
            out[f] = ev[f]
        elif f in DEFAULTS:
            out[f] = DEFAULTS[f]
        else:
            raise ValueError("%s: missing field %r" % (t, f))
    if t == "text" and not isinstance(out["text"], str):
        raise ValueError("text must be a string")
    if t == "tool" and not (isinstance(out["name"], str) and isinstance(out["status"], str)):
        raise ValueError("tool name/status must be strings")
    if t == "usage":
        for f in ("input", "output", "cache"):
            if not isinstance(out[f], int) or isinstance(out[f], bool):
                raise ValueError("usage.%s must be an integer" % f)
        if out["cost_usd"] is not None and not isinstance(out["cost_usd"], (int, float)):
            raise ValueError("usage.cost_usd must be a number or null")
    if t == "error" and out["class"] not in ERROR_CLASSES:
        raise ValueError("error class must be one of %s" % "|".join(ERROR_CLASSES))
    if t == "session.finished" and out["status"] not in FINISH_STATUSES:
        raise ValueError("finish status must be one of %s" % "|".join(FINISH_STATUSES))
    return out


def read_events(path, after=0):
    out = []
    try:
        with open(path, "rb") as f:
            for line in f.read().splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue  # torn or foreign line
                if ev.get("seq", 0) > after:
                    out.append(ev)
    except FileNotFoundError:
        pass
    return out


class EventWriter:
    """Append-only journal. seq continues from existing content, so crashed sessions can be finished."""

    def __init__(self, path):
        evs = read_events(path)
        self.seq = evs[-1]["seq"] if evs else 0
        self.lock = threading.Lock()
        self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def write(self, ev):
        ev = normalize(ev)
        with self.lock:
            self.seq += 1
            line = json.dumps(dict({"seq": self.seq, "ts": now()}, **ev), separators=(",", ":"))
            os.write(self.fd, (line + "\n").encode("utf-8"))  # one write = one atomic append
            return self.seq

    def close(self):
        os.close(self.fd)
