"""Pi adapter: `pi --mode rpc` (JSONL over stdin/stdout, LF framed).

Transport: the prompt is an RPC `prompt` command written to stdin (never argv). `agent_settled` is the terminal
event (`agent_end` can still be followed by retries, compaction or queued work). Closing stdin is Pi's orderly
shutdown, so drive() does that once the run settled.

Flags were checked against `pi --help` 1.7.0 (every flag below exists there). Protocol shapes come from the
installed docs (docs/rpc.md, rpc-commands.md, json.md, rpc-extension-ui.md); NO live model session was run, so
the fixtures under tests/fixtures/pi are all synthetic.

Cancellation is in-band: the RPC `abort` command. The core escalates to SIGTERM/SIGKILL on the harness process
group after its grace period. Pi's checked help text has no permission-bypass flag. The adapter rejects a
bypass binding.

Extensions, MCP, skills, prompt templates, context files and project-local config are all disabled, so an
`extension_ui_request` dialog should never appear; if one does it is answered `cancelled` (fail closed).
"""
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

from . import base
from .. import events
from ..policy import Blocked

BINARY = "pi"
MIN_VERSION = None  # no lower bound is verified: flags were only checked against 1.7.0, so none is enforced
MAX_COUNT = 2 ** 63 - 1  # largest token counter accepted from a provider record (SQLite/JSON safe)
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



def _vocab(preferred, legacy):
    """Error class name from the core vocabulary: `preferred` when the core knows it, else its legacy name."""
    return preferred if preferred in events.ERROR_CLASSES else legacy


UNKNOWN = _vocab("unknown", "other")
POLICY_VIOLATION = _vocab("policy_violation", "policy")

TEXT_PATTERNS = (
    ("auth", re.compile(r"no api key|api key|unauthori[sz]ed|authentication|\b40[13]\b|oauth|not logged in|/login", re.I)),
    ("quota", re.compile(r"usage limit|quota|billing|credit balance|insufficient|payment", re.I)),
    ("rate_limit", re.compile(r"rate.?limit|too many requests|\b429\b", re.I)),
    ("unavailable", re.compile(r"overloaded|\b52[0-9]\b|\b50[0234]\b|service unavailable|econn|fetch failed|network|terminated", re.I)),
)


def classify(text):
    """Pi reports provider failures only as free text (`errorMessage`), so text is the sole signal here; anything
    unrecognised is `unknown`. The result is always a core class."""
    for cls, rx in TEXT_PATTERNS:
        if text and rx.search(text):
            return cls
    return UNKNOWN


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _vtuple(v):
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def version_gate(version):
    """Probe fields for MIN_VERSION (see claude.base_version_gate); with no minimum every version is usable."""
    if MIN_VERSION is None:
        return {"usable": True}
    cur, need = _vtuple(version), _vtuple(MIN_VERSION)
    if cur is None:
        return {"usable": False, "class": "unsupported",
                "reason": "pi version could not be determined (need >= %s)" % MIN_VERSION}
    if cur < need:
        return {"usable": False, "class": "unsupported",
                "reason": "pi %s is older than the required minimum %s" % (version, MIN_VERSION)}
    return {"usable": True}


def _iso(epoch):
    """UTC timestamp, or None for anything gmtime cannot represent (inf, nan, huge, negative, non-number)."""
    if not _is_num(epoch):
        return None
    try:
        if not math.isfinite(epoch) or epoch < 0:
            return None
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):
        return None


def _iso_after(delay_ms):
    if not _is_num(delay_ms):
        return None
    try:
        return _iso(time.time() + delay_ms / 1000.0)
    except (OverflowError, ValueError):
        return None


def _cost(v):
    """Non-negative finite float cost from a provider record, or None for anything unusable (bool, str, nan/inf,
    negative, or an int too large for a float: math.isfinite() raises OverflowError on those)."""
    if not _is_num(v):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) and f >= 0 else None
    except (OverflowError, ValueError):
        return None


