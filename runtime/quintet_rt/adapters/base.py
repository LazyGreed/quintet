"""Adapter interface. A harness adapter speaks one harness's native headless protocol.

Contract (concrete adapters live in adapters/<harness>.py and expose `class Adapter(base.Adapter)`):
  * argv_env(spec) -> (argv, env): the prompt MUST NOT appear in argv; deliver it in drive().
    env holds only adapter extras. policy.clean_env inherits the parent environment and, when the
    binding has an account, points the harness config-dir variable at that directory.
  * drive(proc, spec, emit, cancel_event) blocks. proc.stdin/stdout are utf-8 text pipes of the
    harness. Call emit({"type": ...}) with normalized events (never session.finished) and
    emit.raw(line) for provider lines. Return {"status": "completed"|"failed", "result_text": str|None,
    "native_session_id": str|None}, or None if the harness ended without an explicit result (the
    supervisor records that as crashed). The exit code is never a verdict.
"""
from dataclasses import dataclass, field
import math
import time

MAX_COUNT = 2 ** 63 - 1  # largest token counter accepted from a provider record (SQLite/JSON safe)


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def iso(epoch):
    """UTC timestamp, or None for anything gmtime cannot represent (inf, nan, huge, negative, non-number)."""
    if not is_num(epoch):
        return None
    try:
        if not math.isfinite(epoch) or epoch < 0:
            return None
        t = time.gmtime(epoch)
        if t.tm_year > 9999:
            return None
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", t)
    except (OverflowError, OSError, ValueError):
        return None


def iso_after(delay_ms):
    if not is_num(delay_ms):
        return None
    try:
        return iso(time.time() + delay_ms / 1000.0)
    except (OverflowError, ValueError):
        return None


def cost(v):
    """Non-negative finite float cost from a provider record, or None for anything unusable (bool, str, nan/inf,
    negative, or an int too large for a float: math.isfinite() raises OverflowError on those)."""
    if not is_num(v):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) and f >= 0 else None
    except (OverflowError, ValueError):
        return None


def count(usage, key, bad=None):
    """Non-negative int token counter from a provider record. Absent -> 0; invalid (bool, str, nan/inf, negative,
    beyond int64) -> 0 and the key is appended to `bad` when provided."""
    v = usage.get(key)
    if v is None:
        return 0
    if is_num(v):
        try:
            if isinstance(v, float) and not math.isfinite(v):
                raise OverflowError
            if 0 <= v <= MAX_COUNT:
                return int(v)
        except (OverflowError, ValueError):
            pass
    if bad is not None:
        bad.append(key)
    return 0


@dataclass
class RunSpec:
    role: str
    access: str                # "write" (felix) | "read"
    cwd: str
    prompt: str
    model: str = None
    effort: str = None
    session_id: str = ""
    resume_id: str = None      # native session id to continue; not used by task resume
    permissions: str = "role"  # "role" keeps the adapter's tool policy; "bypass" is opt-in
    account: str = None        # host config directory for this binding, or None
    owned_paths: tuple = ()
    timeout: float = None


@dataclass
class CredSpec:
    env_var: str               # harness config-dir env var
    default_dir: str           # default config dir (may start with ~); None if none
    files: tuple               # credential file names read in place for redaction
    api_env: tuple = field(default_factory=tuple)  # provider API key vars whose values are redacted


class Adapter:
    name = ""

    def __init__(self, name=None):
        if name:
            self.name = name

    def capabilities(self):
        """dict: resume, steer, interrupt, usage, structured_errors (bool), min_version (str|None)."""
        raise NotImplementedError

    def probe(self):
        """Passive check, NO model call: {"binary": path|None, "version": str|None, "auth": "ok"|"missing"|"unknown"}."""
        raise NotImplementedError

    def credential_spec(self):
        raise NotImplementedError

    def harness_effort_map(self):
        """effort level -> native value. Efforts absent here are rejected (fail closed)."""
        return {}

    def tool_restriction(self, access, permissions="role"):
        """'enforced' | 'advisory' | 'none': whether the harness restricts tools for this binding."""
        return "none"

    def argv_env(self, spec):
        raise NotImplementedError

    def drive(self, proc, spec, emit, cancel_event):
        raise NotImplementedError

    def cancel(self, proc):
        """Graceful stop request; the supervisor escalates to SIGTERM/SIGKILL on the process group."""
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass
