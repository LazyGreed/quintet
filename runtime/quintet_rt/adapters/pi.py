"""Pi adapter: `pi --mode rpc` (JSONL over stdin/stdout, LF framed).

Transport: the prompt is an RPC `prompt` command written to stdin (never argv). `agent_settled` is the terminal
event (`agent_end` can still be followed by retries, compaction or queued work). Closing stdin is Pi's orderly
shutdown, so drive() does that once the run settled.

Flags were checked against `pi --help` 1.7.0 (every flag below exists there). Protocol shapes come from the
installed docs (docs/rpc.md, rpc-commands.md, json.md, rpc-extension-ui.md); NO live model session was run, so
the fixtures under tests/fixtures/pi are all synthetic.

Cancellation is in-band: the RPC `abort` command. Signals sent to the supervisor's child pid would hit bwrap, not
pi; the core escalates to SIGTERM/SIGKILL on the process group after its grace period.

Extensions, MCP, skills, prompt templates, context files and project-local config are all disabled, so an
`extension_ui_request` dialog should never appear; if one does it is answered `cancelled` (fail closed).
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

BINARY = "pi"
READ_TOOLS = ("read", "grep", "find", "ls")
WRITE_TOOLS = READ_TOOLS + ("edit", "write", "bash")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Every flag exists in `pi --help` 1.7.0. Order is irrelevant; none takes a value.
LOCKDOWN_FLAGS = ("--no-extensions", "--no-mcp", "--no-skills", "--no-prompt-templates", "--no-context-files",
                  "--no-approve", "--offline")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@*+-]{0,127}")
EXIT_WAIT = 10.0
VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?)")
SESSION_NS = uuid.UUID("0b5a1f0e-93d6-4a8f-b2c1-7a6f4e0d9c52")
PROMPT_ID, STATE_ID = "qrt-prompt", "qrt-state"
DIALOG_METHODS = ("select", "confirm", "input", "editor")

TEXT_PATTERNS = (
    ("auth", re.compile(r"no api key|api key|unauthori[sz]ed|authentication|\b40[13]\b|oauth|not logged in|/login", re.I)),
    ("quota", re.compile(r"usage limit|quota|billing|credit balance|insufficient|payment", re.I)),
    ("rate_limit", re.compile(r"rate.?limit|too many requests|\b429\b", re.I)),
    ("unavailable", re.compile(r"overloaded|\b52[0-9]\b|\b50[0234]\b|service unavailable|econn|fetch failed|network|terminated", re.I)),
)


def classify(text):
    for cls, rx in TEXT_PATTERNS:
        if text and rx.search(text):
            return cls
    return "other"


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def assistant_text(message):
    content = (message or {}).get("content")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or []
                   if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


class Adapter(base.Adapter):
    name = "pi"

    def __init__(self, name=None):
        base.Adapter.__init__(self, name)
        self._wlock = threading.Lock()

    # ---- static description -------------------------------------------------------------------------------
    def capabilities(self):
        # resume: argv support exists (`--session <native id>`), but the core's per-run scratch home does not
        # carry Pi's session files forward, so it is not advertised. steer: the RPC `steer` command is wired in
        # steer(); the core has no caller for it yet.
        return {"resume": False, "steer": True, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": None}

    def credential_spec(self):
        # auth.json only. models.json (custom providers) and settings.json are NOT copied: models.json may hold
        # keys, so custom-provider setups need an explicit core/config decision.
        return base.CredSpec("PI_CODING_AGENT_DIR", "~/.pi/agent", ("auth.json",), ())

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
                               stderr=subprocess.PIPE, timeout=15, universal_newlines=True,
                               env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
                                    "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"})
            m = VERSION_RE.search((r.stdout or "") + " " + (r.stderr or ""))
            out["version"] = m.group(1) if m else None
        except (OSError, subprocess.SubprocessError):
            pass
        cfg = os.path.expanduser(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent")
        try:
            out["auth"] = "ok" if os.path.getsize(os.path.join(cfg, "auth.json")) > 2 else "missing"
        except OSError:
            out["auth"] = "missing"
        return out

    # ---- argv / env ---------------------------------------------------------------------------------------
    def argv_env(self, spec):
        if spec.effort is not None and spec.effort not in self.harness_effort_map():
            raise ValueError("pi: unsupported effort %r" % (spec.effort,))
        if spec.model is not None and not MODEL_RE.fullmatch(spec.model):
            raise ValueError("pi: unsafe model pattern %r" % (spec.model,))
        argv = [BINARY, "--mode", "rpc"] + list(LOCKDOWN_FLAGS) + ["--tools", ",".join(self.tools_for(spec.access))]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.effort:
            argv += ["--thinking", self.harness_effort_map()[spec.effort]]
        if spec.resume_id:
            if not events.valid_native_id(spec.resume_id):
                raise ValueError("pi: malformed native session id %r" % (spec.resume_id,))
            argv += ["--session", spec.resume_id]  # opens an existing session (--session-id would silently create)
        else:
            argv += ["--session-id", self.new_session_uuid(spec)]
        # PI_CODING_AGENT_DIR comes from policy.clean_env (the credential dir var). Both vars are documented
        # in docs/environment-variables.md.
        return argv, {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}

    @staticmethod
    def new_session_uuid(spec):
        if spec.session_id:
            return str(uuid.uuid5(SESSION_NS, spec.session_id))
        return str(uuid.uuid4())

    # ---- stdin writer -------------------------------------------------------------------------------------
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
        self._send(proc, {"id": "qrt-abort", "type": "abort"})

    def steer(self, proc, text):
        """Queue a steering message for the running agent (RPC `steer`). Not reachable from the core yet."""
        return self._send(proc, {"id": "qrt-steer-%d" % int(time.time() * 1000), "type": "steer", "message": text})

    # ---- event stream -------------------------------------------------------------------------------------
    def drive(self, proc, spec, emit, cancel_event):
        if cancel_event.is_set():
            self._close_stdin(proc)
            return None
        want = spec.resume_id or self.new_session_uuid(spec)
        if not (self._send(proc, {"id": PROMPT_ID, "type": "prompt", "message": spec.prompt})
                and self._send(proc, {"id": STATE_ID, "type": "get_state"})):
            return None
        st = {"native": None, "want": want, "started": False, "last": None, "text": None, "err_emitted": False,
              "tools": {}, "usage": [0, 0, 0, 0.0], "saw_usage": False, "result": None}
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
                self.handle(proc, msg, emit, st, cancel_event)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if st["result"] is not None:
                break
        self._close_stdin(proc)
        try:
            proc.wait(EXIT_WAIT)
        except subprocess.TimeoutExpired:
            pass
        return st["result"]

    def start(self, emit, st, native):
        if not st["started"]:
            st["started"] = True
            st["native"] = native if events.valid_native_id(native) else None
            emit({"type": "session.started", "harness": self.name, "native_session_id": st["native"]})

    def fail(self, st, text=None):
        st["result"] = {"status": "failed", "result_text": text, "native_session_id": st["native"]}

    def error_once(self, emit, st, message, retry_at=None):
        if not st["err_emitted"]:
            st["err_emitted"] = True
            emit({"type": "error", "class": classify(message), "message": (message or "error")[:2000], "retry_at": retry_at})

    def handle(self, proc, msg, emit, st, cancel_event):
        t = msg.get("type")
        if t == "response":
            self.response(msg, emit, st)
            return
        if t != "extension_ui_request":
            self.start(emit, st, st["want"])  # state response normally got here first; never emit events before it
        if t == "agent_start":
            st["err_emitted"] = False
            if cancel_event.is_set():
                self.cancel(proc)  # an abort sent before the run began was a no-op
        elif t == "message_end":
            self.message_end(msg.get("message") or {}, emit, st)
        elif t == "tool_execution_start":
            name = str(msg.get("toolName") or "tool")
            if isinstance(msg.get("toolCallId"), str):
                st["tools"][msg["toolCallId"]] = name
            emit({"type": "tool", "name": name, "status": "started"})
        elif t == "tool_execution_end":
            name = str(msg.get("toolName") or st["tools"].get(msg.get("toolCallId")) or "tool")
            emit({"type": "tool", "name": name, "status": "error" if msg.get("isError") else "ok"})
        elif t == "auto_retry_start":
            delay = msg.get("delayMs")
            emit({"type": "error", "class": classify(str(msg.get("errorMessage") or "")),
                  "message": "auto retry %s/%s: %s" % (msg.get("attempt"), msg.get("maxAttempts"), msg.get("errorMessage")),
                  "retry_at": _iso(time.time() + delay / 1000.0) if isinstance(delay, (int, float)) and not isinstance(delay, bool) else None})
        elif t == "auto_retry_end":
            if msg.get("success") is False:
                self.error_once(emit, st, str(msg.get("finalError") or "retries exhausted"))
        elif t == "agent_end":
            if not msg.get("willRetry"):
                self.final_error(emit, st)
        elif t == "agent_settled":
            self.settled(msg, emit, st)
        elif t == "extension_ui_request":
            self.ui_request(proc, msg, emit)
        # turn_*, queue_update, message_start/update, compaction_*, extension_error ... are raw-only

    def response(self, msg, emit, st):
        cid = msg.get("id")
        if cid == STATE_ID and msg.get("success"):
            sid = (msg.get("data") or {}).get("sessionId")
            self.start(emit, st, sid if events.valid_native_id(sid) else st["want"])
        elif cid == PROMPT_ID:
            if not msg.get("success"):
                self.start(emit, st, st["want"])
                self.error_once(emit, st, str(msg.get("error") or "prompt rejected"))
                self.fail(st)
            elif (msg.get("data") or {}).get("disposition") == "handled":
                # An extension/input handler consumed the prompt: no run will start, nothing to wait for.
                self.start(emit, st, st["want"])
                self.error_once(emit, st, "prompt was handled without starting a run")
                self.fail(st)

    def message_end(self, message, emit, st):
        if message.get("role") != "assistant":
            return
        text = assistant_text(message)
        if text:
            emit({"type": "text", "text": text})
        st["last"], st["text"] = message, text or None
        u = message.get("usage")
        if isinstance(u, dict):
            st["saw_usage"] = True
            cost = u.get("cost")
            st["usage"][0] += _int(u.get("input"))
            st["usage"][1] += _int(u.get("output"))
            st["usage"][2] += _int(u.get("cacheRead")) + _int(u.get("cacheWrite"))
            st["usage"][3] += _num(cost.get("total")) if isinstance(cost, dict) else 0.0

    def final_error(self, emit, st):
        last = st["last"] or {}
        if last.get("stopReason") == "error":
            self.error_once(emit, st, str(last.get("errorMessage") or "provider error"))

    def settled(self, msg, emit, st):
        self.final_error(emit, st)
        if st["saw_usage"]:
            i, o, c, cost = st["usage"]
            emit({"type": "usage", "input": i, "output": o, "cache": c, "cost_usd": cost})
        stop = (st["last"] or {}).get("stopReason")
        ok = not msg.get("aborted") and stop not in ("error", "aborted") and st["last"] is not None
        st["result"] = {"status": "completed" if ok else "failed", "result_text": st["text"],
                        "native_session_id": st["native"]}

    def ui_request(self, proc, msg, emit):
        method, rid = msg.get("method"), msg.get("id")
        if method in DIALOG_METHODS and isinstance(rid, str):
            self._send(proc, {"type": "extension_ui_response", "id": rid, "cancelled": True})
            emit({"type": "tool", "name": "extension_ui:%s" % method, "status": "cancelled"})
