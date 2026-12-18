"""Codex adapter: drives `codex app-server` (stdio JSON-RPC, one JSON object per line) for one session.

Protocol points checked against codex-cli 0.172.0 (installed binary, its generated JSON schemas, and a live
initialize + thread/start + thread/resume exchange that made no model call):
  * messages carry no "jsonrpc" field: requests {id, method, params}, responses {id, result} or
    {id, error:{code, message}}, notifications {method, params};
  * handshake: initialize -> `initialized` notification -> thread/start | thread/resume -> turn/start; the
    thread result echoes the sandbox type and approvalPolicy. Role-mode network access is set in turn/start's
    sandboxPolicy, since the thread request uses a legacy sandbox string that can resolve to networkAccess false;
  * server-to-client requests (command/file/permission approvals, user input, MCP elicitation, dynamic tool
    calls, token refresh) are always answered with a denial, an empty grant, or a JSON-RPC error;
  * `--strict-config` plus the `--disable` feature list below start cleanly on 0.172.0.

NOT verified (no authenticated model call was made, by design):
  * the exact notification stream of a real turn (item/started, item/completed, item/agentMessage/delta,
    thread/tokenUsage/updated, turn/completed, error) is taken from the schemas and covered by synthetic
    fixtures only;
  * whether Codex's own sandbox (bubblewrap/landlock) starts on this host. It is the harness tool policy,
    not an OS mount. Role mode asks for read-only or workspace-write with network on; a nested failure would
    surface as failed commands;
  * thread/resume uses the host CODEX_HOME (or the bound account). It continues a native thread and is not
    task reconcile. The resume code path is implemented and tested against a fake server;
  * the one-hour usage/rate-limit windows: retry_at is derived from account/rateLimits/updated resetsAt when
    a window reports 100% used, otherwise None.

Hardening (codex-cli 0.172.0, checked against the installed binary):
  * sub-agent spawning is disabled with `-c agents.enabled=false` (the binary's own deprecation text: "`[agents].enabled
    = false` disables subagent tools even when the model selects a subagent version, unless `[features].multi_agent_v2`
    is enabled"), and multi_agent / multi_agent_v2 are also `--disable`d. `--strict-config` rejects an unknown key, and
    `codex app-server --strict-config -c agents.enabled=false --print-startup-config` starts cleanly (tested);
  * check_thread() verifies the thread/start|resume reply: sandbox type, no writable root beyond the worktree (an empty or missing writableRoots is the live shape: the cwd is implicitly writable),
    approvalPolicy == "never", approvalsReviewer == "user" (`auto_review` hands approvals to a model subagent), and
    the reported cwd. permissions=bypass requests danger-full-access instead and skips the root check. Any mismatch
    fails closed with class policy_violation before the prompt is sent. Implicit /tmp and $TMPDIR write access is
    reported by codex through excludeSlashTmp/excludeTmpdirEnvVar and is not policed here;
  * probe() enforces MIN_VERSION: an older or unparseable version reports usable=False, class "unsupported";
  * every error event carries a class from CLASSES: auth, rate_limit, quota, unavailable, unsupported, sandbox,
    policy_violation, unknown.

Role mode never uses danger-full-access or an approvalPolicy other than "never". permissions=bypass is the
only path that requests danger-full-access.
Token accounting: usage events carry the per-call `last` breakdown (input = inputTokens, cache =
cachedInputTokens, output = outputTokens); repeated identical cumulative totals are skipped.
"""
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time

from . import base
from .. import events, policy
from ..policy import Blocked

EFFORTS = ("low", "medium", "high", "xhigh", "max")
SANDBOX_BY_ACCESS = {"write": "workspace-write", "read": "read-only"}
POLICY_TYPE = {"workspace-write": "workspaceWrite", "read-only": "readOnly", "danger-full-access": "dangerFullAccess"}
APPROVAL_POLICY = "never"
APPROVALS_REVIEWER = "user"
MIN_VERSION = "0.172.0"
CLASSES = ("auth", "rate_limit", "quota", "unavailable", "unsupported", "sandbox", "policy_violation", "unknown")
_LEGACY = {"policy": "policy_violation", "other": "unknown"}
# Recursive delegation, plugins, apps/connectors, hooks and computer/browser tools are switched off. `--strict-config`
# makes an unknown config key fail startup instead of being ignored, and `--disable` rejects unknown features.
DISABLED_FEATURES = ("multi_agent", "multi_agent_v2", "plugins", "apps", "hooks", "browser_use", "computer_use")
CONFIG_OVERRIDES = ('web_search="disabled"', 'approval_policy="never"', "mcp_servers={}", "agents.enabled=false")

