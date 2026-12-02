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

    def tool_restriction(self, access):
        """'enforced' | 'advisory' | 'none': whether the harness itself restricts tools for this access."""
        return "none"

    def readonly_paths(self):
        """Extra paths an adapter wants noted. Host execution does not re-mount them."""
        return []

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
