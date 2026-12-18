"""Normalized worker events: one JSON object per line, monotonic seq, UTC timestamp."""
import json
import math
import os
import re
import threading
import time

ERROR_CLASSES = ("auth", "rate_limit", "quota", "unavailable", "unsupported", "sandbox",
                 "timeout", "crash", "policy_violation", "unknown")
# Pre-rename spellings stay accepted on input and are stored under the current name.
LEGACY_CLASSES = {"policy": "policy_violation", "other": "unknown"}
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
NATIVE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")  # no leading '-', no whitespace/slashes: argv-safe
DEFAULTS = {"native_session_id": None, "cost_usd": None, "retry_at": None, "cache": 0,
            "input": 0, "output": 0, "message": "", "result_text": None}


def valid_native_id(value):
    return isinstance(value, str) and NATIVE_ID_RE.fullmatch(value) is not None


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
    if out.get("native_session_id") is not None and not valid_native_id(out["native_session_id"]):
        raise ValueError("native_session_id must match %s" % NATIVE_ID_RE.pattern)
    if t == "text" and not isinstance(out["text"], str):
        raise ValueError("text must be a string")
    if t == "tool" and not (isinstance(out["name"], str) and isinstance(out["status"], str)):
        raise ValueError("tool name/status must be strings")
    if t == "usage":
        for f in ("input", "output", "cache"):
            if not isinstance(out[f], int) or isinstance(out[f], bool):
                raise ValueError("usage.%s must be an integer" % f)
        cost = out["cost_usd"]
        if cost is not None:
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or math.isnan(cost) or math.isinf(cost):
                raise ValueError("usage.cost_usd must be a finite number or null")
    if t == "error":
        out["class"] = LEGACY_CLASSES.get(out["class"], out["class"]) if isinstance(out["class"], str) else out["class"]
        if out["class"] not in ERROR_CLASSES:
            raise ValueError("error class must be one of %s" % "|".join(ERROR_CLASSES))
    if t == "session.finished" and out["status"] not in FINISH_STATUSES:
        raise ValueError("finish status must be one of %s" % "|".join(FINISH_STATUSES))
    return out


# Fallback ONLY: an adapter error event that carries no class at all is classified from its message. An explicit
# class is always taken as given (and an invalid one is rejected, never re-derived). No match -> "unknown".
_MESSAGE_CLASSES = (
    ("rate_limit", re.compile(r"rate[ _-]?limit|too many requests|\b429\b", re.I)),
    ("quota", re.compile(r"\bquota\b|usage limit|insufficient[ _]credit|billing", re.I)),
    ("auth", re.compile(r"unauthori[sz]ed|\b40[13]\b|not logged in|invalid (api )?key|authenticat", re.I)),
    ("timeout", re.compile(r"timed? ?out", re.I)),
    ("unavailable", re.compile(r"overloaded|\b50[234]\b|unavailable|connection (refused|reset)", re.I)),
)


def classify_message(message):
    text = message if isinstance(message, str) else ""
    for cls, rx in _MESSAGE_CLASSES:
        if rx.search(text):
            return cls
    return "unknown"


# ---- secret redaction (events.jsonl and raw.jsonl) ----
MARK = "[REDACTED]"
_KEYS = (r"api[_-]?key|apikey|x-api-key|secret|client[_-]?secret|password|passwd|private[_-]?key|"
         r"(?:access|refresh|id|auth|session|bearer|api)[_-]?token|token")
_VAL = r"[^\s\"'\\,}&;]"  # a value ends at whitespace, quote, backslash (JSON escape), comma, brace, & or ;
_PATTERNS = (
    re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.I),
    re.compile(r"(?i)(authorization\\?[\"']?\s*[:=]\s*\\?[\"']?)(?!\[REDACTED\])(?:(?:bearer|basic|token)\s+)?" + _VAL + r"+"),
    re.compile(r"(?i)((?:%s)\\?[\"']?\s*[:=]\s*\\?[\"']?)(?!\[REDACTED\])(?!\d+(?!\w))%s{6,}" % (_KEYS, _VAL)),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bglpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b|\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
)
MIN_SECRET = 8  # configured literal secrets shorter than this are ignored (too likely to mangle ordinary text)


class Redactor:
    """Masks secrets in text before it is journaled: key-shaped tokens, Authorization/Bearer values, key=value
    pairs for credential-ish names, and the literal credential values supplied by the supervisor (from the host
    config dir and the API env), in plain and JSON-escaped form."""

    def __init__(self, secrets=()):
        lits = set()
        for s in secrets:
            if isinstance(s, str) and len(s) >= MIN_SECRET:
                lits.add(s)
                esc = json.dumps(s)[1:-1]
                if esc != s:
                    lits.add(esc)
        self.literals = sorted(lits, key=len, reverse=True)

    def text(self, s):
        for lit in self.literals:
            s = s.replace(lit, MARK)
        for i, rx in enumerate(_PATTERNS):
            if i == 0:
                s = rx.sub(lambda m: m.group(1) + " " + MARK, s)
            elif i in (1, 2):
                s = rx.sub(lambda m: m.group(1) + MARK, s)
            else:
                s = rx.sub(MARK, s)
        return s

    def value(self, v):
        """Redact every string inside a JSON-like value (dict keys of credential-ish names redact their value)."""
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, list):
            return [self.value(x) for x in v]
        if isinstance(v, dict):
            return {k: (MARK if isinstance(x, str) and isinstance(k, str) and _KEY_ONLY.fullmatch(k) and len(x) >= 6
                        else self.value(x)) for k, x in v.items()}
        return v


_KEY_ONLY = re.compile(r"(?i)authorization|%s" % _KEYS)
DEFAULT_REDACTOR = Redactor()


def read_events(path, after=0):
    out = []
    try:
        with open(path, "rb") as f:
            for line in f.read().splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue  # torn or foreign line
                if isinstance(ev, dict) and isinstance(ev.get("seq"), int) and ev["seq"] > after:
                    out.append(ev)
    except FileNotFoundError:
        pass
    return out


class EventWriter:
    """Append-only journal. seq continues from existing content, so crashed sessions can be finished."""

    def __init__(self, path, redactor=None):
        self.redactor = redactor or DEFAULT_REDACTOR
        evs = read_events(path)
        self.seq = evs[-1]["seq"] if evs else 0
        self.lock = threading.Lock()
        self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:  # a writer killed mid-line leaves a torn tail: end it so our first event is not glued onto it
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        os.write(self.fd, b"\n")
        except OSError:
            pass

    def write(self, ev):
        ev = self.redactor.value(normalize(ev))
        with self.lock:
            self.seq += 1
            line = json.dumps(dict({"seq": self.seq, "ts": now()}, **ev), separators=(",", ":"))
            data = memoryview((line + "\n").encode("utf-8"))
            while data:
                n = os.write(self.fd, data)
                if n <= 0:
                    raise OSError("short write to event journal")
                data = data[n:]
            return self.seq

    def close(self):
        os.close(self.fd)