HANDSHAKE_TIMEOUT = 60.0

# Answers to server-to-client requests. Nothing is ever approved, granted, answered, or executed.
DENIALS = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "item/tool/requestUserInput": {"answers": {}},
    "mcpServer/elicitation/request": {"action": "decline"},
    "item/tool/call": {"contentItems": [], "success": False},
    "applyPatchApproval": {"decision": "denied"},
    "execCommandApproval": {"decision": "denied"},
}

_QUOTA = ("sessionBudgetExceeded", "apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
          "organizationSpendLimitExceeded")
_UNAVAILABLE = ("serverOverloaded", "flexUnavailable", "policyCapacityUnavailable", "httpConnectionFailed",
                "responseStreamConnectionFailed", "responseStreamDisconnected", "responseTooManyFailedAttempts",
                "internalServerError")
_POLICY = ("cyberPolicy", "bioPolicy", "misalignmentPolicyViolation", "inferenceHookDenied", "tooManyDenials")
_QUIET_ITEMS = ("agentMessage", "userMessage", "reasoning", "plan", "contextCompaction")


def classify(info, message=""):
    """Map a CodexErrorInfo (string, or {name: {httpStatusCode}}) and message to a runtime error class."""
    name, status = info, None
    if isinstance(info, dict) and info:
        name = next(iter(info))
        body = info[name]
        status = body.get("httpStatusCode") if isinstance(body, dict) else None
    if isinstance(name, str):
        if name == "unauthorized":
            return "auth"
        if name in ("usageLimitExceeded", "rateLimitExceeded"):
            return "rate_limit"
        if name in _QUOTA:
            return "quota"
        if name in ("modelNotFound", "badRequest"):
            return "unsupported"
        if name == "sandboxError":
            return "sandbox"
        if name in _POLICY:
            return "policy_violation"
        if name in _UNAVAILABLE:
            if status in (401, 403):
                return "auth"
            if status == 429:
                return "rate_limit"
            return "unavailable"
    return classify_text(message)


def classify_text(message):
    m = (message or "").lower()
    if re.search(r"unauthori[sz]ed|\b401\b|not logged in|log in|login required|invalid (api key|token)|auth", m):
        return "auth"
    if re.search(r"rate.?limit|\b429\b|too many requests|usage limit", m):
        return "rate_limit"
    if re.search(r"quota|billing|insufficient", m):
        return "quota"
    return "unknown"


def norm_class(cls):
    """Every emitted error carries one of CLASSES; anything else (or a legacy name) is mapped, never passed on."""
    cls = _LEGACY.get(cls, cls)
    return cls if cls in CLASSES else "unknown"


