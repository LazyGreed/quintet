"""Antigravity (`agy`) adapter: one headless session over `--input-format stream-json --output-format stream-json`.

Flags checked against `agy --help` (agy 1.5.20): --input-format, --output-format, --model, --effort
(low|medium|high|xhigh|max), --conversation, --mode (accept-edits|auto|plan), --settings (inline JSON or a path),
--disable-slash-commands. `--dangerously-skip-permissions` is passed only when the binding's permissions is
bypass. `--sandbox` is deliberately not used: it is not an OS boundary.

Boundaries, stated honestly:
  * there is no OS sandbox. The process has the host filesystem and network. `--mode plan` and `--settings`
    permission rules remain advisory: agy documents no OS-level enforcement for them, so tool_restriction()
    reports "advisory" and never "enforced". Permission requests that agy cannot resolve are soft-denied by
    agy in print mode.
  * the write role runs `--mode accept-edits` (file edits accepted, other tool permissions soft-denied), not
    `--mode auto`, so a felix run under agy may be unable to execute commands; WRITE_MODE can be changed.

Protocol assumptions taken from the vendor documentation only (NO offline or live samples were obtained and no
model call was made, so every one of these is UNVERIFIED against the binary):
  * input line: {"event":"user","message":{"content":"<text>"}}; one turn per line; closing stdin ends the
    session and agy exits 0;
  * output lines: {"event":"init","conversation_id":...}, {"event":"step_update","step_update":{state,
    step_type,text_delta,tool_name,tool_info:{name,error}}}, {"event":"result","result":{status,response,error,
    conversation_id,usage:{input_tokens,output_tokens,cache_read_tokens}}};
  * result.status in SUCCESS|ERROR|CANCELED|INTERRUPTED|INVALID|WAITING|RUNNING. SUCCESS completes the session;
    ERROR/INVALID/CANCELED/INTERRUPTED fail it; WAITING (a request the runtime cannot answer) fails it with a
    policy error rather than hanging; RUNNING and unknown statuses are not final;
  * result.error is a string or {"type","message"}; the error class is inferred from that text, so a
    differently worded provider error becomes class "unknown";
  * credentials: the Google-account login lives in the OS keyring, which this process can reach.
    GEMINI_API_KEY is still inherited (with modelProvider "gemini") and remains usable. Without a key the
    probe reports auth "unknown" and a run will most likely end with an auth error or no result;
  * auth failures printed only to stderr leave no result event: the session is then reported as crashed (None);
  * there is no documented flag that disables agy sub-agents, MCP servers or plugins; the runtime sets
    QUINTET_WORKER=1 and the prompt header forbids delegation, both advisory. --disable-slash-commands is set;
  * SIGINT ends the turn with INTERRUPTED (documented); the process group is signalled so the agy process
    receives it.
Anything that is not a recognised JSON object line goes to emit.raw only.

Hardening: probe() enforces MIN_VERSION (1.5.20, the version the flags above were checked against); an older or
unparseable version reports usable=False, class "unsupported". Every error event carries a class from CLASSES
(auth, rate_limit, quota, unavailable, unsupported, policy_violation, unknown).
"""
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading

from . import base
from .. import events
from ..policy import Blocked

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MIN_VERSION = "1.5.20"
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]@+-]{0,127}")
CLASSES = ("auth", "rate_limit", "quota", "unavailable", "unsupported", "policy_violation", "unknown")
READ_MODE = "plan"
WRITE_MODE = "accept-edits"
# Advisory permission rules (`action(target)`; unparseable rules are ignored by agy, which is why these are not
# a boundary): never push, and for read roles no edits.
DENY_ALL = ("command(git push)",)
DENY_READ = ("edit(*)", "write(*)")


def classify_error(text):
    """Infer a runtime error class from agy's error text."""
    m = (text or "").lower()
    if re.search(r"effort|reasoning", m) and re.search(r"unsupported|not supported|invalid|unknown|not available", m):
        return "unsupported"
    if re.search(r"unauthenticated|unauthori[sz]ed|not (logged|signed) in|log ?in|sign ?in|credential|api key|\b401\b|permission_denied|\b403\b", m):
        return "auth"
    if re.search(r"quota|resource_exhausted|exhausted|billing|insufficient", m):
        return "quota"
    if re.search(r"rate.?limit|\b429\b|too many requests", m):
        return "rate_limit"
    if re.search(r"model.*(not found|unsupported|not supported|unknown)|unknown model", m):
        return "unsupported"
    if re.search(r"unavailable|overloaded|\b50[0234]\b|timed? ?out|deadline", m):
        return "unavailable"
    return "unknown"