def _count(usage, key, bad):
    """Non-negative int token counter. Absent -> 0; invalid (bool, str, nan/inf, negative, beyond int64) -> 0 and
    the key is appended to `bad` so the caller can report it."""
    v = usage.get(key)
    if v is None:
        return 0
    if _is_num(v):
        try:
            if isinstance(v, float) and not math.isfinite(v):
                raise OverflowError
            if 0 <= v <= MAX_COUNT:
                return int(v)
        except (OverflowError, ValueError):
            pass
    bad.append(key)
    return 0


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
        # resume opens the host session with --session. It is not task reconcile. bypass_supported is false:
        # `pi --help` 1.7.0 has no permission-bypass flag, and none is invented.
        # steer: the RPC `steer` command is wired; the core has no caller for it yet.
        return {"resume": True, "steer": True, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": MIN_VERSION, "bypass_supported": False}

    def credential_spec(self):
        # auth.json only. models.json (custom providers) and settings.json are NOT copied: models.json may hold
        # keys, so custom-provider setups need an explicit core/config decision.
        return base.CredSpec("PI_CODING_AGENT_DIR", "~/.pi/agent", ("auth.json",), ())

    def harness_effort_map(self):
        return {e: e for e in EFFORTS}

    def tool_restriction(self, access, permissions="role"):
        return "enforced"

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
        out.update(version_gate(out["version"]))
        return out

    # ---- argv / env ---------------------------------------------------------------------------------------
    def argv_env(self, spec):
        if spec.permissions == "bypass":
            raise Blocked("adapter pi does not support permission bypass")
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
            if spec.resume_id.endswith(".jsonl"):
                raise Blocked("pi: expected a native session id, got a file path")
            argv += ["--session", spec.resume_id]  # opens an existing session (--session-id would silently create)
        else:
            argv += ["--session-id", self.new_session_uuid(spec)]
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
        prompt = {"id": PROMPT_ID, "type": "prompt", "message": spec.prompt}
        if not spec.resume_id and not self._send(proc, prompt):
            return None
        if not self._send(proc, {"id": STATE_ID, "type": "get_state"}):
            return None
        awaiting_resume = bool(spec.resume_id)
        st = {"native": None, "want": want, "started": False, "last": None, "text": None, "err_emitted": False,
              "tools": {}, "usage": [0, 0, 0, 0.0], "saw_usage": False, "usage_err": False, "result": None}
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            emit.raw(line)
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):  # RecursionError: absurdly nested JSON
                continue
            if not isinstance(msg, dict):
                continue
            if awaiting_resume:
                if msg.get("type") != "response" or msg.get("id") != STATE_ID:
                    continue
                data = msg.get("data")
                if not msg.get("success") or not isinstance(data, dict) or data.get("sessionId") != want:
                    emit({"type": "error", "class": POLICY_VIOLATION,
                          "message": "pi did not open the requested session id"})
                    self.fail(st)
                    break
                if cancel_event.is_set() or not self._send(proc, prompt):
                    break
                awaiting_resume = False
            try:
                self.handle(proc, msg, emit, st, cancel_event)
            except (ArithmeticError, RecursionError):  # numeric garbage that slipped past the field parsers
                emit({"type": "error", "class": UNKNOWN, "message": "malformed numeric value in a provider record",
                      "retry_at": None})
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
                  "retry_at": _iso_after(delay)})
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
            bad = []
            cost = u.get("cost")
            total = cost.get("total") if isinstance(cost, dict) else None
            if total is not None:
                total = _cost(total)
                if total is None:
                    bad.append("cost.total")
            st["usage"][0] = min(st["usage"][0] + _count(u, "input", bad), MAX_COUNT)
            st["usage"][1] = min(st["usage"][1] + _count(u, "output", bad), MAX_COUNT)
            st["usage"][2] = min(st["usage"][2] + _count(u, "cacheRead", bad) + _count(u, "cacheWrite", bad), MAX_COUNT)
            if total is not None:
                new = st["usage"][3] + total
                if math.isfinite(new):
                    st["usage"][3] = new
                else:
                    bad.append("cost.total")
            if bad and not st["usage_err"]:
                st["usage_err"] = True  # once per session, not per message
                emit({"type": "error", "class": UNKNOWN, "retry_at": None,
                      "message": "malformed usage field(s) ignored: %s" % ", ".join(bad)})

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
