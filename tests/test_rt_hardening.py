"""Regression tests for the runtime hardening round (fake adapters and stubs only: no real harness, no network).

Run: python3 -B -m unittest discover -s tests -p 'test_rt_hardening.py'
"""
import json
import os
import signal
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import events, policy, state, supervisor  # noqa: E402


class _Emit:
    """Stand-in for supervisor.Emitter, enough for _finish."""

    def __init__(self):
        self.errors, self.texts, self.text_cut, self.native = [], [], False, None

    def __call__(self, ev):
        if ev.get("type") == "error":
            self.errors.append(ev["class"])

    def ensure_started(self):
        pass


class _Writer:
    def __init__(self):
        self.out = []

    def write(self, ev):
        self.out.append(ev)


class _Store:
    def __init__(self):
        self.meta = {}

    def update(self, sid, **kw):
        self.meta.update(kw)


class TerminalPrecedenceTests(unittest.TestCase):
    """Fix 5: policy violation(failed) > timeout > cancelled > adapter failed/completed > crashed."""

    def finish(self, result, reason, violated=False, failure=None):
        em, w, st = _Emit(), _Writer(), _Store()
        supervisor._finish(st, "sid", em, w, result, reason, failure, None, violated)
        self.assertEqual(w.out[-1]["status"], st.meta["status"])
        return st.meta["status"], em.errors

    def test_precedence_matrix(self):
        done, bad = {"status": "completed", "result_text": "x"}, {"status": "failed", "result_text": "x"}
        for result, reason, violated, want in [
                (done, None, True, "failed"), (done, "timeout", True, "failed"), (done, "cancelled", True, "failed"),
                (None, None, True, "failed"),
                (done, "timeout", False, "timeout"), (bad, "timeout", False, "timeout"), (None, "timeout", False, "timeout"),
                (done, "cancelled", False, "cancelled"), (bad, "cancelled", False, "cancelled"),
                (None, "cancelled", False, "cancelled"),
                (bad, None, False, "failed"), (done, None, False, "completed"), (None, None, False, "crashed")]:
            self.assertEqual(self.finish(result, reason, violated)[0], want, (result, reason, violated))

    def test_timeout_still_records_its_error_and_crash_its_own(self):
        self.assertIn("timeout", self.finish({"status": "completed"}, "timeout")[1])
        self.assertIn("crash", self.finish(None, None)[1])


class TerminalRaceTests(core.Base):
    """Fix 5, end to end: a harness that finishes while the cancel or timeout is being escalated."""

    def setUp(self):
        super().setUp()
        self.default_config()
        os.environ["QUINTET_RT_GRACE"] = "3"  # the child finishes well inside the grace

    @core.needs_bwrap
    def test_late_completion_during_cancel_escalation_is_cancelled(self):
        sid = self.dispatch("vera", "@fake ignore 1.5\n@fake text finished-anyway")
        core.until(lambda: self.meta(sid)["status"] == "running" and self.meta(sid).get("child_pid"), what="running")
        self.assertEqual(self.rt("cancel", sid)[1]["cancel"], "requested")
        self.assertEqual(self.rt("wait", sid, "--timeout", 30)[0], 1)
        self.assertEqual(self.meta(sid)["status"], "cancelled", self.evs(sid))
        self.assertIn("finished-anyway", self.texts(sid))  # the harness really did complete after the cancel

    @core.needs_bwrap
    def test_late_completion_after_the_timeout_is_timeout(self):
        sid = self.dispatch("vera", "@fake ignore 1.5\n@fake text finished-anyway", None, "--timeout", "0.5")
        self.assertEqual(self.rt("wait", sid, "--timeout", 30)[0], 1)
        self.assertEqual(self.meta(sid)["status"], "timeout", self.evs(sid))
        self.assertIn("finished-anyway", self.texts(sid))
        self.assertIn("timeout", [e["class"] for e in self.evs(sid) if e["type"] == "error"])

    @core.needs_bwrap
    def test_a_session_nobody_stops_still_completes(self):
        sid = self.dispatch("vera", "@fake ignore 0.3\n@fake text ok")
        self.assertEqual(self.rt("wait", sid, "--timeout", 30)[0], 0)
        self.assertEqual(self.meta(sid)["status"], "completed")


class CancelNeverDependsOnProtocolIoTests(core.Base):
    """Fix 1: the REAL claude and pi adapters write their cancel request to the harness stdin under a lock that the
    prompt delivery also holds. A harness that never reads stdin and a prompt larger than the pipe buffer used to
    wedge the supervisor in adapter.cancel(), so SIGTERM/SIGKILL were never sent. The harness here is a stub
    executable on PATH (`exec sleep`): no real harness, no network."""

    def setUp(self):
        super().setUp()
        os.environ.pop("QUINTET_RT_FAKE_ADAPTER")  # use the real adapters, with a stub binary on PATH
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        for name in ("claude", "pi"):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\necho $$ > \"$QRT_STUB_PIDFILE\" 2>/dev/null\nexec sleep 600\n")
            os.chmod(path, 0o755)
        os.environ["PATH"] = self.bin + os.pathsep + os.environ["PATH"]

    def stuck_session(self, harness, mode):
        self.write_config(harness, {"vera": {"harness": harness, "model": None, "effort": "low"}})
        sid = self.dispatch("vera", "x" * (3 << 20), None, *(("--timeout", "1") if mode == "timeout" else ()))
        child = core.until(lambda: self.meta(sid).get("child_pid"), what="child started")
        if mode == "cancel":
            time.sleep(0.5)  # the drive thread is now blocked in the prompt write, holding the adapter write lock
            self.rt("cancel", sid)
        return sid, child

    def check(self, harness, mode, want):
        sid, child = self.stuck_session(harness, mode)
        t0 = time.monotonic()
        code, data = self.rt("wait", sid, "--timeout", 20)
        self.assertNotEqual(code, 124, "supervisor wedged: session never ended (%s)" % data)
        self.assertEqual(self.meta(sid)["status"], want, self.evs(sid))
        self.assertLess(time.monotonic() - t0, 12)  # about 3 * GRACE (0.5 s) plus scheduling slack
        core.until(lambda: not core.pid_alive(child), 5, "the harness process group to be killed")

    @core.needs_bwrap
    def test_claude_timeout_with_a_harness_that_never_reads_stdin(self):
        self.check("claude", "timeout", "timeout")

    @core.needs_bwrap
    def test_claude_cancel_with_a_harness_that_never_reads_stdin(self):
        self.check("claude", "cancel", "cancelled")

    @core.needs_bwrap
    def test_pi_timeout_with_a_harness_that_never_reads_stdin(self):
        self.check("pi", "timeout", "timeout")


if __name__ == "__main__":
    unittest.main()