def norm_class(cls):
    """Every emitted error carries one of CLASSES; anything else (or a legacy name) maps to a contract name."""
    cls = {"policy": "policy_violation", "other": "unknown"}.get(cls, cls)
    return cls if cls in CLASSES else "unknown"


def version_tuple(text):
    """(major, minor, patch, is_release) from text containing x.y.z[-prerelease], else None."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), not m.group(4)) if m else None


def below_minimum(version):
    """True when `version` is unparseable or older than MIN_VERSION (a prerelease sorts below its release)."""
    have = version_tuple(version)
    return have is None or have < version_tuple(MIN_VERSION)


def _error_text(err):
    if isinstance(err, dict):
        return " ".join(str(x) for x in (err.get("type"), err.get("message")) if x)
    return str(err) if err else ""


class _Session:
    def __init__(self, adapter, proc, spec, emit, cancel_event):
        self.adapter, self.proc, self.spec, self.emit, self.cancel_event = adapter, proc, spec, emit, cancel_event
        self.wlock = threading.Lock()
        self.lines = queue.Queue()
        self.native = None
        self.started = False
        self.texts = []
        self.tools = {}
        self.result = None

    def pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def start_session(self, cid):
        if cid is not None and not events.valid_native_id(cid):
            cid = None
        if cid and not self.native:
            self.native = cid
        if not self.started:
            self.started = True
            self.emit({"type": "session.started", "harness": self.adapter.name, "native_session_id": self.native})

    def send_prompt(self):
        line = json.dumps({"event": "user", "message": {"content": self.spec.prompt}}) + "\n"
        with self.wlock:
            if self.cancel_event.is_set():
                return False
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                return False
        return True

    def run(self):
        threading.Thread(target=self.pump, daemon=True).start()
        try:
            if self.cancel_event.is_set() or not self.send_prompt():
                return None
            while self.result is None:
                try:
                    line = self.lines.get(timeout=0.2)
                except queue.Empty:
                    if self.cancel_event.is_set():
                        self.shutdown()
                    continue
                if line is None:
                    return None  # stream ended without a result event
                self.line(line.rstrip("\r\n"))
            return self.result
        finally:
            self.shutdown()

    def line(self, text):
        self.emit.raw(text)
        try:
            msg = json.loads(text)
        except (ValueError, RecursionError):
            return
        if not isinstance(msg, dict):
            return
        try:
            kind = msg.get("event")
            if kind == "init":
                self.start_session(msg.get("conversation_id"))
            elif kind == "step_update" and isinstance(msg.get("step_update"), dict):
                self.step(msg["step_update"])
            elif kind == "result" and isinstance(msg.get("result"), dict):
                self.final(msg["result"])
        except (ArithmeticError, RecursionError):
            self.emit({"type": "error", "class": "unknown",
                       "message": "malformed numeric value in a provider record"})
        except (KeyError, TypeError, ValueError, AttributeError):
            return  # a malformed provider record must not kill the session
        # any other event (including a vendor event this adapter does not know) is raw-only

    def step(self, st):
        self.start_session(st.get("conversation_id"))
        kind, state = st.get("step_type"), st.get("state")
        if kind == "agent_response":
            d = st.get("text_delta")
            if isinstance(d, str) and d:
                self.texts.append(d)
                self.emit({"type": "text", "text": d})
        elif kind == "tool":
            info = st.get("tool_info") if isinstance(st.get("tool_info"), dict) else {}
            name = str(st.get("tool_name") or info.get("name") or "tool")[:200]
            idx = st.get("step_index")
            valid_idx = isinstance(idx, (int, str)) and not isinstance(idx, bool)
            if state == "DONE":
                if valid_idx:
                    self.tools.pop(idx, None)
                self.emit({"type": "tool", "name": name, "status": "error" if info.get("error") else "ok"})
            elif not valid_idx:
                self.emit({"type": "tool", "name": name, "status": "started"})
            elif idx not in self.tools:
                self.tools[idx] = name
                self.emit({"type": "tool", "name": name, "status": "started"})

    def final(self, res):
        status = res.get("status")
        self.start_session(res.get("conversation_id"))
        if status in (None, "RUNNING") or not isinstance(status, str):
            return
        u = res.get("usage")
        if isinstance(u, dict):
            self.emit({"type": "usage", "input": base.count(u, "input_tokens"),
                       "output": base.count(u, "output_tokens"),
                       "cache": base.count(u, "cache_read_tokens"), "cost_usd": None})
        resp = res.get("response")
        text = resp if isinstance(resp, str) and resp.strip() else ("".join(self.texts) if self.texts else None)
        if status == "SUCCESS":
            self.result = self.done("completed", text)
        elif status in ("CANCELED", "INTERRUPTED"):
            if not self.cancel_event.is_set():
                self.emit({"type": "error", "class": "unknown", "message": "agy ended the turn: " + status})
            self.result = self.done("failed", text)
        elif status == "WAITING":
            self.emit({"type": "error", "class": "policy_violation",
                       "message": "agy is waiting for input or a permission this runtime cannot grant"})
            self.result = self.done("failed", text)
        else:  # ERROR, INVALID, anything else final
            msg = _error_text(res.get("error")) or "agy reported status %s" % status
            self.emit({"type": "error", "class": norm_class(classify_error(msg)), "message": msg[:500]})
            self.result = self.done("failed", text)

    def done(self, status, text):
        return {"status": status, "result_text": text, "native_session_id": self.native}

    def shutdown(self):
        with self.wlock:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError, AttributeError):
                pass


class Adapter(base.Adapter):
    name = "agy"
    shutdown_grace = 5.0
    cancel_signal = signal.SIGINT  # agy reports an interrupted turn before the supervisor escalates
    # Conversations live in the host home. --conversation continues that native session. It is not task reconcile.
    RESUME_PERSISTED = True

    def __init__(self, name=None):
        base.Adapter.__init__(self, name)
        self._session = None

    def capabilities(self):
        return {"resume": self.RESUME_PERSISTED, "steer": False, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": MIN_VERSION}

    def probe(self):
        exe = shutil.which("agy")
        out = {"binary": exe, "version": None, "auth": "unknown"}
        if not exe:
            out["auth"] = "missing"
            return out
        try:
            r = subprocess.run([exe, "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               universal_newlines=True, timeout=15)
            m = re.search(r"(\d+\.\d+\.\d+\S*)", r.stdout or "")
            out["version"] = m.group(1) if m else None
        except (OSError, subprocess.SubprocessError):
            pass
        out["usable"] = not below_minimum(out["version"])
        if not out["usable"]:
            out["class"] = "unsupported"
            out["reason"] = "agy %s is older than the minimum supported %s (or its version could not be read)" % (
                out["version"] or "unknown", MIN_VERSION)
        # The Google login sits in the OS keyring and cannot be inspected passively; only an API key is checkable.
        out["auth"] = "ok" if os.environ.get("GEMINI_API_KEY") else "unknown"
        return out

    def credential_spec(self):
        # agy uses the host login or the inherited Gemini API key. It exposes no config-dir variable.
        return base.CredSpec(None, None, (), ("GEMINI_API_KEY",))

    def harness_effort_map(self):
        return {e: e for e in EFFORTS}

    def tool_restriction(self, access, permissions="role"):
        # --mode plan / permission rules are advisory; there is no enforced agy-side restriction.
        return "advisory" if permissions == "role" and access in ("read", "write") else "none"

    def settings(self, spec):
        s = {"permissions": {"deny": list(DENY_ALL) + (list(DENY_READ) if spec.access == "read" else [])}}
        if os.environ.get("GEMINI_API_KEY"):
            s["modelProvider"] = "gemini"
        return s

    def argv_env(self, spec):
        if spec.account:
            raise Blocked("adapter agy does not support account directory selection")
        if spec.access not in ("read", "write"):
            raise Blocked("agy adapter: unknown access %r" % (spec.access,))
        if spec.model is not None and not MODEL_RE.fullmatch(spec.model):
            raise Blocked("agy: unsafe model name %r" % (spec.model,))
        if spec.effort is not None and spec.effort not in self.harness_effort_map():
            raise Blocked("agy does not support effort %r" % (spec.effort,))
        if spec.resume_id is not None and not events.valid_native_id(spec.resume_id):
            raise Blocked("agy: malformed native session id")
        found = shutil.which("agy")
        if not found:
            raise Blocked("agy binary not found on PATH")
        argv = [os.path.realpath(found), "--input-format", "stream-json", "--output-format", "stream-json",
                "--mode", READ_MODE if spec.access == "read" else WRITE_MODE, "--disable-slash-commands",
                "--settings", json.dumps(self.settings(spec), separators=(",", ":"), sort_keys=True)]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.effort:
            argv += ["--effort", self.harness_effort_map()[spec.effort]]
        if spec.resume_id:
            argv += ["--conversation", spec.resume_id]
        if spec.permissions == "bypass":
            argv.append("--dangerously-skip-permissions")
        return argv, {}

    def drive(self, proc, spec, emit, cancel_event):
        self._session = _Session(self, proc, spec, emit, cancel_event)
        return self._session.run()

    def cancel(self, proc):
        s = self._session
        if s is not None:
            s.shutdown()
        else:
            base.Adapter.cancel(self, proc)
