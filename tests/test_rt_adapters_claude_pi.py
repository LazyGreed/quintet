"""Offline tests for the Claude Code and Pi adapters. No harness binary is started except tiny stand-in scripts;
no model is ever called. Provider transcripts live in tests/fixtures/{claude,pi}: auth_failure.real.jsonl was
recorded from the real claude binary (no model call), everything named *.synthetic.jsonl is hand-written."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "runtime"))

from quintet_rt import adapters, events, policy  # noqa: E402
from quintet_rt.adapters import base, claude, pi  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
# The core vocabulary is owned by the core; adapters emit the preferred names and fall back to the legacy ones.
UNKNOWN = "unknown" if "unknown" in events.ERROR_CLASSES else "other"
INT64 = 2 ** 63 - 1
PROMPT = "PROMPT-CANARY-7f3a do the thing"
WRITE_TOOL_NAMES = ("Edit", "Write", "Bash", "NotebookEdit", "edit", "write", "bash")
HOST_SECRETS = {"ANTHROPIC_API_KEY": "sk-ant-secret", "OPENAI_API_KEY": "sk-openai-secret", "GITHUB_TOKEN": "ghp_secret",
                "AWS_SECRET_ACCESS_KEY": "aws-secret", "PI_API_KEY": "pi-secret", "GEMINI_API_KEY": "gem-secret"}


def spec(role="vera", access="read", **kw):
    d = dict(role=role, access=access, cwd="/work", prompt=PROMPT, session_id="20260101T000000-abc123")
    d.update(kw)
    return base.RunSpec(**d)


def fixture(harness, name):
    with open(os.path.join(FIX, harness, name), encoding="utf-8") as f:
        return [l if l.endswith("\n") else l + "\n" for l in f.read().splitlines(True)]


class FakeStdin:
    def __init__(self):
        self.writes, self.closed = [], False

    def write(self, s):
        if self.closed:
            raise ValueError("I/O operation on closed file")
        self.writes.append(s)

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def records(self):
        return [json.loads(w) for w in self.writes]


class FakeProc:
    def __init__(self, lines):
        self.stdin, self.stdout, self.waited = FakeStdin(), list(lines), False

    def wait(self, timeout=None):
        self.waited = True
        return 0


class Emit:
    """Records events after the core's schema validation, plus raw provider lines."""

    def __init__(self):
        self.events, self.raws = [], []

    def __call__(self, ev):
        self.events.append(events.normalize(ev))

    def raw(self, line):
        self.raws.append(line)

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


class LateEvent:
    """cancel_event that reads clear on the first look (drive start) and set afterwards."""

    def __init__(self):
        self.n = 0

    def is_set(self):
        self.n += 1
        return self.n > 1


def run_fixture(adapter, harness, name, sp=None, cancel=None):
    proc, em = FakeProc(fixture(harness, name)), Emit()
    result = adapter.drive(proc, sp or spec(), em, cancel or threading.Event())
    return proc, em, result


def flag_value(argv, flag):
    return argv[argv.index(flag) + 1]


class CommonArgvMixin:
    """Shared invariants of both adapters' argv/env construction."""
    adapter_cls = None
    read_tools = ()
    write_tools = ()
    tool_flag = "--tools"

    def setUp(self):
        self.a = self.adapter_cls()

    def tools(self, argv):
        return flag_value(argv, self.tool_flag).split(",")

    def test_prompt_never_in_argv(self):
        for sp in (spec(), spec("felix", "write", model="some-model", effort="high"),
                   spec(resume_id="native-id-1")):
            argv, env = self.a.argv_env(sp)
            self.assertFalse(any("PROMPT-CANARY" in x for x in argv), argv)
            self.assertFalse(any("PROMPT-CANARY" in str(v) for v in env.values()))

    def test_read_roles_never_get_write_tools(self):
        for role in ("vera", "iris", "nora"):
            argv, _ = self.a.argv_env(spec(role, "read"))
            self.assertEqual(self.tools(argv), list(self.read_tools), role)
            flat = " ".join(argv)
            for name in WRITE_TOOL_NAMES:
                self.assertNotIn(name, self.tools(argv))
                self.assertNotRegex(flat, r"(^|[ ,])%s([ ,]|$)" % name)

    def test_write_role_gets_write_tools(self):
        argv, _ = self.a.argv_env(spec("felix", "write"))
        self.assertEqual(self.tools(argv), list(self.write_tools))

    def test_effort_validation(self):
        for bad in ("ultra", "none", "HIGH", "", "--model"):
            self.assertNotIn(bad, self.a.harness_effort_map())
            if bad:
                with self.assertRaises(ValueError):
                    self.a.argv_env(spec(effort=bad))
        for ok in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(ok, self.a.harness_effort_map())
            argv, _ = self.a.argv_env(spec(effort=ok))
            self.assertIn(ok, argv)

    def test_model_must_not_look_like_a_flag(self):
        for bad in ("--dangerously-skip-permissions", "-x", "a b", "a\nb", ""):
            with self.assertRaises(ValueError):
                self.a.argv_env(spec(model=bad))
        argv, _ = self.a.argv_env(spec(model="provider/model-1:high"))
        self.assertEqual(flag_value(argv, "--model"), "provider/model-1:high")

    def test_malformed_resume_id_rejected(self):
        for bad in ("-x", "a b", "../x", ""):
            if bad:
                with self.assertRaises(ValueError):
                    self.a.argv_env(spec(resume_id=bad))

    def test_env_inherits_the_host_and_does_not_invent_a_scratch_home(self):
        with mock.patch.dict(os.environ, HOST_SECRETS):
            argv, aenv = self.a.argv_env(spec("felix", "write"))
            env = policy.clean_env(self.a.credential_spec(), aenv)
        self.assertNotIn(PROMPT, " ".join(argv))
        self.assertEqual(env["QUINTET_WORKER"], "1")
        self.assertEqual(env["HOME"], os.environ["HOME"])
        cred = self.a.credential_spec()
        self.assertNotEqual(env.get(cred.env_var), "/tmp/qhome")
        self.assertEqual(cred.api_env, ())
        self.assertNotIn(".json", "".join(a for a in cred.files if "model" in a or "settings" in a))

    def test_tool_restriction_is_enforced_and_no_signal_cancel_needed(self):
        self.assertEqual(self.a.tool_restriction("read"), "enforced")
        self.assertEqual(self.a.tool_restriction("write"), "enforced")
        self.assertEqual(self.a.tool_restriction("read", "bypass"), "none")
        self.assertEqual(self.a.tool_restriction("write", "bypass"), "none")
        self.assertEqual(self.a.tool_restriction("admin", "role"), "none")
        with self.assertRaisesRegex(policy.Blocked, "unknown access"):
            self.a.argv_env(spec(access="admin"))
        self.assertTrue(self.a.capabilities()["interrupt"])
        for k in ("resume", "steer", "interrupt", "usage", "structured_errors", "min_version"):
            self.assertIn(k, self.a.capabilities())


class ClaudeArgvTests(CommonArgvMixin, unittest.TestCase):
    adapter_cls = claude.Adapter
    read_tools = ("Read", "Grep", "Glob")
    write_tools = ("Read", "Grep", "Glob", "Edit", "Write", "Bash")

    def test_transport_and_hardening_flags(self):
        argv, env = self.a.argv_env(spec())
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual(flag_value(argv, "--output-format"), "stream-json")
        self.assertEqual(flag_value(argv, "--input-format"), "stream-json")
        self.assertIn("--verbose", argv)
        self.assertEqual(flag_value(argv, "--disallowedTools"), "Agent")
        self.assertEqual(flag_value(argv, "--permission-mode"), "dontAsk")
        self.assertEqual(flag_value(argv, "--permission-prompts"), "none")
        self.assertEqual(flag_value(argv, "--setting-sources"), "user")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(env, {})

    def test_allowed_tools_equal_tool_allowlist(self):
        for sp in (spec(), spec("felix", "write")):
            argv, _ = self.a.argv_env(sp)
            self.assertEqual(flag_value(argv, "--allowedTools"), flag_value(argv, "--tools"))

    def test_never_bypasses_permissions(self):
        for sp in (spec(), spec("felix", "write", model="m", effort="max"), spec(resume_id="abc")):
            argv, _ = self.a.argv_env(sp)
            flat = " ".join(argv).lower()
            for bad in ("bypass", "dangerously", "skip-permissions", "--permission-mode default", "acceptedits"):
                self.assertNotIn(bad, flat)
            self.assertNotIn("Agent", self.tools(argv))

    def test_bypass_adds_the_permission_flag_and_keeps_the_tool_policy(self):
        argv, _ = self.a.argv_env(spec(permissions="bypass"))
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertEqual(flag_value(argv, "--permission-mode"), "dontAsk")
        self.assertEqual(self.tools(argv), list(self.read_tools))

    def test_new_session_uses_stable_uuid_resume_uses_native_id(self):
        argv, _ = self.a.argv_env(spec())
        import uuid
        sid = flag_value(argv, "--session-id")
        self.assertEqual(str(uuid.UUID(sid)), sid)
        self.assertNotIn("--resume", argv)
        self.assertEqual(flag_value(self.a.argv_env(spec())[0], "--session-id"), sid)  # stable per runtime session
        self.assertNotEqual(flag_value(self.a.argv_env(spec(session_id="other"))[0], "--session-id"), sid)
        argv, _ = self.a.argv_env(spec(resume_id="11111111-2222-4333-8444-555555555555"))
        self.assertEqual(flag_value(argv, "--resume"), "11111111-2222-4333-8444-555555555555")
        self.assertNotIn("--session-id", argv)

    def test_model_and_effort_forwarded(self):
        argv, _ = self.a.argv_env(spec(model="claude-test", effort="xhigh"))
        self.assertEqual(flag_value(argv, "--model"), "claude-test")
        self.assertEqual(flag_value(argv, "--effort"), "xhigh")

    def test_credentials_and_capabilities(self):
        c = self.a.credential_spec()
        self.assertEqual((c.env_var, c.files), ("CLAUDE_CONFIG_DIR", (".credentials.json",)))
        caps = self.a.capabilities()
        self.assertTrue(caps["resume"])  # host config dir keeps the transcript; this is not task reconcile
        self.assertTrue(caps["usage"] and caps["structured_errors"])


class PiArgvTests(CommonArgvMixin, unittest.TestCase):
    adapter_cls = pi.Adapter
    read_tools = ("read", "grep", "find", "ls")
    write_tools = ("read", "grep", "find", "ls", "edit", "write", "bash")

    def test_transport_and_lockdown_flags(self):
        argv, env = self.a.argv_env(spec())
        self.assertEqual(argv[:3], ["pi", "--mode", "rpc"])
        for f in ("--no-extensions", "--no-mcp", "--no-skills", "--no-prompt-templates", "--no-context-files",
                  "--no-approve", "--offline"):
            self.assertIn(f, argv)
        self.assertNotIn("-p", argv)
        self.assertNotIn("--print", argv)
        self.assertNotIn("--api-key", argv)
        self.assertEqual(env, {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"})

    def test_session_flags(self):
        import uuid
        argv, _ = self.a.argv_env(spec())
        sid = flag_value(argv, "--session-id")
        self.assertEqual(str(uuid.UUID(sid)), sid)
        self.assertNotIn("--session", argv)
        argv, _ = self.a.argv_env(spec(resume_id="native-9"))
        self.assertEqual(flag_value(argv, "--session"), "native-9")
        self.assertNotIn("--session-id", argv)

    def test_model_and_effort_forwarded(self):
        argv, _ = self.a.argv_env(spec(model="anthropic/claude-test", effort="medium"))
        self.assertEqual(flag_value(argv, "--model"), "anthropic/claude-test")
        self.assertEqual(flag_value(argv, "--thinking"), "medium")

    def test_credentials_and_capabilities(self):
        c = self.a.credential_spec()
        self.assertEqual((c.env_var, c.files), ("PI_CODING_AGENT_DIR", ("auth.json",)))
        caps = self.a.capabilities()
        self.assertTrue(caps["steer"])
        self.assertTrue(caps["resume"])
        self.assertFalse(caps["bypass_supported"])
        with self.assertRaisesRegex(policy.Blocked, "does not support permission bypass"):
            self.a.argv_env(spec(permissions="bypass"))
        with self.assertRaisesRegex(policy.Blocked, "expected a native session id"):
            self.a.argv_env(spec(resume_id="session.jsonl"))


class ClaudeEventTests(unittest.TestCase):
    def setUp(self):
        self.a = claude.Adapter()

    def test_success_with_tools_and_usage(self):
        proc, em, res = run_fixture(self.a, "claude", "success_tools.synthetic.jsonl")
        kinds = [e["type"] for e in em.events]
        self.assertEqual(kinds[0], "session.started")
        self.assertEqual(em.events[0]["native_session_id"], "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb")
        self.assertEqual(em.events[0]["harness"], "claude")
        self.assertEqual([e["text"] for e in em.of("text")], ["Looking at the file.", "All done."])
        self.assertEqual([(e["name"], e["status"]) for e in em.of("tool")],
                         [("Read", "started"), ("Read", "ok"), ("Grep", "started"), ("Grep", "error")])
        (u,) = em.of("usage")
        self.assertEqual((u["input"], u["output"], u["cache"], u["cost_usd"]), (120, 45, 307, 0.0123))
        self.assertEqual(em.of("error"), [])
        self.assertEqual(res, {"status": "completed", "result_text": "All done.",
                               "native_session_id": "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"})
        self.assertEqual(len(em.raws), len(proc.stdout))  # every provider line captured raw, in order
        self.assertNotIn("session.finished", kinds)

    def test_prompt_goes_over_stdin_and_stdin_closed_after_result(self):
        proc, _, res = run_fixture(self.a, "claude", "success_tools.synthetic.jsonl")
        (rec,) = proc.stdin.records()
        self.assertEqual(rec["type"], "user")
        self.assertEqual(rec["message"]["content"][0]["text"], PROMPT)
        self.assertTrue(proc.stdin.closed)  # claude would otherwise wait for more input forever
        self.assertEqual((res["status"], res["result_text"]), ("completed", "All done."))
        self.assertFalse(proc.waited, "the supervisor owns wait()")

    def test_real_recorded_auth_failure(self):
        _, em, res = run_fixture(self.a, "claude", "auth_failure.real.jsonl")
        self.assertEqual(em.events[0]["type"], "session.started")
        self.assertEqual(em.events[0]["native_session_id"], "11111111-2222-4333-8444-555555555555")
        (err,) = em.of("error")  # exactly one, not one per source (assistant + result)
        self.assertEqual(err["class"], "auth")
        self.assertIn("Not logged in", err["message"])
        self.assertEqual(res["status"], "failed")  # result.subtype is "success" but is_error is true
        self.assertEqual(res["result_text"], "Not logged in · Please run /login")

    def test_rate_limit(self):
        _, em, res = run_fixture(self.a, "claude", "rate_limit.synthetic.jsonl")
        self.assertEqual([e["class"] for e in em.of("error")], ["rate_limit"])
        self.assertEqual(res["status"], "failed")

    def test_overloaded_and_retry_notice(self):
        _, em, res = run_fixture(self.a, "claude", "overloaded.synthetic.jsonl")
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], ["unavailable", "unavailable"])
        self.assertIsNotNone(errs[0]["retry_at"])  # api_retry carried retry_delay_ms
        self.assertIsNone(errs[1]["retry_at"])
        self.assertEqual(res["status"], "failed")

    def test_error_class_from_status_when_no_assistant_error_field(self):
        _, em, res = run_fixture(self.a, "claude", "status_only_error.synthetic.jsonl")
        self.assertEqual([e["class"] for e in em.of("error")], ["unavailable"])
        self.assertEqual(res["status"], "failed")

    def test_non_success_subtype_fails_even_without_is_error_text(self):
        _, em, res = run_fixture(self.a, "claude", "max_turns.synthetic.jsonl")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(len(em.of("error")), 1)

    def test_classify_table(self):
        c = claude.classify
        self.assertEqual(c("authentication_failed"), "auth")
        self.assertEqual(c("billing_error"), "quota")
        self.assertEqual(c("rate_limit"), "rate_limit")
        self.assertEqual(c("overloaded"), "unavailable")
        self.assertEqual(c("model_not_found"), "unsupported")
        self.assertEqual(c(None, 401), "auth")
        self.assertEqual(c(None, 429), "rate_limit")
        self.assertEqual(c(None, 529), "unavailable")
        self.assertEqual(c(None, None, "Please run /login"), "auth")
        self.assertEqual(c(None, None, "weekly usage limit reached"), "quota")
        self.assertEqual(c(None, None, "something odd"), UNKNOWN)
        self.assertEqual(c("never-seen-before"), UNKNOWN)
        self.assertEqual(c(None, True), UNKNOWN)  # bool is not a status code

    def test_malformed_lines_are_skipped_but_kept_raw(self):
        proc, em, res = run_fixture(self.a, "claude", "malformed.synthetic.jsonl")
        self.assertEqual(len(em.raws), len(proc.stdout))
        self.assertEqual(em.raws[0], "this is not json {")
        self.assertEqual(em.events[0]["type"], "session.started")
        self.assertEqual([e["text"] for e in em.of("text")], ["ok"])
        self.assertEqual(res["status"], "completed")
        self.assertEqual(em.of("error"), [])  # unknown/garbage lines never become events

    def test_unknown_record_types_only_go_to_raw(self):
        em = Emit()
        proc = FakeProc(['{"type":"never_heard_of_it","x":1}\n', '{"type":"stream_event"}\n'])
        self.assertIsNone(self.a.drive(proc, spec(), em, threading.Event()))
        self.assertEqual(em.events, [])
        self.assertEqual(len(em.raws), 2)

    def test_truncated_stream_returns_none(self):
        proc, em, res = run_fixture(self.a, "claude", "truncated.synthetic.jsonl")
        self.assertIsNone(res)  # the supervisor records that as crashed
        self.assertEqual([e["text"] for e in em.of("text")], ["working..."])
        self.assertTrue(proc.stdin.closed)

    def test_empty_stream_returns_none(self):
        self.assertIsNone(self.a.drive(FakeProc([]), spec(), Emit(), threading.Event()))

    def test_can_use_tool_is_denied_fail_closed(self):
        proc, em, res = run_fixture(self.a, "claude", "can_use_tool.synthetic.jsonl")
        recs = proc.stdin.records()
        resp = [r for r in recs if r["type"] == "control_response"]
        self.assertEqual(len(resp), 1)
        self.assertEqual(resp[0]["response"]["request_id"], "req-9")
        self.assertEqual(resp[0]["response"]["response"]["behavior"], "deny")
        self.assertIn(("Bash", "denied"), [(e["name"], e["status"]) for e in em.of("tool")])

    def test_cancel_writes_interrupt_control_request(self):
        proc = FakeProc([])
        self.a.cancel(proc)
        (rec,) = proc.stdin.records()
        self.assertEqual(rec["type"], "control_request")
        self.assertEqual(rec["request"], {"subtype": "interrupt"})
        self.assertTrue(rec["request_id"])
        proc.stdin.close()
        self.a.cancel(proc)  # closed stdin must not raise

    def test_precancelled_session_never_sends_the_prompt(self):
        ev = threading.Event()
        ev.set()
        proc = FakeProc(fixture("claude", "success_tools.synthetic.jsonl"))
        self.assertIsNone(self.a.drive(proc, spec(), Emit(), ev))
        self.assertEqual(proc.stdin.writes, [])
        self.assertTrue(proc.stdin.closed)

    def test_broken_stdin_returns_none(self):
        proc = FakeProc([])
        proc.stdin.close()
        self.assertIsNone(self.a.drive(proc, spec(), Emit(), threading.Event()))


class PiEventTests(unittest.TestCase):
    def setUp(self):
        self.a = pi.Adapter()

    def test_success_run(self):
        proc, em, res = run_fixture(self.a, "pi", "success.synthetic.jsonl")
        self.assertEqual(em.events[0], {"type": "session.started", "harness": "pi", "native_session_id": "pi-sess-123"})
        self.assertEqual([e["text"] for e in em.of("text")], ["Let me look.", "All done."])
        self.assertEqual([(e["name"], e["status"]) for e in em.of("tool")],
                         [("read", "started"), ("read", "ok"), ("grep", "started"), ("grep", "error")])
        (u,) = em.of("usage")  # one cumulative usage event per session
        self.assertEqual((u["input"], u["output"], u["cache"]), (130, 30, 55))
        self.assertAlmostEqual(u["cost_usd"], 0.015)
        self.assertEqual(em.of("error"), [])
        self.assertEqual(res, {"status": "completed", "result_text": "All done.", "native_session_id": "pi-sess-123"})
        self.assertEqual(len(em.raws), len(proc.stdout))

    def test_prompt_is_rpc_command_not_argv_and_stdin_closed_after_settle(self):
        proc, _, res = run_fixture(self.a, "pi", "success.synthetic.jsonl")
        prompt, state = proc.stdin.records()
        self.assertEqual((prompt["type"], prompt["message"]), ("prompt", PROMPT))
        self.assertEqual(state["type"], "get_state")
        self.assertTrue(proc.stdin.closed)  # stdin EOF is pi's orderly shutdown
        self.assertEqual((res["status"], res["result_text"]), ("completed", "All done."))
        self.assertFalse(proc.waited, "the supervisor owns wait()")

    def test_agent_end_is_not_terminal_until_settled(self):
        proc, em, res = run_fixture(self.a, "pi", "retry_then_ok.synthetic.jsonl")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["result_text"], "recovered")
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], ["unavailable"])  # the retry notice; the failed attempt is not final
        self.assertIsNotNone(errs[0]["retry_at"])

    def test_overloaded_exhausts_retries(self):
        _, em, res = run_fixture(self.a, "pi", "overloaded_retry_fail.synthetic.jsonl")
        self.assertEqual(res["status"], "failed")
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], ["unavailable", "unavailable"])
        self.assertIsNotNone(errs[0]["retry_at"])
        self.assertEqual(errs[1]["message"], "529 overloaded")  # reported once, not per source

    def test_rate_limit_and_auth_errors(self):
        _, em, res = run_fixture(self.a, "pi", "rate_limit.synthetic.jsonl")
        self.assertEqual([e["class"] for e in em.of("error")], ["rate_limit"])
        self.assertEqual(res["status"], "failed")
        _, em, res = run_fixture(self.a, "pi", "auth_error.synthetic.jsonl")
        self.assertEqual([e["class"] for e in em.of("error")], ["auth"])
        self.assertEqual(res["status"], "failed")

    def test_aborted_run_fails(self):
        _, em, res = run_fixture(self.a, "pi", "aborted.synthetic.jsonl")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["result_text"], "partial")

    def test_extension_ui_dialogs_auto_cancelled(self):
        proc, em, res = run_fixture(self.a, "pi", "ui_request.synthetic.jsonl")
        out = [r for r in proc.stdin.records() if r["type"] == "extension_ui_response"]
        self.assertEqual(out, [{"type": "extension_ui_response", "id": "ui-1", "cancelled": True},
                               {"type": "extension_ui_response", "id": "ui-2", "cancelled": True}])  # notify gets none
        self.assertEqual(res["status"], "completed")

    def test_prompt_handled_or_rejected_does_not_hang(self):
        _, em, res = run_fixture(self.a, "pi", "prompt_handled.synthetic.jsonl")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(len(em.of("error")), 1)
        _, em, res = run_fixture(self.a, "pi", "prompt_rejected.synthetic.jsonl")
        self.assertEqual(res["status"], "failed")
        self.assertIn("Model not found", em.of("error")[0]["message"])

    def test_malformed_lines_skipped_but_kept_raw(self):
        proc, em, res = run_fixture(self.a, "pi", "malformed.synthetic.jsonl")
        self.assertEqual(len(em.raws), len(proc.stdout))
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["result_text"], "fine")
        self.assertEqual(em.events[0]["type"], "session.started")

    def test_truncated_stream_returns_none(self):
        proc, em, res = run_fixture(self.a, "pi", "truncated.synthetic.jsonl")
        self.assertIsNone(res)
        self.assertTrue(proc.stdin.closed)

    def test_cancel_sends_abort_and_steer_sends_steer(self):
        proc = FakeProc([])
        self.a.cancel(proc)
        self.assertEqual(proc.stdin.records()[0]["type"], "abort")
        self.assertTrue(self.a.steer(proc, "change course"))
        self.assertEqual(proc.stdin.records()[1]["message"], "change course")
        self.assertEqual(proc.stdin.records()[1]["type"], "steer")
        proc.stdin.close()
        self.a.cancel(proc)
        self.assertFalse(self.a.steer(proc, "x"))

    def test_abort_is_resent_if_cancel_raced_the_run_start(self):
        proc, em, res = run_fixture(self.a, "pi", "success.synthetic.jsonl", cancel=LateEvent())
        self.assertIn("abort", [r["type"] for r in proc.stdin.records()])

    def test_precancelled_session_never_sends_the_prompt(self):
        ev = threading.Event()
        ev.set()
        proc = FakeProc(fixture("pi", "success.synthetic.jsonl"))
        self.assertIsNone(self.a.drive(proc, spec(), Emit(), ev))
        self.assertEqual(proc.stdin.writes, [])

    def test_extension_ui_request_handled_while_awaiting_resume(self):
        proc, em, res = drive_lines(self.a, [
            {"type": "extension_ui_request", "id": "ui-resume-1", "method": "confirm", "title": "Allow?"},
            {"type": "response", "id": pi.STATE_ID, "success": True, "data": {"sessionId": "native-9"}},
            {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                "content": [{"type": "text", "text": "resumed ok"}]}},
            {"type": "agent_settled"},
        ], sp=spec(resume_id="native-9"))
        self.assertEqual(res, {"status": "completed", "result_text": "resumed ok", "native_session_id": "native-9"})
        sent = proc.stdin.records()
        types = [r["type"] for r in sent]
        self.assertIn("extension_ui_response", types)
        self.assertLess(types.index("extension_ui_response"), types.index("prompt"))
        ui_resp = next(r for r in sent if r["type"] == "extension_ui_response")
        self.assertEqual(ui_resp, {"type": "extension_ui_response", "id": "ui-resume-1", "cancelled": True})


def lines(*records):
    return [r if isinstance(r, str) else json.dumps(r) for r in records]


def drive_lines(adapter, recs, sp=None):
    proc, em = FakeProc([l + "\n" for l in lines(*recs)]), Emit()
    res = adapter.drive(proc, sp or spec(), em, threading.Event())
    return proc, em, res


CL_INIT = {"type": "system", "subtype": "init", "session_id": "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"}


def cl_result(**kw):
    d = {"type": "result", "subtype": "success", "is_error": False, "result": "ok",
         "usage": {"input_tokens": 1, "output_tokens": 2}}
    d.update(kw)
    return json.dumps(d)


class NumericRobustnessTests(unittest.TestCase):
    """Provider numbers can be inf/nan/huge (JSON allows 1e999 and Python parses it to inf): never crash."""

    def assert_finite_usage(self, u):
        for f in ("input", "output", "cache"):
            self.assertTrue(0 <= u[f] <= INT64, (f, u[f]))
        if u["cost_usd"] is not None:
            self.assertTrue(0 <= u["cost_usd"] < float("inf"))

    def test_claude_huge_and_nonfinite_usage_is_normalized(self):
        rec = cl_result(usage={"input_tokens": 10 ** 30, "output_tokens": 1e999, "cache_read_input_tokens": -5,
                               "cache_creation_input_tokens": float("nan")}, total_cost_usd=1e999)
        _, em, res = drive_lines(claude.Adapter(), [CL_INIT, rec.replace("Infinity", "1e999")])
        (u,) = em.of("usage")
        self.assert_finite_usage(u)
        self.assertEqual((u["output"], u["cache"]), (0, 0))
        (err,) = em.of("error")
        self.assertEqual(err["class"], UNKNOWN)
        self.assertIn("usage", err["message"])
        self.assertEqual(res["status"], "completed")  # a bad counter does not fail the run

    def test_claude_huge_int_cost_is_dropped_and_run_still_completes(self):
        # 10**400 is a valid JSON integer too large for a float: math.isfinite() raises OverflowError on it.
        for cost in (10 ** 400, -10 ** 400, 2 * 10 ** 308):
            rec = cl_result(usage={"input_tokens": 10 ** 400, "output_tokens": 7}, total_cost_usd=cost)
            _, em, res = drive_lines(claude.Adapter(), [CL_INIT, rec])
            self.assertEqual(res["status"], "completed", cost)
            self.assertEqual(res["result_text"], "ok")
            (u,) = em.of("usage")
            self.assertEqual((u["input"], u["output"], u["cost_usd"]), (0, 7, None), cost)
            (err,) = em.of("error")
            self.assertEqual(err["class"], UNKNOWN)
            self.assertIn("total_cost_usd", err["message"])
            self.assertIn("input_tokens", err["message"])

    def test_claude_oversized_epoch_and_delay_give_no_retry_at(self):
        recs = [CL_INIT,
                '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1e999}}',
                '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1e20}}',
                '{"type":"system","subtype":"api_retry","error":"overloaded","attempt":1,"max_retries":2,"retry_delay_ms":1e999}',
                '{"type":"system","subtype":"api_retry","error":"overloaded","attempt":1,"max_retries":2,"retry_delay_ms":1e300}',
                cl_result()]
        _, em, res = drive_lines(claude.Adapter(), recs)
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], ["rate_limit", "rate_limit", "unavailable", "unavailable"])
        self.assertEqual([e["retry_at"] for e in errs], [None] * 4)
        self.assertEqual(res["status"], "completed")

    def test_huge_int_epoch_and_delay_give_no_retry_at(self):
        recs = [CL_INIT,
                '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":%d}}' % 10 ** 400,
                '{"type":"system","subtype":"api_retry","error":"overloaded","attempt":1,"max_retries":2,"retry_delay_ms":%d}' % 10 ** 400,
                cl_result()]
        _, em, res = drive_lines(claude.Adapter(), recs)
        self.assertEqual([e["retry_at"] for e in em.of("error")], [None, None])
        self.assertEqual(res["status"], "completed")
        recs = self.pi_run('{"type":"auto_retry_start","attempt":1,"maxAttempts":3,"delayMs":%d,"errorMessage":"529 overloaded"}' % 10 ** 400,
                           self.pi_msg({"input": 1, "output": 1}))
        _, em, res = drive_lines(pi.Adapter(), recs)
        self.assertEqual([e["retry_at"] for e in em.of("error")], [None])
        self.assertEqual(res["status"], "completed")

    def test_claude_absurdly_nested_record_does_not_crash(self):
        _, em, res = drive_lines(claude.Adapter(), [CL_INIT, "[" * 200000, cl_result()])
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(em.raws), 3)

    def test_claude_unexpected_arithmetic_error_in_handler_becomes_error_event(self):
        a = claude.Adapter()
        with mock.patch.object(claude.Adapter, "assistant", side_effect=OverflowError("boom")):
            _, em, res = drive_lines(a, [CL_INIT, '{"type":"assistant","message":{"content":[]}}', cl_result()])
        self.assertEqual([e["class"] for e in em.of("error")], [UNKNOWN])
        self.assertEqual(res["status"], "completed")

    def pi_msg(self, usage, **kw):
        m = {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "stopReason": "stop", "usage": usage}
        m.update(kw)
        return {"type": "message_end", "message": m}

    def pi_run(self, *middle):
        return [{"id": "qrt-state", "type": "response", "command": "get_state", "success": True,
                 "data": {"sessionId": "pi-sess-123"}}, {"type": "agent_start"}] + list(middle) + [
            {"type": "agent_end", "messages": [], "willRetry": False}, {"type": "agent_settled", "aborted": False}]

    def test_pi_resume_checks_exact_session_before_sending_prompt(self):
        lines = self.pi_run(self.pi_msg({}))
        proc = FakeProc([json.dumps(line) for line in lines])
        result = pi.Adapter().drive(proc, spec(resume_id="pi-sess-123"), Emit(), threading.Event())
        self.assertEqual([m["type"] for m in proc.stdin.records()], ["get_state", "prompt"])
        self.assertEqual(result["native_session_id"], "pi-sess-123")

        proc = FakeProc([json.dumps(line) for line in lines])
        em = Emit()
        result = pi.Adapter().drive(proc, spec(resume_id="pi-sess"), em, threading.Event())
        self.assertEqual([m["type"] for m in proc.stdin.records()], ["get_state"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual([e["class"] for e in em.of("error")], ["policy_violation"])

    def test_pi_infinite_nan_and_huge_usage_is_normalized(self):
        raw = ('{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"hi"}],'
               '"stopReason":"stop","usage":{"input":1e999,"output":1e30,"cacheRead":NaN,"cacheWrite":-3,'
               '"cost":{"total":1e999}}}}')
        _, em, res = drive_lines(pi.Adapter(), self.pi_run(raw))
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["result_text"], "hi")
        (u,) = em.of("usage")
        self.assert_finite_usage(u)
        self.assertEqual((u["input"], u["cache"]), (0, 0))
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], [UNKNOWN])
        self.assertIn("usage", errs[0]["message"])

    def test_pi_huge_int_cost_drops_only_that_value_and_run_completes(self):
        bad = {"input": 10 ** 400, "output": 3, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 10 ** 400}}
        good = {"input": 5, "output": 4, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0.25}}
        _, em, res = drive_lines(pi.Adapter(), self.pi_run(self.pi_msg(bad), self.pi_msg(good)))
        self.assertEqual(res["status"], "completed")
        (u,) = em.of("usage")
        self.assertEqual((u["input"], u["output"], u["cost_usd"]), (5, 7, 0.25))
        errs = em.of("error")
        self.assertEqual([e["class"] for e in errs], [UNKNOWN])  # reported once per session
        self.assertIn("cost.total", errs[0]["message"])

    def test_pi_accumulating_huge_int_costs_cannot_overflow(self):
        # Each int converts to float on its own; their int sum would not, so the accumulator must stay a float.
        big = {"input": 1, "output": 1, "cost": {"total": 10 ** 308}}
        _, em, res = drive_lines(pi.Adapter(), self.pi_run(self.pi_msg(big), self.pi_msg(big)))
        self.assertEqual(res["status"], "completed")
        (u,) = em.of("usage")
        self.assert_finite_usage(u)
        self.assertEqual((u["input"], u["output"]), (2, 2))

    def test_pi_accumulated_usage_cannot_overflow(self):
        big = {"input": INT64, "output": 1, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 1e308}}
        _, em, res = drive_lines(pi.Adapter(), self.pi_run(self.pi_msg(big), self.pi_msg(big)))
        (u,) = em.of("usage")
        self.assert_finite_usage(u)
        self.assertEqual(res["status"], "completed")

    def test_pi_oversized_retry_delay_gives_no_retry_at(self):
        recs = self.pi_run('{"type":"auto_retry_start","attempt":1,"maxAttempts":3,"delayMs":1e999,"errorMessage":"529 overloaded"}',
                           '{"type":"auto_retry_start","attempt":2,"maxAttempts":3,"delayMs":1e300,"errorMessage":"529 overloaded"}',
                           self.pi_msg({"input": 1, "output": 1}))
        _, em, res = drive_lines(pi.Adapter(), recs)
        self.assertEqual([(e["class"], e["retry_at"]) for e in em.of("error")], [("unavailable", None)] * 2)
        self.assertEqual(res["status"], "completed")

    def test_pi_unexpected_arithmetic_error_in_handler_becomes_error_event(self):
        with mock.patch.object(pi.Adapter, "message_end", side_effect=OverflowError("boom")):
            _, em, res = drive_lines(pi.Adapter(), self.pi_run(self.pi_msg({"input": 1})))
        self.assertEqual([e["class"] for e in em.of("error")], [UNKNOWN])
        self.assertIsNotNone(res)  # settled still arrives; no crash


