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


if __name__ == "__main__":
    unittest.main()
