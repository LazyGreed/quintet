"""Offline tests for the Codex and Antigravity (agy) runtime adapters. No model call, no network, no real harness.

Codex is driven over real pipes against tests/fixtures/codex/fake_server.py, agy against
tests/fixtures/agy/fake_agy.py; every scenario/stream under tests/fixtures is hand-written and SYNTHETIC
(marked as such), not captured from the real tools. Live protocol behavior is therefore NOT covered here.

Run: PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_rt_adapters_codex_agy.py' -v
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "runtime"))

from quintet_rt import adapters, events, policy  # noqa: E402
from quintet_rt.adapters import agy, base, codex  # noqa: E402
from quintet_rt.policy import Blocked  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
THREAD = "0194f0aa-0000-7000-8000-000000000001"
PROMPT = "SECRET-PROMPT-7f3a: summarise the repository"
FORBIDDEN_FLAGS = ("dangerously", "bypass", "full-auto", "skip-permissions", "yolo", "danger-full-access")


def until(fn, timeout=15.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out waiting for " + what)


# Error classes the adapters may emit. `policy_violation` and `unknown` are the names the runtime core is adopting
# (events.ERROR_CLASSES in an older core still says `policy`/`other`); they are added to the schema check below
# only when the core under test does not know them yet, so these tests run against either core.
ADAPTER_CLASSES = ("auth", "rate_limit", "quota", "unavailable", "unsupported", "sandbox", "policy_violation",
                   "unknown")
for _c in ("policy_violation", "unknown"):
    if _c not in events.ERROR_CLASSES:
        events.ERROR_CLASSES = tuple(events.ERROR_CLASSES) + (_c,)


class Emit:
    """Stand-in for the supervisor's emitter. Every event is validated against the real event schema, and every
    error event must carry a class from the adapter contract (ADAPTER_CLASSES)."""

    def __init__(self):
        self.events, self.lines = [], []

    def __call__(self, ev):
        if ev.get("type") == "error":
            assert ev.get("class") in ADAPTER_CLASSES, "error event without a contract class: %r" % (ev,)
        self.events.append(events.normalize(dict(ev)))

    def raw(self, line):
        self.lines.append(line)

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


class Harness(unittest.TestCase):
    """Temp dir, fake binaries on PATH, and a runner that drives an adapter against a fixture process."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="qrt-adapters-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp, "server.log")
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                pass

    def fake_binary(self, name, body="echo '%s 1.2.3'", real=None):
        """An executable `name` on the fake PATH; with `real` it is a symlink to a differently named file."""
        target = os.path.join(self.tmp, real or name)
        with open(target, "w") as f:
            f.write("#!/bin/sh\n" + (body % name if "%s" in body else body) + "\n")
        os.chmod(target, 0o755)
        link = os.path.join(self.bin, name)
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(target, link)
        return target

    def env(self, **extra):
        e = {"PATH": self.bin, "HOME": self.tmp}
        e.update(extra)
        return mock.patch.dict(os.environ, e)

    def spawn(self, argv):
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, encoding="utf-8", errors="replace", bufsize=1,
                             start_new_session=True)
        self.procs.append(p)
        return p

    def run_drive(self, adapter, proc, spec, emit, cancel_event=None, hook=None, timeout=25):
        cancel_event = cancel_event or threading.Event()
        box = {}

        def go():
            try:
                box["r"] = adapter.drive(proc, spec, emit, cancel_event)
            except BaseException as e:  # surfaced in the test thread
                box["e"] = e
        t = threading.Thread(target=go, daemon=True)
        t.start()
        if hook:
            hook()
        t.join(timeout)
        if t.is_alive():
            self.reap()
            self.fail("drive() did not return")
        if "e" in box:
            raise box["e"]
        return box["r"]


def spec_for(access="read", **kw):
    d = dict(role="nora" if access == "read" else "felix", access=access, cwd="/work", prompt=PROMPT,
             scratch_home="/tmp/qhome")
    d.update(kw)
    return base.RunSpec(**d)


# ------------------------------------------------------------------------------------------------ codex
class CodexHarness(Harness):
    def server(self, scenario):
        return self.spawn([sys.executable, "-I", "-B", os.path.join(FIX, "codex", "fake_server.py"),
                           os.path.join(FIX, "codex", scenario + ".json"), self.log])

    def sent(self):
        try:
            with open(self.log) as f:
                return [json.loads(x) for x in f.read().splitlines() if x.strip()]
        except FileNotFoundError:
            return []

    def run_codex(self, scenario, access="read", hook=None, cancel_event=None, **kw):
        adapter = codex.Adapter()
        emit = Emit()
        if os.path.exists(self.log):
            os.unlink(self.log)  # one request log per run
        proc = self.server(scenario)
        res = self.run_drive(adapter, proc, spec_for(access, **kw), emit, cancel_event, hook)
        return res, emit, self.sent(), adapter, proc


class CodexArgvTests(Harness):
    def test_argv_env_shape(self):
        self.fake_binary("codex", real="codex-real")
        with self.env():
            argv, env = codex.Adapter().argv_env(spec_for("read", effort="max", model="m1"))
        self.assertEqual(argv[0], os.path.join(self.tmp, "codex-real"), "must be the resolved absolute path")
        self.assertEqual(argv[1:3], ["app-server", "--listen"])
        self.assertIn("--strict-config", argv)
        joined = " ".join(argv)
        for needed in ("--disable multi_agent", "--disable multi_agent_v2", "--disable plugins",
                       'web_search="disabled"', "mcp_servers={}", 'approval_policy="never"'):
            self.assertIn(needed, joined)
        self.assertEqual(env["CODEX_HOME"], "/tmp/qhome")

    def test_subagent_spawning_is_disabled_by_config(self):
        # `[agents].enabled = false` is the documented switch (codex 0.172.0 binary: "`[agents].enabled = false`
        # disables subagent tools even when the model selects a subagent version, unless `[features].multi_agent_v2`
        # is enabled"), hence multi_agent_v2 stays disabled too. Both read and write roles get it.
        self.fake_binary("codex")
        for access in ("read", "write"):
            with self.env():
                argv, _ = codex.Adapter().argv_env(spec_for(access))
            pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1)]
            self.assertIn(("-c", "agents.enabled=false"), pairs)
            self.assertIn(("--disable", "multi_agent_v2"), pairs)
            self.assertIn(("--disable", "multi_agent"), pairs)
            self.assertIn("--strict-config", argv, "an unknown key must fail startup, not be ignored")

    @unittest.skipUnless(shutil.which("codex"), "codex is not installed")
    def test_real_codex_accepts_the_agents_key_under_strict_config(self):
        # No model call, no network: only validates the configuration the adapter passes (--print-startup-config).
        home = os.path.join(self.tmp, "chome")
        os.makedirs(home)
        spec = spec_for("write", scratch_home=home)
        argv, env = codex.Adapter().argv_env(spec)
        i = argv.index("--listen")
        cmd = argv[:i] + argv[i + 2:] + ["--print-startup-config"]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=60, env=dict(os.environ, **env))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("appServerVersion", r.stdout)
        bad = subprocess.run(cmd + ["-c", "agents_enabled_typo=false"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                             timeout=60, env=dict(os.environ, **env))
        self.assertNotEqual(bad.returncode, 0, "strict config must reject unknown keys")

    def test_prompt_never_in_argv_or_env(self):
        self.fake_binary("codex")
        with self.env():
            argv, env = codex.Adapter().argv_env(spec_for("write", prompt=PROMPT))
        self.assertFalse([a for a in argv if "SECRET-PROMPT" in a])
        self.assertFalse([v for v in env.values() if "SECRET-PROMPT" in str(v)])

    def test_no_bypass_flags_for_any_role(self):
        self.fake_binary("codex")
        for access in ("read", "write"):
            with self.env():
                argv, _ = codex.Adapter().argv_env(spec_for(access))
            for a in argv:
                for bad in FORBIDDEN_FLAGS:
                    self.assertNotIn(bad, a.lower())

    def test_effort_validation(self):
        self.fake_binary("codex")
        a = codex.Adapter()
        self.assertEqual(sorted(a.harness_effort_map()), sorted(("low", "medium", "high", "xhigh", "max")))
        with self.env():
            for ok in a.harness_effort_map():
                a.argv_env(spec_for(effort=ok))
            for bad in ("ultra", "", "HIGH", "minimal"):
                with self.assertRaises(Blocked):
                    a.argv_env(spec_for(effort=bad))

    def test_blocked_inputs(self):
        a = codex.Adapter()
        with self.env():  # no codex on PATH
            with self.assertRaises(Blocked):
                a.argv_env(spec_for())
        self.fake_binary("codex")
        with self.env():
            for rid in ("-rf", "a b", "../x", ""):
                with self.assertRaises(Blocked):
                    a.argv_env(spec_for(resume_id=rid))
            with self.assertRaises(Blocked):
                a.argv_env(spec_for(access="root"))

    def test_static_declarations(self):
        a = codex.Adapter()
        c = a.credential_spec()
        self.assertEqual((c.env_var, c.default_dir, c.files, tuple(c.api_env)), ("CODEX_HOME", "~/.codex", ("auth.json",), ()))
        cap = a.capabilities()
        self.assertTrue(cap["interrupt"] and cap["usage"] and cap["structured_errors"])
        self.assertFalse(cap["resume"], "resume stays off until the core persists the scratch CODEX_HOME")
        self.assertEqual(a.tool_restriction("read"), "enforced")
        self.assertEqual(a.tool_restriction("write"), "enforced")
        self.assertEqual(a.tool_restriction("other"), "none")

    def test_registry_returns_adapters(self):
        with mock.patch.dict(os.environ, {"QUINTET_RT_TESTING": "0"}):
            self.assertIsInstance(adapters.get("codex"), codex.Adapter)
            self.assertIsInstance(adapters.get("agy"), agy.Adapter)

    def test_probe_is_passive_and_parses_version(self):
        self.fake_binary("codex", body="echo 'codex-cli 9.8.7'")
        os.makedirs(os.path.join(self.tmp, ".codex"))
        with self.env():
            self.assertEqual(codex.Adapter().probe()["auth"], "missing")
            with open(os.path.join(self.tmp, ".codex", "auth.json"), "w") as f:
                f.write('{"tokens": {}}')
            p = codex.Adapter().probe()
        self.assertEqual((p["version"], p["auth"]), ("9.8.7", "ok"))
        self.assertEqual(os.path.realpath(p["binary"]), os.path.join(self.tmp, "codex"))

    def test_probe_without_binary(self):
        with self.env():
            self.assertEqual(codex.Adapter().probe(), {"binary": None, "version": None, "auth": "missing"})

    def test_probe_enforces_min_version(self):
        self.assertEqual(codex.MIN_VERSION, "0.172.0")
        self.assertEqual(codex.Adapter().capabilities()["min_version"], codex.MIN_VERSION)
        for out, usable in (("codex-cli 0.171.9", False), ("codex-cli 0.9.0", False), ("codex-cli 0.172.0", True),
                            ("codex-cli 0.172.1", True), ("codex-cli 0.173.0-alpha.1", True),
                            ("codex-cli 1.0.0", True), ("codex-cli 0.172.0-alpha.3", False), ("codex-cli", False),
                            ("garbled", False)):
            self.fake_binary("codex", body="echo '%s'" % out)
            with self.env():
                p = codex.Adapter().probe()
            self.assertEqual(p["usable"], usable, out)
            if usable:
                self.assertNotIn("class", p, out)
            else:
                self.assertEqual(p["class"], "unsupported", out)
                self.assertIn("0.172.0", p["reason"])
                self.assertEqual(os.path.realpath(p["binary"]), os.path.join(self.tmp, "codex"))

    def test_probe_makes_no_model_call(self):
        # The fake binary records every invocation: only --version may ever be run.
        calls = os.path.join(self.tmp, "calls")
        self.fake_binary("codex", body='echo "$@" >> %s; echo "codex-cli 1.0.0"' % calls)
        with self.env():
            codex.Adapter().probe()
        with open(calls) as f:
            self.assertEqual(f.read().split("\n")[:-1], ["--version"])


class CodexClassifyTests(unittest.TestCase):
    def test_error_info_mapping(self):
        table = [("unauthorized", "auth"), ("usageLimitExceeded", "rate_limit"), ("rateLimitExceeded", "rate_limit"),
                 ("sessionBudgetExceeded", "quota"), ("organizationSpendLimitExceeded", "quota"),
                 ("serverOverloaded", "unavailable"), ("modelNotFound", "unsupported"), ("sandboxError", "sandbox"),
                 ("cyberPolicy", "policy_violation"), ("other", "unknown"), ("contextWindowExceeded", "unknown"),
                 ({"httpConnectionFailed": {"httpStatusCode": 429}}, "rate_limit"),
                 ({"httpConnectionFailed": {"httpStatusCode": 401}}, "auth"),
                 ({"httpConnectionFailed": {"httpStatusCode": None}}, "unavailable"),
                 ({"responseStreamDisconnected": {}}, "unavailable"),
                 (None, "unknown")]
        for info, want in table:
            self.assertEqual(codex.classify(info, ""), want, info)

    def test_text_fallback(self):
        self.assertEqual(codex.classify(None, "401 Unauthorized"), "auth")
        self.assertEqual(codex.classify("other", "429 Too Many Requests"), "rate_limit")
        self.assertEqual(codex.classify(None, "plan quota exhausted"), "quota")
        self.assertEqual(codex.classify(None, "kaboom"), "unknown")


class CodexDriveTests(CodexHarness):
    def methods(self, sent):
        return [m.get("method") for m in sent if "method" in m]

    def test_read_role_full_session(self):
        res, em, sent, _, _ = self.run_codex("read_ok", effort="high", model="gpt-x")
        self.assertEqual(res, {"status": "completed", "result_text": "FINAL ANSWER", "native_session_id": THREAD})
        self.assertEqual(self.methods(sent), ["initialize", "initialized", "thread/start", "turn/start"])
        start = [m for m in sent if m.get("method") == "thread/start"][0]["params"]
        self.assertEqual((start["sandbox"], start["approvalPolicy"], start["cwd"], start["model"]),
                         ("read-only", "never", "/work", "gpt-x"))
        turn = [m for m in sent if m.get("method") == "turn/start"][0]["params"]
        self.assertEqual(turn["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertEqual(turn["approvalPolicy"], "never")
        self.assertEqual(turn["threadId"], THREAD)
        self.assertEqual((turn["effort"], turn["model"]), ("high", "gpt-x"))
        self.assertEqual([i["text"] for i in turn["input"]], [PROMPT])
        # the prompt travels only inside turn/start
        self.assertEqual([m.get("method") for m in sent if PROMPT in json.dumps(m)], ["turn/start"])
        evs = em.events
        self.assertEqual(evs[0]["type"], "session.started")
        self.assertEqual((evs[0]["harness"], evs[0]["native_session_id"]), ("codex", THREAD))
        self.assertEqual([e["text"] for e in em.of("text")], ["Looking ", "around.", "FINAL ANSWER"],
                         "streamed deltas, then the completed message that was never streamed")
        self.assertEqual([(e["name"], e["status"]) for e in em.of("tool")],
                         [("command: ls -la", "started"), ("command: ls -la", "completed"),
                          ("fileChange: 1 file(s)", "started"), ("fileChange: 1 file(s)", "declined")])
        self.assertEqual([(e["input"], e["output"], e["cache"]) for e in em.of("usage")], [(100, 20, 60), (160, 30, 100)])
        self.assertEqual(em.of("error"), [])
        self.assertTrue(any('"method":"item/started"' in x.replace(" ", "") for x in em.lines), "provider lines go to raw")

    def test_write_role_uses_workspace_write_scoped_to_cwd(self):
        res, em, sent, _, _ = self.run_codex("write_ok", access="write", cwd="/work")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "wrote it"))
        start = [m for m in sent if m.get("method") == "thread/start"][0]["params"]
        self.assertEqual((start["sandbox"], start["approvalPolicy"]), ("workspace-write", "never"))
        turn = [m for m in sent if m.get("method") == "turn/start"][0]["params"]
        self.assertEqual(turn["sandboxPolicy"], {"type": "workspaceWrite", "networkAccess": False, "writableRoots": ["/work"]})
        self.assertEqual(turn["approvalPolicy"], "never")
        self.assertNotIn("effort", turn)
        self.assertEqual([e["text"] for e in em.of("text")], ["wrote it"], "completed message with no deltas is emitted once")

    def test_every_server_request_is_denied(self):
        res, em, sent, _, _ = self.run_codex("approvals")
        self.assertEqual(res["status"], "completed")
        answers = {m["id"]: m for m in sent if "method" not in m and str(m.get("id", "")).startswith("srv-")}
        self.assertEqual(len(answers), 9)
        self.assertEqual(answers["srv-1"]["result"], {"decision": "decline"})
        self.assertEqual(answers["srv-2"]["result"], {"decision": "decline"})
        self.assertEqual(answers["srv-3"]["result"]["permissions"], {}, "no permission may be granted")
        self.assertEqual(answers["srv-4"]["result"], {"action": "decline"})
        self.assertEqual(answers["srv-5"]["result"], {"answers": {}})
        self.assertEqual(answers["srv-6"]["result"], {"contentItems": [], "success": False})
        self.assertEqual(answers["srv-7"]["result"], {"decision": "denied"})
        self.assertEqual(answers["srv-8"]["result"], {"decision": "denied"})
        self.assertIn("error", answers["srv-9"])
        blob = json.dumps([a.get("result") for a in answers.values()])
        for grant in ("accept", "approved", "allow", "session"):
            self.assertNotIn(grant, blob)
        denied = [e for e in em.of("tool") if e["status"] == "denied"]
        self.assertEqual(len(denied), 9)

    def test_rate_limit_is_classified_once_with_reset_time(self):
        res, em, _, _, _ = self.run_codex("rate_limit")
        self.assertEqual(res["status"], "failed")
        errs = em.of("error")
        self.assertEqual(len(errs), 1, errs)
        self.assertEqual(errs[0]["class"], "rate_limit")
        self.assertIn("usage limit", errs[0]["message"])
        self.assertEqual(errs[0]["retry_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1900000000)))

    def test_auth_and_other_error_classes(self):
        for scenario, cls in (("auth_error", "auth"), ("http_429", "rate_limit"), ("other_error", "unknown"),
                              ("turn_start_error", "auth")):
            res, em, _, _, _ = self.run_codex(scenario)
            self.assertEqual(res["status"], "failed", scenario)
            self.assertEqual([e["class"] for e in em.of("error")], [cls], scenario)

    def test_interrupt_on_cancel(self):
        cancel = threading.Event()
        holder = {}

        def hook():
            until(lambda: holder.get("em") and any(e["type"] == "text" for e in holder["em"].events), what="running turn")
            cancel.set()
            holder["adapter"].cancel(holder["proc"])  # what the supervisor does
        adapter, emit, proc = codex.Adapter(), Emit(), self.server("interrupt")
        holder.update(adapter=adapter, em=emit, proc=proc)
        res = self.run_drive(adapter, proc, spec_for(), emit, cancel, hook)
        self.assertEqual(res["status"], "failed", "an interrupted turn is never reported as completed")
        sent = self.sent()
        intr = [m for m in sent if m.get("method") == "turn/interrupt"]
        self.assertEqual(len(intr), 1)
        self.assertEqual(intr[0]["params"], {"threadId": THREAD, "turnId": "turn-1"})

    def test_cancel_before_a_turn_exists_ends_the_session(self):
        adapter, emit, proc = codex.Adapter(), Emit(), self.server("silent")

        def hook():
            until(lambda: adapter._session is not None and self.sent(), what="initialize sent")
            adapter.cancel(proc)
        t0 = time.monotonic()
        res = self.run_drive(adapter, proc, spec_for(), emit, None, hook)
        self.assertIsNone(res)
        self.assertLess(time.monotonic() - t0, 10)

    def test_malformed_and_unknown_lines_are_tolerated(self):
        res, em, _, _, _ = self.run_codex("malformed")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "survived noise"))
        self.assertEqual(em.of("error"), [])
        for junk in ("this is not json", "[1, 2, 3]", '{"half": '):
            self.assertIn(junk, em.lines)

    def test_truncated_stream_has_no_verdict(self):
        res, em, _, _, _ = self.run_codex("truncated")
        self.assertIsNone(res)
        self.assertEqual([e["text"] for e in em.of("text")], ["partial"])

    def test_handshake_timeout_has_no_verdict(self):
        with mock.patch.object(codex, "HANDSHAKE_TIMEOUT", 0.4):
            res, _, sent, _, _ = self.run_codex("silent")
        self.assertIsNone(res)
        self.assertEqual(self.methods(sent), ["initialize"])

    def test_weaker_sandbox_than_requested_fails_closed(self):
        res, em, sent, _, _ = self.run_codex("sandbox_weaker")
        self.assertEqual(res["status"], "failed")
        self.assertEqual([e["class"] for e in em.of("error")], ["policy_violation"])
        self.assertNotIn("turn/start", self.methods(sent), "the prompt must never be sent under a weaker sandbox")
        self.assertFalse([m for m in sent if PROMPT in json.dumps(m)])

    def test_different_approval_policy_fails_closed(self):
        res, em, sent, _, _ = self.run_codex("approval_weaker")
        self.assertEqual(res["status"], "failed")
        self.assertEqual([e["class"] for e in em.of("error")], ["policy_violation"])
        self.assertNotIn("turn/start", self.methods(sent))

    def assert_refused(self, scenario, access="read", **kw):
        """The session fails closed: one policy_violation, and the prompt is never sent."""
        res, em, sent, _, _ = self.run_codex(scenario, access=access, **kw)
        self.assertEqual(res["status"], "failed", scenario)
        self.assertEqual([e["class"] for e in em.of("error")], ["policy_violation"], scenario)
        self.assertNotIn("turn/start", self.methods(sent), scenario)
        self.assertFalse([m for m in sent if PROMPT in json.dumps(m)], scenario)
        self.assertEqual(em.of("session.started"), [], "no session may be announced under a rejected policy")
        return res, em

    def test_writable_roots_must_be_the_worktree_and_allowed_scratch_only(self):
        for scenario in ("write_roots_extra", "write_roots_traversal"):
            self.assert_refused(scenario, "write", cwd="/work")
        self.assert_refused("write_network", "write", cwd="/work")
        self.assert_refused("write_cwd_other", "write", cwd="/work")
        # the worktree itself, an allowed scratch home, and the implicit (empty) shape are all fine
        for scenario in ("write_ok", "write_roots_scratch", "write_roots_implicit", "write_roots_missing"):
            res, em, sent, _, _ = self.run_codex(scenario, "write", cwd="/work")
            self.assertEqual(res["status"], "completed", scenario)
            self.assertEqual(em.of("error"), [], scenario)
        # a scratch root that is NOT this session's scratch home is refused
        self.assert_refused("write_roots_scratch", "write", cwd="/work", scratch_home="/tmp/other-home")

    def test_read_role_must_report_no_writable_roots(self):
        self.assert_refused("read_roots")

    def test_approvals_reviewer_must_be_the_user(self):
        # auto_review routes approvals to a model subagent that can grant them; absent means unverifiable.
        self.assert_refused("reviewer_auto")
        self.assert_refused("reviewer_missing")
        self.assert_refused("resume_reviewer_auto", resume_id=THREAD)

    def test_non_never_approval_policy_shapes_fail_closed(self):
        self.assert_refused("approval_granular")

    def test_requested_policy_is_explicit_on_every_call(self):
        res, em, sent, _, _ = self.run_codex("write_ok", access="write", cwd="/work")
        start = [m for m in sent if m.get("method") == "thread/start"][0]["params"]
        turn = [m for m in sent if m.get("method") == "turn/start"][0]["params"]
        self.assertEqual(start["approvalsReviewer"], "user")
        self.assertEqual(turn["approvalsReviewer"], "user")

    def test_other_threads_never_leak_in(self):
        res, em, _, _, _ = self.run_codex("other_thread")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "mine"))
        self.assertFalse([e for e in em.of("text") if "FOREIGN" in e["text"]])

    def test_resume_uses_the_native_thread_id(self):
        res, _, sent, _, _ = self.run_codex("resume", resume_id=THREAD)
        self.assertEqual((res["status"], res["native_session_id"], res["result_text"]), ("completed", THREAD, "resumed"))
        self.assertEqual(self.methods(sent), ["initialize", "initialized", "thread/resume", "turn/start"])
        p = [m for m in sent if m.get("method") == "thread/resume"][0]["params"]
        self.assertEqual((p["threadId"], p["sandbox"], p["approvalPolicy"]), (THREAD, "read-only", "never"))