def version_tuple(text):
    """(major, minor, patch, is_release) from text containing x.y.z[-prerelease], else None."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), not m.group(4)) if m else None


def below_minimum(version):
    """True when `version` is unparseable or older than MIN_VERSION (a prerelease sorts below its release)."""
    have = version_tuple(version)
    return have is None or have < version_tuple(MIN_VERSION)


def _same(a, b):
    if not all(isinstance(path, str) and os.path.isabs(path) for path in (a, b)):
        return False
    return os.path.realpath(a) == os.path.realpath(b)


def _iso(epoch):
    return base.iso(epoch)


class _Eof(Exception):
    pass


class _Timeout(Exception):
    pass


class _Failed(Exception):
    """An explicit failure result (already reported through emit)."""


class _Session:
    def __init__(self, adapter, proc, spec, emit, cancel_event):
        self.adapter, self.proc, self.spec, self.emit, self.cancel_event = adapter, proc, spec, emit, cancel_event
        self.wlock = threading.Lock()
        self.lines = queue.Queue()
        self.next_id = 0
        self.thread_id = None
        self.turn_id = None
        self.interrupt_sent = False
        self.done = None             # the turn object from turn/completed
        self.msgs = {}               # itemId -> accumulated agentMessage text
        self.order = []              # agentMessage item ids in arrival order
        self.phase = {}              # itemId -> phase
        self.streamed = set()
        self.err_emitted = False
        self.last_total = None
        self.reset_at = None

    # --- transport -------------------------------------------------------------------------------------------
    def start_reader(self):
        def pump():
            try:
                for line in self.proc.stdout:
                    self.lines.put(line)
            except (OSError, ValueError):
                pass
            self.lines.put(None)
        threading.Thread(target=pump, daemon=True).start()

    def _write_locked(self, obj):
        data = json.dumps(obj, separators=(",", ":")) + "\n"
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def write(self, obj):
        with self.wlock:
            return self._write_locked(obj)

    def read(self, timeout):
        """Next JSON object message (non-JSON and non-object lines go to emit.raw only)."""
        end = time.monotonic() + timeout if timeout is not None else None
        while True:
            wait = 0.2 if end is None else max(0.0, min(0.2, end - time.monotonic()))
            try:
                line = self.lines.get(timeout=wait)
            except queue.Empty:
                if end is not None and time.monotonic() >= end:
                    raise _Timeout()
                self.poll_cancel()
                continue
            if line is None:
                raise _Eof()
            text = line.rstrip("\r\n")
            self.emit.raw(text)
            try:
                msg = json.loads(text)
            except (ValueError, RecursionError):
                msg = None
            if isinstance(msg, dict):
                return msg
            if end is not None and time.monotonic() >= end:
                raise _Timeout()

    def request(self, method, params, timeout=None):
        timeout = HANDSHAKE_TIMEOUT if timeout is None else timeout  # read at call time so it can be tuned
        deadline = time.monotonic() + timeout
        self.next_id += 1
        rid = self.next_id
        if not self.write({"id": rid, "method": method, "params": params}):
            raise _Eof()
        while True:
            msg = self.read(max(0.0, deadline - time.monotonic()))
            if "method" not in msg and msg.get("id") == rid:
                if isinstance(msg.get("error"), dict):
                    e = msg["error"]
                    self.fail(classify_text(str(e.get("message"))), "%s failed: %s" % (method, e.get("message")))
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
            self.handle(msg)
            if time.monotonic() >= deadline:
                raise _Timeout()

    def fail(self, cls, message):
        self.emit({"type": "error", "class": norm_class(cls), "message": message[:500], "retry_at": self.reset_at})
        self.err_emitted = True
        raise _Failed()

    # --- cancel ----------------------------------------------------------------------------------------------
    def poll_cancel(self):
        if self.cancel_event.is_set() and self.thread_id and self.turn_id and not self.interrupt_sent:
            self.interrupt()

    def interrupt(self):
        """Safe from any thread: ask the server to interrupt the active turn."""
        with self.wlock:
            if not (self.thread_id and self.turn_id) or self.interrupt_sent:
                return False
            self.interrupt_sent = True
            return self._write_locked({"id": "qrt-interrupt", "method": "turn/interrupt",
                                       "params": {"threadId": self.thread_id, "turnId": self.turn_id}})

    # --- incoming messages -----------------------------------------------------------------------------------
    def handle(self, msg):
        try:
            self._handle(msg)
        except (ArithmeticError, RecursionError):
            self.emit({"type": "error", "class": "unknown",
                       "message": "malformed numeric value in a provider record", "retry_at": None})
        except (KeyError, TypeError, ValueError, AttributeError):
            return  # a malformed provider record must not kill the session

    def _handle(self, msg):
        method = msg.get("method")
        if not isinstance(method, str):
            return  # a response nobody waits for (e.g. turn/interrupt)
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if "id" in msg:
            self.deny(msg["id"], method)
        else:
            self.notify(method, params)

    def deny(self, rid, method):
        if method in DENIALS:
            self.emit({"type": "tool", "name": "approval:" + method, "status": "denied"})
            self.write({"id": rid, "result": DENIALS[method]})
        else:
            self.emit({"type": "tool", "name": "server-request:" + method[:80], "status": "denied"})
            self.write({"id": rid, "error": {"code": -32601, "message": "not supported by this client"}})

    def mine(self, params):
        tid = params.get("threadId")
        return tid is None or tid == self.thread_id

    def notify(self, method, params):
        if method == "account/rateLimits/updated":
            self.note_limits(params.get("rateLimits"))
            return
        if not self.mine(params):
            return  # another thread (e.g. a delegated agent); never mixed into this session
        turn_id = params.get("turnId")
        if turn_id is not None and self.turn_id is not None and turn_id != self.turn_id:
            return
        if method == "turn/started":
            t = params.get("turn")
            if isinstance(t, dict) and isinstance(t.get("id"), str) and self.turn_id is None:
                self.turn_id = t["id"]
        elif method == "item/agentMessage/delta":
            item, delta = params.get("itemId"), params.get("delta")
            if isinstance(item, str) and isinstance(delta, str) and delta:
                self.track(item, delta)
                self.streamed.add(item)
                self.emit({"type": "text", "text": delta})
        elif method in ("item/started", "item/completed"):
            self.item(method.endswith("completed"), params.get("item"))
        elif method == "thread/tokenUsage/updated":
            self.usage(params.get("tokenUsage"))
        elif method == "error":
            self.turn_error(params.get("error"), params.get("willRetry"))
        elif method == "turn/completed":
            t = params.get("turn")
            if isinstance(t, dict) and (self.turn_id is None or t.get("id") in (None, self.turn_id)):
                self.done = t

    def track(self, item, delta):
        if item not in self.msgs:
            self.order.append(item)
            self.msgs[item] = ""
        self.msgs[item] += delta

    def item(self, completed, it):
        if not isinstance(it, dict):
            return
        kind = it.get("type")
        if kind == "agentMessage":
            iid, text = it.get("id"), it.get("text")
            if completed and isinstance(iid, str):
                if it.get("phase"):
                    self.phase[iid] = it["phase"]
                if isinstance(text, str):
                    if iid not in self.streamed and text:
                        self.emit({"type": "text", "text": text})
                    if iid not in self.msgs:
                        self.order.append(iid)
                    self.msgs[iid] = text  # the completed item is authoritative over accumulated deltas
            return
        if not isinstance(kind, str) or kind in _QUIET_ITEMS:
            return
        if kind == "commandExecution":
            name = "command: " + str(it.get("command"))[:120]
        elif kind == "fileChange":
            ch = it.get("changes")
            name = "fileChange: %d file(s)" % (len(ch) if isinstance(ch, list) else 0)
        elif kind == "mcpToolCall":
            name = "mcp: %s.%s" % (it.get("server"), it.get("tool"))
        elif kind == "dynamicToolCall":
            name = "tool: %s" % it.get("tool")
        else:
            name = kind
        status = str(it.get("status") or "completed") if completed else "started"
        self.emit({"type": "tool", "name": name[:200], "status": status})

    def usage(self, tu):
        if not isinstance(tu, dict) or not isinstance(tu.get("last"), dict):
            return
        total = (tu.get("total") or {}).get("totalTokens") if isinstance(tu.get("total"), dict) else None
        if total is not None and total == self.last_total:
            return
        self.last_total = total
        last = tu["last"]
        self.emit({"type": "usage", "input": base.count(last, "inputTokens"),
                   "output": base.count(last, "outputTokens"),
                   "cache": base.count(last, "cachedInputTokens"), "cost_usd": None})

    def note_limits(self, snap):
        if not isinstance(snap, dict):
            return
        best = None
        for k in ("primary", "secondary"):
            w = snap.get(k)
            if not isinstance(w, dict):
                continue
            used, resets = w.get("usedPercent"), w.get("resetsAt")
            if not base.is_num(used) or (isinstance(used, float) and not math.isfinite(used)) or used < 100:
                continue
            if _iso(resets) is not None and resets > 0:
                best = resets if best is None or resets > best else best
        self.reset_at = _iso(best) if best is not None else None

    def turn_error(self, err, will_retry):
        if will_retry or not isinstance(err, dict) or self.err_emitted:
            return
        msg = str(err.get("message") or "codex reported an error")
        self.emit({"type": "error", "class": norm_class(classify(err.get("codexErrorInfo"), msg)),
                   "message": msg[:500], "retry_at": self.reset_at})
        self.err_emitted = True

    # --- the session -----------------------------------------------------------------------------------------
    def final_text(self):
        for iid in reversed(self.order):
            if self.phase.get(iid) == "final_answer":
                return self.msgs[iid]
        return self.msgs[self.order[-1]] if self.order else None

    def result(self, status):
        return {"status": status, "result_text": self.final_text(), "native_session_id": self.thread_id}

    def run(self):
        sp = self.spec
        sandbox, policy = self.adapter.sandbox_request(sp)
        self.start_reader()
        try:
            try:
                self.request("initialize", {"clientInfo": {"name": "quintet-rt", "version": "1"}})
                self.write({"method": "initialized"})
                params = {"cwd": sp.cwd, "sandbox": sandbox, "approvalPolicy": APPROVAL_POLICY,
                          "approvalsReviewer": APPROVALS_REVIEWER}
                if sp.model:
                    params["model"] = sp.model
                if sp.resume_id:
                    params["threadId"] = sp.resume_id
                    res = self.request("thread/resume", params)
                else:
                    res = self.request("thread/start", params)
                self.check_thread(res, sandbox)
                self.emit({"type": "session.started", "harness": self.adapter.name, "native_session_id": self.thread_id})
                tp = {"threadId": self.thread_id, "cwd": sp.cwd, "approvalPolicy": APPROVAL_POLICY,
                      "approvalsReviewer": APPROVALS_REVIEWER, "sandboxPolicy": policy,
                      "input": [{"type": "text", "text": sp.prompt, "text_elements": []}]}
                if sp.effort:
                    tp["effort"] = self.adapter.harness_effort_map()[sp.effort]
                if sp.model:
                    tp["model"] = sp.model
                res = self.request("turn/start", tp)
                t = res.get("turn")
                if isinstance(t, dict) and isinstance(t.get("id"), str) and self.turn_id is None:
                    self.turn_id = t["id"]
                while self.done is None:
                    self.poll_cancel()
                    self.handle(self.read(None))
            except _Failed:
                return self.result("failed")
            except (_Eof, _Timeout):
                return None  # no verifiable final result
            return self.finish()
        finally:
            self.shutdown()

    def check_thread(self, res, sandbox):
        t = res.get("thread")
        tid = t.get("id") if isinstance(t, dict) else None
        if not events.valid_native_id(tid):
            self.fail("unknown", "thread response carried no usable thread id")
        sb = res.get("sandbox")
        cwd = res.get("cwd")
        if self.spec.resume_id is not None and tid != self.spec.resume_id:
            problem = "returned thread id differs from the requested resume id"
        elif not isinstance(sb, dict) or sb.get("type") != POLICY_TYPE[sandbox]:
            problem = "sandbox type differs from the request"
        elif not isinstance(cwd, str) or not os.path.isabs(cwd) or not _same(cwd, self.spec.cwd):
            problem = "reported cwd differs from the worktree"
        elif res.get("approvalPolicy") != APPROVAL_POLICY:
            problem = "approval policy is not %r" % APPROVAL_POLICY
        elif res.get("approvalsReviewer") != APPROVALS_REVIEWER:
            problem = "approvals reviewer is not %r" % APPROVALS_REVIEWER
        else:
            problem = self.roots_problem(sb, sandbox)
        if problem:
            self.fail("policy_violation", "codex did not apply the requested policy (%s); refusing to continue" % problem)
        self.thread_id = tid

    def roots_problem(self, sb, sandbox):
        """Writable roots must be exactly the worktree (implicit when the list is empty). A read role has none.
        Paths are compared after resolving symlinks and parent segments. Bypass skips the root check."""
        if sandbox == "danger-full-access":
            return None
        roots = sb.get("writableRoots")
        if roots is None:
            roots = []
        if not isinstance(roots, list):
            return "writableRoots is not a list"
        if sandbox == "read-only":
            return "a read-only sandbox reports writable roots" if roots else None
        for r in roots:
            if not isinstance(r, str) or not os.path.isabs(r) or not _same(r, self.spec.cwd):
                return "writable root outside the worktree: %s" % str(r)[:120]
        return None

    def finish(self):
        t = self.done
        status = t.get("status")
        if status == "completed":
            return self.result("completed")
        err = t.get("error")
        if status == "failed":
            if not self.err_emitted:
                msg = str((err.get("message") if isinstance(err, dict) else None) or "codex turn failed")
                info = err.get("codexErrorInfo") if isinstance(err, dict) else None
                self.emit({"type": "error", "class": norm_class(classify(info, msg)), "message": msg[:500],
                           "retry_at": self.reset_at})
            return self.result("failed")
        if status == "interrupted":
            return self.result("failed")
        return None  # inProgress / unknown status in a completed notification: not a verifiable result

    def shutdown(self):
        with self.wlock:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError, AttributeError):
                pass


class Adapter(base.Adapter):
    name = "codex"
    shutdown_grace = 5.0
    RESUME_PERSISTED = True  # host CODEX_HOME keeps the thread; this is not task reconcile

    def __init__(self, name=None):
        base.Adapter.__init__(self, name)
        self._session = None

    def capabilities(self):
        return {"resume": self.RESUME_PERSISTED, "steer": False, "interrupt": True, "usage": True,
                "structured_errors": True, "min_version": MIN_VERSION}

    def probe(self):
        exe = shutil.which("codex")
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
            out["reason"] = "codex %s is older than the minimum supported %s (or its version could not be read)" % (
                out["version"] or "unknown", MIN_VERSION)
        spec = self.credential_spec()
        p = os.path.join(policy.credential_dir(spec), "auth.json")
        try:
            out["auth"] = "ok" if os.path.isfile(p) and os.path.getsize(p) > 0 else "missing"
        except OSError:
            out["auth"] = "unknown"
        return out

    def credential_spec(self):
        # Subscription login only: CODEX_API_KEY outranks a saved login inside Codex, so no API env is passed.
        return base.CredSpec("CODEX_HOME", "~/.codex", ("auth.json",), ())

    def harness_effort_map(self):
        return {e: e for e in EFFORTS}

    def tool_restriction(self, access, permissions="role"):
        return "enforced" if permissions == "role" and access in SANDBOX_BY_ACCESS else "none"

    def argv_env(self, spec):
        if spec.access not in SANDBOX_BY_ACCESS:
            raise Blocked("codex adapter: unknown access %r" % (spec.access,))
        if spec.effort is not None and spec.effort not in self.harness_effort_map():
            raise Blocked("codex does not support effort %r" % (spec.effort,))
        if spec.resume_id is not None and not events.valid_native_id(spec.resume_id):
            raise Blocked("codex: malformed native session id")
        found = shutil.which("codex")
        if not found:
            raise Blocked("codex binary not found on PATH")
        argv = [os.path.realpath(found), "app-server", "--listen", "stdio://", "--strict-config"]
        for f in DISABLED_FEATURES:
            argv += ["--disable", f]
        for c in CONFIG_OVERRIDES:
            argv += ["-c", c]
        return argv, {}

    def sandbox_request(self, spec):
        """(sandbox string, turn sandboxPolicy) for role mode or an explicit bypass binding."""
        if spec.permissions == "bypass":
            return "danger-full-access", {"type": "dangerFullAccess"}
        sandbox = SANDBOX_BY_ACCESS.get(spec.access)
        if sandbox is None:
            raise Blocked("unknown access %r" % (spec.access,))
        policy = {"type": POLICY_TYPE[sandbox], "networkAccess": True}
        if sandbox == "workspace-write":
            policy["writableRoots"] = [spec.cwd]
        return sandbox, policy

    def drive(self, proc, spec, emit, cancel_event):
        self._session = _Session(self, proc, spec, emit, cancel_event)
        return self._session.run()

    def cancel(self, proc):
        s = self._session
        if s is not None and s.interrupt():
            return
        # No turn to interrupt yet: the loop interrupts as soon as the turn id is known; EOF stops a handshake.
        if s is None:
            base.Adapter.cancel(self, proc)
        elif not (s.thread_id and s.turn_id):
            s.shutdown()