CLAUDE_CHILD = r'''
import json, sys
json.loads(sys.stdin.readline())
print(json.dumps({"type": "system", "subtype": "init", "session_id": "cccccccc-1111-4222-8333-dddddddddddd"}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    if m.get("type") == "control_request" and m["request"]["subtype"] == "interrupt":
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "interrupted"}), flush=True)
        break
for _ in sys.stdin:  # exit only on stdin EOF, like claude
    pass
'''

PI_CHILD = r'''
import json, sys
prompt = json.loads(sys.stdin.readline())
print(json.dumps({"id": "qrt-prompt", "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}}), flush=True)
print(json.dumps({"type": "agent_start"}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "got:" + prompt["message"]}], "usage": {}}}), flush=True)
for line in sys.stdin:
    if json.loads(line).get("type") == "abort":
        print(json.dumps({"type": "agent_end", "messages": [], "willRetry": False}), flush=True)
        print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
        break
for _ in sys.stdin:
    pass
'''


class RealPipeCancelTests(unittest.TestCase):
    """In-band cancellation over real pipes, driven from two threads exactly like the supervisor does."""

    def roundtrip(self, adapter, child, ready):
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", child], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                universal_newlines=True, encoding="utf-8", bufsize=1)
        em, cancel_ev, box = Emit(), threading.Event(), {}
        t = threading.Thread(target=lambda: box.update(res=adapter.drive(proc, spec(), em, cancel_ev)), daemon=True)
        t.start()
        try:
            for _ in range(200):
                if ready(em):
                    break
                t.join(0.05)
            self.assertTrue(ready(em), em.events)
            cancel_ev.set()
            adapter.cancel(proc)
            t.join(15)
            self.assertFalse(t.is_alive(), "drive did not return after cancel")
            self.assertEqual(proc.wait(10), 0)  # exited by itself: stdin EOF after the result, no signal needed
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            t.join(5)
            if not t.is_alive():
                proc.stdin.close()
                proc.stdout.close()
        return box.get("res"), em

    def test_claude_interrupt_roundtrip(self):
        res, em = self.roundtrip(claude.Adapter(), CLAUDE_CHILD, lambda e: e.of("session.started"))
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["result_text"], "interrupted")
        self.assertEqual(res["native_session_id"], "cccccccc-1111-4222-8333-dddddddddddd")

    def test_pi_abort_roundtrip(self):
        res, em = self.roundtrip(pi.Adapter(), PI_CHILD, lambda e: e.of("text"))
        self.assertEqual(em.of("text")[0]["text"], "got:" + PROMPT)
        self.assertEqual(res["status"], "failed")  # aborted runs are never "completed"