class CodexSandboxIntegration(Harness):
    """The adapter's argv must start under the real runtime sandbox (resolved binary path, no HOME access)."""

    @unittest.skipUnless(policy.check()["ok"], "bubblewrap unavailable or unusable")
    def test_handshake_through_bwrap_with_resolved_binary(self):
        if not os.access("/var/tmp", os.W_OK):
            self.skipTest("needs a writable /var/tmp (the sandbox replaces /tmp)")
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="qrt-adapters-", dir="/var/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        cwd = os.path.join(self.tmp, "cwd")
        home = os.path.join(self.tmp, "home")
        os.makedirs(cwd)
        os.makedirs(home)
        server = os.path.join(self.tmp, "fake_server.py")  # the checkout may sit under a masked HOME
        scenario = os.path.join(self.tmp, "read_ok.json")
        shutil.copy(os.path.join(FIX, "codex", "fake_server.py"), server)
        shutil.copy(os.path.join(FIX, "codex", "read_ok.json"), scenario)
        target = os.path.join(self.tmp, "codex-real")
        with open(target, "w") as f:
            f.write("#!/bin/sh\nexec %s -I -B %s %s\n" % (sys.executable, server, scenario))
        os.chmod(target, 0o755)
        os.symlink(target, os.path.join(self.bin, "codex"))
        a = codex.Adapter()
        sp = spec_for("read", cwd=cwd, scratch_home=policy.SCRATCH)
        bw = policy.find_bwrap()
        with self.env():
            argv, aenv = a.argv_env(sp)
            env = policy.clean_env(a.credential_spec(), aenv)
            expose = policy.exposure(argv, a.readonly_paths(), policy.masked_dirs(), env.get("PATH"))
            full = policy.sandbox_argv("read", cwd, bw, None, home, None, expose) + argv
        proc = subprocess.Popen(full, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                cwd=cwd, universal_newlines=True, encoding="utf-8", bufsize=1, start_new_session=True)
        self.procs.append(proc)
        emit = Emit()
        res = self.run_drive(a, proc, spec_for("read", cwd=cwd), emit)
        self.assertIsNotNone(res, proc.stderr.read() if proc.poll() is not None else "no result")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "FINAL ANSWER"))


