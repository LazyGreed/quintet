"""Claude Code adapter: `claude -p --input-format stream-json --output-format stream-json --verbose`.

Transport: the prompt is one stream-json user message written to stdin (never argv). Claude does not exit
after its `result` event while stdin stays open, so drive() closes stdin once the result arrived.

Hardening (flags verified against `claude --help` 2.1.332 and observed with a hook / MCP server planted in the
project dir): the role's built-in tools are an allowlist (`--tools`), `Agent` is denied, `dontAsk` plus
`--permission-prompts none` turns every would-be prompt into a denial (no human is attached), and
`--setting-sources user --strict-mcp-config --disable-slash-commands` stop project hooks, project MCP servers
and project commands from running under `-p`. No bypass or skip-permission flag is ever passed.

Cancellation is in-band: a stream-json `control_request` `interrupt`. Signals sent to the supervisor's child pid
would hit bwrap, not claude, so they cannot be used for a graceful stop; the core escalates to SIGTERM/SIGKILL
on the process group after its grace period.

Synthetic vs recorded: tests/fixtures/claude/auth_failure.real.jsonl was recorded from the real binary (no model
call: logged-out config dir). Everything else under tests/fixtures/claude is hand-written from the documented
SDK message types.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

from . import base
from .. import events

BINARY = "claude"
MIN_VERSION = "2.1.259"  # first version with --permission-prompts
READ_TOOLS = ("Read", "Grep", "Glob")
WRITE_TOOLS = READ_TOOLS + ("Edit", "Write", "Bash")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]@+-]{0,127}")
EXIT_WAIT = 10.0  # seconds to let claude exit after the result and stdin EOF
VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?)")
SESSION_NS = uuid.UUID("5e1d4c1c-6b0e-4a54-9a0c-0f8f3b7a2c11")

# SDKAssistantMessageError values (docs) -> normalized error classes.
ERROR_FIELD_CLASS = {
    "authentication_failed": "auth", "oauth_org_not_allowed": "auth", "cloud_credential_error": "auth",
    "account_on_hold": "quota", "billing_error": "quota",
    "rate_limit": "rate_limit",
    "overloaded": "unavailable", "server_error": "unavailable",
    "model_not_found": "unsupported",
    "invalid_request": "other", "max_output_tokens": "other", "unknown": "other",
}
TEXT_PATTERNS = (
    ("auth", re.compile(r"not logged in|/login|invalid api key|authentication|unauthori[sz]ed|oauth", re.I)),
    ("quota", re.compile(r"usage limit|quota|billing|credit balance|payment", re.I)),
    ("rate_limit", re.compile(r"rate.?limit|too many requests|\b429\b", re.I)),
    ("unavailable", re.compile(r"overloaded|\b52[0-9]\b|\b50[0234]\b|service unavailable|econn|network", re.I)),
)


def classify(error_field=None, status=None, text=None):
    """Error class from (assistant `error` field, HTTP status, message text), most specific source first."""
    if error_field in ERROR_FIELD_CLASS:
        return ERROR_FIELD_CLASS[error_field]
    if isinstance(status, int) and not isinstance(status, bool):
        if status in (401, 403):
            return "auth"
        if status == 402:
            return "quota"
        if status == 429:
            return "rate_limit"
        if status >= 500:
            return "unavailable"
    for cls, rx in TEXT_PATTERNS:
        if text and rx.search(text):
            return cls
    return "other"


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def user_message(text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


class Adapter(base.Adapter):
    name = "claude"

    def __init__(self, name=None):
        base.Adapter.__init__(self, name)
        self._wlock = threading.Lock()

    # ---- static description -------------------------------------------------------------------------------
    def capabilities(self):
        # resume: the argv path exists (--resume <native id>) but the core gives every run a fresh scratch
        # home that only carries credential files back, so Claude's transcript is gone by the next run.
        # Advertising it would turn into a runtime "no conversation found". Flip once the core persists it.
        return {"resume": False, "steer": False, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": MIN_VERSION}

    def credential_spec(self):
        # ANTHROPIC_API_KEY is deliberately not listed: the core has no user-config surface that opts a key in.
        return base.CredSpec("CLAUDE_CONFIG_DIR", "~/.claude", (".credentials.json",), ())

    def harness_effort_map(self):
        return {e: e for e in EFFORTS}

    def tool_restriction(self, access):
        return "enforced"

    def readonly_paths(self):
        return []

    def tools_for(self, access):
        return WRITE_TOOLS if access == "write" else READ_TOOLS

    # ---- passive probe ------------------------------------------------------------------------------------
    def probe(self):
        path = shutil.which(BINARY)
        out = {"binary": path, "version": None, "auth": "unknown"}
        if not path:
            return out
        try:
            r = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=15, universal_newlines=True,
                               env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")})
            m = VERSION_RE.search(r.stdout or "")
            out["version"] = m.group(1) if m else None
        except (OSError, subprocess.SubprocessError):
            pass
        cfg = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
        try:
            out["auth"] = "ok" if os.path.getsize(os.path.join(cfg, ".credentials.json")) > 0 else "missing"
        except OSError:
            out["auth"] = "missing"
        return out

    # ---- argv / env ---------------------------------------------------------------------------------------
    def argv_env(self, spec):
        if spec.effort is not None and spec.effort not in self.harness_effort_map():
            raise ValueError("claude: unsupported effort %r" % (spec.effort,))
        if spec.model is not None and not MODEL_RE.fullmatch(spec.model):
            raise ValueError("claude: unsafe model name %r" % (spec.model,))
        tools = ",".join(self.tools_for(spec.access))
        argv = [BINARY, "-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                "--tools", tools, "--allowedTools", tools, "--disallowedTools", "Agent",
                "--permission-mode", "dontAsk", "--permission-prompts", "none",
                "--setting-sources", "user", "--strict-mcp-config", "--disable-slash-commands"]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.effort:
            argv += ["--effort", self.harness_effort_map()[spec.effort]]
        if spec.resume_id:
            if not events.valid_native_id(spec.resume_id):
                raise ValueError("claude: malformed native session id %r" % (spec.resume_id,))
            argv += ["--resume", spec.resume_id]
        else:
            argv += ["--session-id", self.new_session_uuid(spec)]
        return argv, {}

    @staticmethod
    def new_session_uuid(spec):
        # --session-id must be a UUID; derive it from the runtime session id so it is stable per session.
        if spec.session_id:
            return str(uuid.uuid5(SESSION_NS, spec.session_id))
        return str(uuid.uuid4())

    # ---- stdin writer (drive thread and cancel() thread share it) -----------------------------------------
    def _send(self, proc, obj):
        data = json.dumps(obj, separators=(",", ":")) + "\n"
        with self._wlock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def _close_stdin(self, proc):
        with self._wlock:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    def cancel(self, proc):
        self._send(proc, {"type": "control_request", "request_id": "qrt-interrupt-%d" % int(time.time() * 1000),
                          "request": {"subtype": "interrupt"}})

    # ---- event stream -------------------------------------------------------------------------------------
    def drive(self, proc, spec, emit, cancel_event):
        if cancel_event.is_set():
            self._close_stdin(proc)
            return None
        if not self._send(proc, user_message(spec.prompt)):
            return None
        st = {"native": None, "started": False, "tools": {}, "err": None, "result": None}
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            emit.raw(line)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            try:
                self.handle(proc, msg, emit, st)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue  # a malformed provider record must not kill the session
            if st["result"] is not None:
                break
        self._close_stdin(proc)
        try:
            proc.wait(EXIT_WAIT)
        except subprocess.TimeoutExpired:
            pass  # the supervisor sweeps the process group; the verdict is the result event, not the exit
        return st["result"]

    def handle(self, proc, msg, emit, st):
        t, sub = msg.get("type"), msg.get("subtype")
        if t == "system" and sub == "init":
            sid = msg.get("session_id")
            if events.valid_native_id(sid) and not st["started"]:
                st["started"], st["native"] = True, sid
                emit({"type": "session.started", "harness": self.name, "native_session_id": sid})
        elif t == "system" and sub == "api_retry":
            self.retry_notice(msg, emit)
        elif t == "assistant":
            self.assistant(msg, emit, st)
        elif t == "user":
            self.tool_results(msg, emit, st)
        elif t == "rate_limit_event":
            info = msg.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                reset = info.get("resetsAt")
                emit({"type": "error", "class": "rate_limit", "message": "rate limit reached",
                      "retry_at": _iso(reset) if isinstance(reset, (int, float)) and not isinstance(reset, bool) else None})
        elif t == "control_request":
            self.deny_permission(proc, msg, emit)
        elif t == "result":
            self.result(msg, emit, st)
        # everything else (control_response, stream_event, unknown) is raw-only

    def retry_notice(self, msg, emit):
        delay = msg.get("retry_delay_ms")
        retry_at = _iso(time.time() + delay / 1000.0) if isinstance(delay, (int, float)) and not isinstance(delay, bool) else None
        status = msg.get("error_status")
        emit({"type": "error", "class": classify(msg.get("error"), status if isinstance(status, int) else None, None),
              "message": "api retry %s/%s" % (msg.get("attempt"), msg.get("max_retries")), "retry_at": retry_at})

    def assistant(self, msg, emit, st):
        body = msg.get("message") or {}
        blocks = body.get("content")
        texts = []
        for b in blocks if isinstance(blocks, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"]:
                texts.append(b["text"])
                emit({"type": "text", "text": b["text"]})
            elif b.get("type") == "tool_use":
                name = str(b.get("name") or "tool")
                if isinstance(b.get("id"), str):
                    st["tools"][b["id"]] = name
                emit({"type": "tool", "name": name, "status": "started"})
        err = msg.get("error")
        if isinstance(err, str) and err and st["err"] is None:
            st["err"] = err
            emit({"type": "error", "class": classify(err, None, "\n".join(texts)),
                  "message": ("\n".join(texts) or err)[:2000], "retry_at": None})

    def tool_results(self, msg, emit, st):
        content = (msg.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                name = st["tools"].get(b.get("tool_use_id"), "tool")
                emit({"type": "tool", "name": name, "status": "error" if b.get("is_error") else "ok"})

    def deny_permission(self, proc, msg, emit):
        """With --permission-prompts none claude should never ask; if it does, fail closed. The response shape is
        taken from the SDK docs and unverified against a live prompt."""
        req = msg.get("request") or {}
        if req.get("subtype") != "can_use_tool" or not isinstance(msg.get("request_id"), str):
            return
        self._send(proc, {"type": "control_response", "response": {
            "subtype": "success", "request_id": msg["request_id"],
            "response": {"behavior": "deny", "message": "denied by quintet runtime policy"}}})
        emit({"type": "tool", "name": str(req.get("tool_name") or "tool"), "status": "denied"})

    def result(self, msg, emit, st):
        usage = msg.get("usage")
        if isinstance(usage, dict):
            cost = msg.get("total_cost_usd")
            emit({"type": "usage", "input": _int(usage.get("input_tokens")), "output": _int(usage.get("output_tokens")),
                  "cache": _int(usage.get("cache_read_input_tokens")) + _int(usage.get("cache_creation_input_tokens")),
                  "cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None})
        text = msg.get("result") if isinstance(msg.get("result"), str) else None
        # subtype can be "success" while is_error is true (observed for a logged-out config): is_error decides.
        failed = bool(msg.get("is_error")) or msg.get("subtype") not in (None, "success")
        if failed and st["err"] is None:
            status = msg.get("api_error_status")
            emit({"type": "error", "class": classify(None, status if isinstance(status, int) else None, text),
                  "message": (text or str(msg.get("subtype") or msg.get("terminal_reason") or "error"))[:2000],
                  "retry_at": None})
        st["result"] = {"status": "failed" if failed else "completed", "result_text": text,
                        "native_session_id": st["native"] or (msg.get("session_id") if events.valid_native_id(msg.get("session_id")) else None)}