def fake_binary(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class ProbeTests(unittest.TestCase):
    def probe(self, adapter, binary, version_body, cfg_var, cred_file, with_creds):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as cfg:
            bindir = os.path.join(d, "bin")
            os.mkdir(bindir)
            fake_binary(bindir, binary, version_body)
            if with_creds:
                with open(os.path.join(cfg, cred_file), "w") as f:
                    f.write('{"token":"x"}')
            with mock.patch.dict(os.environ, {"PATH": bindir, cfg_var: cfg}):
                out = adapter.probe()
            return out, bindir

    def test_claude_probe_parses_version_and_auth(self):
        out, bindir = self.probe(claude.Adapter(), "claude", 'echo "2.1.332 (Claude Code)"', "CLAUDE_CONFIG_DIR",
                                 ".credentials.json", True)
        self.assertEqual(out, {"binary": os.path.join(bindir, "claude"), "version": "2.1.332", "auth": "ok", "usable": True})
        out, _ = self.probe(claude.Adapter(), "claude", 'echo "2.1.332 (Claude Code)"', "CLAUDE_CONFIG_DIR",
                            ".credentials.json", False)
        self.assertEqual(out["auth"], "missing")

    def test_pi_probe_parses_version_and_auth(self):
        out, bindir = self.probe(pi.Adapter(), "pi", 'echo "1.7.0"', "PI_CODING_AGENT_DIR", "auth.json", True)
        self.assertEqual(out, {"binary": os.path.join(bindir, "pi"), "version": "1.7.0", "auth": "ok", "usable": True})
        out, _ = self.probe(pi.Adapter(), "pi", 'echo "1.7.0"', "PI_CODING_AGENT_DIR", "auth.json", False)
        self.assertEqual(out["auth"], "missing")

    def test_probe_garbage_version_and_failing_binary(self):
        out, _ = self.probe(claude.Adapter(), "claude", 'echo "no digits here"', "CLAUDE_CONFIG_DIR", ".credentials.json", True)
        self.assertIsNone(out["version"])
        out, _ = self.probe(pi.Adapter(), "pi", "exit 3", "PI_CODING_AGENT_DIR", "auth.json", True)
        self.assertIsNone(out["version"])

    def test_claude_below_min_version_is_unusable_unsupported(self):
        for ver in ("2.1.258", "2.0.999", "1.99.99"):
            out, _ = self.probe(claude.Adapter(), "claude", 'echo "%s (Claude Code)"' % ver, "CLAUDE_CONFIG_DIR",
                                ".credentials.json", True)
            self.assertEqual(out["version"], ver)
            self.assertIs(out["usable"], False, ver)
            self.assertEqual(out["class"], "unsupported", ver)
            self.assertIn(claude.MIN_VERSION, out["reason"])
            self.assertEqual(out["auth"], "ok")  # still reported

    def test_claude_min_and_newer_versions_are_usable_numeric_compare(self):
        for ver in ("2.1.259", "2.1.332", "2.1.1000", "2.2.0", "10.0.0"):  # 2.1.1000 > 2.1.259 numerically, not lexically
            out, _ = self.probe(claude.Adapter(), "claude", 'echo "%s"' % ver, "CLAUDE_CONFIG_DIR", ".credentials.json", True)
            self.assertIs(out["usable"], True, ver)
            self.assertNotIn("class", out)

    def test_claude_undeterminable_version_fails_closed(self):
        out, _ = self.probe(claude.Adapter(), "claude", 'echo "no digits here"', "CLAUDE_CONFIG_DIR", ".credentials.json", True)
        self.assertIs(out["usable"], False)
        self.assertEqual(out["class"], "unsupported")

    def test_pi_has_no_enforced_minimum_so_unparsable_version_stays_usable(self):
        self.assertIsNone(pi.Adapter().capabilities()["min_version"])
        out, _ = self.probe(pi.Adapter(), "pi", 'echo "0.0.1"', "PI_CODING_AGENT_DIR", "auth.json", True)
        self.assertIs(out["usable"], True)

    def test_min_version_in_capabilities_matches_enforced_constant(self):
        self.assertEqual(claude.Adapter().capabilities()["min_version"], claude.MIN_VERSION)

    def test_probe_never_sends_a_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "args")
            fake_binary(d, "claude", 'echo "$@" > "%s"; echo 2.1.332' % marker)
            with mock.patch.dict(os.environ, {"PATH": d}):
                claude.Adapter().probe()
            with open(marker) as f:
                self.assertEqual(f.read().strip(), "--version")

    def test_probe_without_binary(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PATH": d}):
            for a in (claude.Adapter(), pi.Adapter()):
                self.assertEqual(a.probe(), {"binary": None, "version": None, "auth": "unknown"})


class StructuredClassTests(unittest.TestCase):
    """Every error event carries a class chosen by the adapter from structured fields; text is a last resort."""

    def classes(self, adapter, harness):
        out = []
        for name in sorted(os.listdir(os.path.join(FIX, harness))):
            if name.endswith(".jsonl"):
                _, em, _ = run_fixture(adapter, harness, name)
                out += [(name, e["class"]) for e in em.of("error")]
        return out

    def test_every_fixture_error_has_a_core_vocabulary_class(self):
        for adapter, harness in ((claude.Adapter(), "claude"), (pi.Adapter(), "pi")):
            got = self.classes(adapter, harness)
            self.assertTrue(got)
            for name, cls in got:
                self.assertIn(cls, events.ERROR_CLASSES, name)

    def test_unknown_is_named_unknown_not_other_when_core_knows_it(self):
        if "unknown" not in events.ERROR_CLASSES:
            self.skipTest("core vocabulary has no `unknown` yet; adapters fall back to `other`")
        self.assertEqual(claude.classify(None, None, "nothing recognisable"), "unknown")
        self.assertEqual(pi.classify("nothing recognisable"), "unknown")

    def test_claude_http_status_beats_misleading_text(self):
        rec = cl_result(is_error=True, result="please retry, network rate limit blah", api_error_status=401)
        _, em, _ = drive_lines(claude.Adapter(), [CL_INIT, rec])
        self.assertEqual([e["class"] for e in em.of("error")], ["auth"])

    def test_claude_result_subtype_beats_misleading_text(self):
        rec = cl_result(subtype="error_max_turns", is_error=True, result="Not logged in, rate limit, 529 overloaded")
        _, em, res = drive_lines(claude.Adapter(), [CL_INIT, rec])
        self.assertEqual([e["class"] for e in em.of("error")], [UNKNOWN])
        self.assertEqual(res["status"], "failed")

    def test_claude_assistant_error_field_beats_misleading_text(self):
        asst = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Please run /login 529"}]},
                "error": "rate_limit"}
        _, em, _ = drive_lines(claude.Adapter(), [CL_INIT, asst, cl_result(is_error=True, result="x")])
        self.assertEqual([e["class"] for e in em.of("error")], ["rate_limit"])

    def test_claude_retry_notice_without_structured_info_is_unknown_not_guessed(self):
        rec = {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 2, "retry_delay_ms": 10,
               "error_message": "overloaded rate limit"}
        _, em, _ = drive_lines(claude.Adapter(), [CL_INIT, rec, cl_result()])
        self.assertEqual([e["class"] for e in em.of("error")], [UNKNOWN])

    def test_classes_never_leave_the_core_vocabulary_even_for_hostile_input(self):
        rec = cl_result(is_error=True, result="x", api_error_status=999999999999999999999)
        _, em, _ = drive_lines(claude.Adapter(), [CL_INIT, '{"type":"assistant","message":{"content":[]},"error":"__proto__"}', rec])
        for e in em.of("error"):
            self.assertIn(e["class"], events.ERROR_CLASSES)


class RegistrationTests(unittest.TestCase):
    def test_adapters_get_returns_real_adapters(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("QUINTET_RT_")}
        with mock.patch.dict(os.environ, env, clear=True):
            c, p = adapters.get("claude"), adapters.get("pi")
        self.assertIsInstance(c, claude.Adapter)
        self.assertIsInstance(p, pi.Adapter)
        self.assertEqual((c.name, p.name), ("claude", "pi"))


if __name__ == "__main__":
    unittest.main()