# ------------------------------------------------------------------------------------------------- agy
class AgyHarness(Harness):
    def run_agy(self, stream, access="read", hook=None, cancel_event=None, **kw):
        adapter = agy.Adapter()
        emit = Emit()
        proc = self.spawn([sys.executable, "-I", "-B", os.path.join(FIX, "agy", "fake_agy.py"),
                           os.path.join(FIX, "agy", stream + ".jsonl"), self.log])
        res = self.run_drive(adapter, proc, spec_for(access, **kw), emit, cancel_event, hook)
        return res, emit, proc


class AgyArgvTests(Harness):
    def argv(self, access="read", env=None, **kw):
        self.fake_binary("agy")
        with self.env(**(env or {})):
            return agy.Adapter().argv_env(spec_for(access, **kw))

    def test_stream_json_flags_and_resolved_binary(self):
        self.fake_binary("agy", real="agy-real")
        with self.env():
            argv, env = agy.Adapter().argv_env(spec_for("read", effort="xhigh", model="gemini-x"))
        self.assertEqual(argv[0], os.path.join(self.tmp, "agy-real"))
        i = argv.index("--input-format")
        self.assertEqual(argv[i + 1], "stream-json")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-x")
        self.assertEqual(env, {})

    def test_prompt_never_in_argv_or_env(self):
        argv, env = self.argv("write")
        self.assertFalse([a for a in argv if "SECRET-PROMPT" in a])
        self.assertFalse([v for v in env.values() if "SECRET-PROMPT" in str(v)])
        self.assertNotIn("--prompt", argv)
        self.assertNotIn("--print", argv)
        self.assertNotIn("-p", argv)

    def test_no_bypass_flags_and_modes_by_role(self):
        for access, mode in (("read", "plan"), ("write", "accept-edits")):
            argv, _ = self.argv(access)
            self.assertEqual(argv[argv.index("--mode") + 1], mode)
            self.assertNotIn("--sandbox", argv, "--sandbox is not an OS boundary and is not relied on")
            for a in argv:
                for bad in FORBIDDEN_FLAGS:
                    self.assertNotIn(bad, a.lower())

    def test_settings_are_advisory_deny_rules_and_provider_follows_key(self):
        argv, _ = self.argv("read", env={"GEMINI_API_KEY": "k"})
        s = json.loads(argv[argv.index("--settings") + 1])
        self.assertIn("command(git push)", s["permissions"]["deny"])
        self.assertIn("edit(*)", s["permissions"]["deny"])
        self.assertEqual(s["modelProvider"], "gemini")
        self.assertNotIn("k", [x for x in argv if x == "k"], "the key itself is never put in argv")
        argv, _ = self.argv("write", env={"GEMINI_API_KEY": ""})
        s = json.loads(argv[argv.index("--settings") + 1])
        self.assertNotIn("modelProvider", s)
        self.assertNotIn("edit(*)", s["permissions"]["deny"])

    def test_effort_and_resume_validation(self):
        a = agy.Adapter()
        self.assertEqual(sorted(a.harness_effort_map()), sorted(("low", "medium", "high", "xhigh", "max")))
        for ok in a.harness_effort_map():
            self.argv(effort=ok)
        for bad in ("ultra", "", "minimal"):
            with self.assertRaises(Blocked):
                self.argv(effort=bad)
        argv, _ = self.argv(resume_id="conv-0001")
        self.assertEqual(argv[argv.index("--conversation") + 1], "conv-0001")
        argv, _ = self.argv()
        self.assertNotIn("--conversation", argv)
        for rid in ("--continue", "a b", "x/y"):
            with self.assertRaises(Blocked):
                self.argv(resume_id=rid)
        with self.assertRaises(Blocked):
            self.argv(access="root")

    def test_missing_binary_blocked(self):
        with self.env():
            with self.assertRaises(Blocked):
                agy.Adapter().argv_env(spec_for())

    def test_honest_declarations(self):
        a = agy.Adapter()
        for access in ("read", "write"):
            self.assertEqual(a.tool_restriction(access), "advisory")
            self.assertNotEqual(a.tool_restriction(access), "enforced")
        c = a.credential_spec()
        self.assertEqual((c.files, tuple(c.api_env), c.default_dir), ((), ("GEMINI_API_KEY",), None))
        cap = a.capabilities()
        self.assertTrue(cap["interrupt"] and cap["usage"])
        self.assertFalse(cap["resume"])
        self.assertIn("unverified", agy.__doc__.lower(), "protocol assumptions must stay documented")

    def test_probe(self):
        self.fake_binary("agy", body="echo 'agy 1.5.20'")
        with self.env(GEMINI_API_KEY=""):
            os.environ.pop("GEMINI_API_KEY", None)
            p = agy.Adapter().probe()
        self.assertEqual((p["version"], p["auth"]), ("1.5.20", "unknown"))
        with self.env(GEMINI_API_KEY="k"):
            self.assertEqual(agy.Adapter().probe()["auth"], "ok")

    def test_probe_enforces_min_version(self):
        self.assertEqual(agy.MIN_VERSION, "1.5.20")
        self.assertEqual(agy.Adapter().capabilities()["min_version"], agy.MIN_VERSION)
        for out, usable in (("1.5.19", False), ("agy 1.4.99", False), ("1.5.20", True), ("agy 1.5.21", True),
                            ("agy 2.0.0", True), ("1.5.20-rc.1", False), ("agy", False), ("", False)):
            self.fake_binary("agy", body="echo '%s'" % out)
            with self.env():
                p = agy.Adapter().probe()
            self.assertEqual(p["usable"], usable, out)
            if usable:
                self.assertNotIn("class", p, out)
            else:
                self.assertEqual(p["class"], "unsupported", out)
                self.assertIn("1.5.20", p["reason"])
                self.assertEqual(os.path.realpath(p["binary"]), os.path.join(self.tmp, "agy"))
        with self.env(PATH=os.path.join(self.tmp, "empty")):
            self.assertEqual(agy.Adapter().probe(), {"binary": None, "version": None, "auth": "missing"})


class AgyDriveTests(AgyHarness):
    def test_success_stream_is_normalized(self):
        res, em, _ = self.run_agy("success")
        self.assertEqual(res, {"status": "completed", "result_text": "Hello world (final)", "native_session_id": "conv-0001"})
        with open(self.log) as f:
            sent = [json.loads(x) for x in f.read().splitlines()]
        self.assertEqual(sent, [{"event": "user", "message": {"content": PROMPT}}], "prompt goes over stdin as one event")
        evs = em.events
        self.assertEqual((evs[0]["type"], evs[0]["harness"], evs[0]["native_session_id"]), ("session.started", "agy", "conv-0001"))
        self.assertEqual(len([e for e in evs if e["type"] == "session.started"]), 1)
        self.assertEqual([e["text"] for e in em.of("text")], ["Hello ", "world"])
        self.assertEqual([(e["name"], e["status"]) for e in em.of("tool")],
                         [("run_command", "started"), ("run_command", "ok"), ("edit_file", "error")])
        self.assertEqual([(e["input"], e["output"], e["cache"]) for e in em.of("usage")], [(120, 30, 40)])
        self.assertEqual(em.of("error"), [])
        self.assertEqual(len(em.lines), 9, "every provider line is recorded raw")

    def test_result_text_falls_back_to_streamed_deltas(self):
        res, _, _ = self.run_agy("success_no_response")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "only deltas"))

    def test_unknown_and_malformed_lines_only_reach_raw(self):
        res, em, _ = self.run_agy("unknown_lines")
        self.assertEqual((res["status"], res["result_text"]), ("completed", "survived"))
        self.assertEqual(em.of("error"), [])
        self.assertEqual(em.of("text"), [])
        self.assertEqual([(e["input"], e["output"]) for e in em.of("usage")], [(0, 0)])
        self.assertIn("this is plain text, not JSON", em.lines)
        self.assertIn("[1,2,3]", em.lines)
        self.assertTrue([x for x in em.lines if "future_event" in x])

    def test_error_classes(self):
        for stream, cls in (("error_auth", "auth"), ("error_quota", "quota"), ("error_rate", "rate_limit"),
                            ("error_effort", "unsupported"), ("error_other", "unknown"), ("error_none", "unknown")):
            res, em, _ = self.run_agy(stream)
            self.assertEqual(res["status"], "failed", stream)
            self.assertEqual([e["class"] for e in em.of("error")], [cls], stream)

    def test_every_error_event_carries_a_contract_class(self):
        for stream in ("error_auth", "error_quota", "error_rate", "error_effort", "error_other", "error_none", "waiting"):
            _, em, _ = self.run_agy(stream)
            errs = em.of("error")
            self.assertEqual(len(errs), 1, stream)
            self.assertIn(errs[0]["class"], ADAPTER_CLASSES, stream)  # also enforced by Emit for every event

    def test_waiting_is_a_policy_failure_not_a_hang(self):
        res, em, _ = self.run_agy("waiting")
        self.assertEqual(res["status"], "failed")
        self.assertEqual([e["class"] for e in em.of("error")], ["policy_violation"])

    def test_stream_without_result_has_no_verdict(self):
        res, em, proc = self.run_agy("no_result")
        self.assertIsNone(res)
        self.assertEqual([e["text"] for e in em.of("text")], ["partial"])

    def test_cancel_sends_sigint_to_the_process_group(self):
        cancel = threading.Event()
        holder = {}

        def hook():
            until(lambda: holder.get("em") and holder["em"].of("text"), what="running agy")
            cancel.set()
            holder["adapter"].cancel(holder["proc"])
        adapter, emit = agy.Adapter(), Emit()
        proc = self.spawn([sys.executable, "-I", "-B", os.path.join(FIX, "agy", "fake_agy.py"),
                           os.path.join(FIX, "agy", "hang_sigint.jsonl")])
        holder.update(adapter=adapter, em=emit, proc=proc)
        res = self.run_drive(adapter, proc, spec_for(), emit, cancel, hook)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(emit.of("error"), [], "an expected interruption is not an error")
        self.assertEqual(proc.wait(10), 130, "the child saw SIGINT (its handler exits 130)")

    def test_cancel_never_signals_a_foreign_process_group(self):
        seen = []
        old = signal.signal(signal.SIGINT, lambda *a: seen.append(1))
        self.addCleanup(signal.signal, signal.SIGINT, old)

        class Pipe:
            def close(self):
                pass
        fake = mock.Mock(pid=os.getpid(), stdin=Pipe())
        agy.Adapter().cancel(fake)
        time.sleep(0.1)
        self.assertEqual(seen, [], "cancel() must only signal the child's own process group")


if __name__ == "__main__":
    unittest.main()
