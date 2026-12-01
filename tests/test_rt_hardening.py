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


class WritebackCompareAndSwapTests(core.Base):
    """Fix 2: credential write-back uses compare-and-swap under a per-account flock and refuses refresh conflicts."""

    def setUp(self):
        super().setUp()
        from quintet_rt import adapters
        self.cred = adapters.base.CredSpec("X_HOME", None, ("auth.json",), ())
        self.acct = os.path.join(self.tmp, "acct")
        os.makedirs(self.acct)
        with open(os.path.join(self.acct, "auth.json"), "w") as f:
            f.write('{"token": "v1"}')

    def test_second_refresh_from_same_seed_is_refused_and_keeps_newer_destination(self):
        s1 = os.path.join(self.tmp, "s1")
        s2 = os.path.join(self.tmp, "s2")
        h1, src1, seed1 = policy.seed_scratch(s1, self.cred, self.acct)
        h2, src2, seed2 = policy.seed_scratch(s2, self.cred, self.acct)
        with open(os.path.join(h1, "auth.json"), "w") as f:
            f.write('{"token": "v2"}')
        with open(os.path.join(h2, "auth.json"), "w") as f:
            f.write('{"token": "v3"}')
        ref1, ref2 = [], []
        self.assertEqual(policy.writeback(h1, src1, self.cred, seed1, ref1), ["auth.json"])
        self.assertEqual(ref1, [])
        self.assertEqual(policy.writeback(h2, src2, self.cred, seed2, ref2), [])
        self.assertEqual(len(ref2), 1)
        self.assertIn("refresh conflict", ref2[0])
        with open(os.path.join(self.acct, "auth.json")) as f:
            self.assertEqual(f.read(), '{"token": "v2"}')

    def test_destination_created_or_deleted_after_seeding_is_refresh_conflict(self):
        empty_acct = os.path.join(self.tmp, "empty-acct")
        os.makedirs(empty_acct)
        s1, s2 = os.path.join(self.tmp, "c1"), os.path.join(self.tmp, "c2")
        h1, src1, seed1 = policy.seed_scratch(s1, self.cred, empty_acct)
        h2, src2, seed2 = policy.seed_scratch(s2, self.cred, empty_acct)
        with open(os.path.join(h1, "auth.json"), "w") as f:
            f.write('{"token": "first"}')
        with open(os.path.join(h2, "auth.json"), "w") as f:
            f.write('{"token": "second"}')
        self.assertEqual(policy.writeback(h1, src1, self.cred, seed1, []), ["auth.json"])
        ref = []
        self.assertEqual(policy.writeback(h2, src2, self.cred, seed2, ref), [])
        self.assertIn("refresh conflict", ref[0])
        with open(os.path.join(empty_acct, "auth.json")) as f:
            self.assertEqual(f.read(), '{"token": "first"}')

        # Deleting the seeded file externally also triggers a conflict instead of silently recreating it.
        s3 = os.path.join(self.tmp, "d1")
        h3, src3, seed3 = policy.seed_scratch(s3, self.cred, self.acct)
        os.remove(os.path.join(self.acct, "auth.json"))
        with open(os.path.join(h3, "auth.json"), "w") as f:
            f.write('{"token": "v4"}')
        ref3 = []
        self.assertEqual(policy.writeback(h3, src3, self.cred, seed3, ref3), [])
        self.assertIn("refresh conflict", ref3[0])
        self.assertFalse(os.path.exists(os.path.join(self.acct, "auth.json")))

    @core.needs_bwrap
    def test_concurrent_sessions_surface_refresh_conflict_event_without_clobbering(self):
        self.write_config("claude", {"vera": {"harness": "pi", "account": self.acct}}, where="global")
        cwd = self.cwd()
        sid1 = self.dispatch("vera", '@fake ignore 0.6\n@fake put /tmp/qhome/auth.json {"token": "from-s1"}', cwd)
        sid2 = self.dispatch("vera", '@fake ignore 1.6\n@fake put /tmp/qhome/auth.json {"token": "from-s2"}', cwd)
        self.assertEqual(self.rt("wait", sid1, sid2, "--timeout", 30)[0], 0)
        with open(os.path.join(self.acct, "auth.json")) as f:
            self.assertEqual(f.read(), '{"token": "from-s1"}')
        errs2 = [e for e in self.evs(sid2) if e["type"] == "error"]
        self.assertTrue(any(e["class"] == "policy_violation" and "refresh conflict" in e["message"] for e in errs2), errs2)


class WorktreeLeaseCrossStateDirTests(core.Base):
    """Fix 3: the worktree lease lives in the git common dir and is independent of QUINTET_STATE_DIR."""

    @core.needs_bwrap
    @core.needs_git
    def test_same_worktree_across_two_state_dirs_with_disjoint_owned_is_blocked(self):
        self.default_config()
        _, wt1, wt2 = self.git_worktrees()
        wt1_link = os.path.join(self.tmp, "wt1-link")
        os.symlink(wt1, wt1_link)
        state2 = os.path.join(self.tmp, "state2")

        sid1 = self.dispatch("felix", "@fake sleep 1.5\n@fake text first", wt1, "--owned", "dir-a/**")
        core.until(lambda: self.meta(sid1)["status"] == "running" and self.meta(sid1).get("child_pid"), what="running")
        with mock.patch.dict(os.environ, {"QUINTET_STATE_DIR": state2}):
            code, data = self.rt("dispatch", "felix", "--cwd", wt1_link, "--owned", "dir-b/**",
                                 "--brief", self.brief("@fake text second"))
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "blocked")
        self.assertIn("duplicate dispatch", data["reason"])

        # A different linked worktree of the same repository with disjoint --owned is still allowed across state dirs.
        with mock.patch.dict(os.environ, {"QUINTET_STATE_DIR": state2}):
            code2, data2 = self.rt("dispatch", "felix", "--cwd", wt2, "--owned", "dir-b/**",
                                   "--brief", self.brief("@fake text other-wt"))
        self.assertEqual(code2, 0, data2)
        self.assertEqual(self.rt("wait", sid1, "--timeout", 30)[0], 0)
        with mock.patch.dict(os.environ, {"QUINTET_STATE_DIR": state2}):
            self.assertEqual(self.rt("wait", data2["session"], "--timeout", 30)[0], 0)
            # Once session 1 has finished, wt1 can be dispatched again from state2.
            code3, data3 = self.rt("dispatch", "felix", "--cwd", wt1, "--owned", "dir-b/**",
                                   "--brief", self.brief("@fake text after-release"))
            self.assertEqual(code3, 0, data3)
            self.assertEqual(self.rt("wait", data3["session"], "--timeout", 30)[0], 0)


class DoctorStrictAndDispatchReadinessTests(core.Base):
    """Fix 6: doctor --strict exits 3 when dispatch_ready is false while default doctor stays unchanged;
    dispatch exits 3 (Blocked) when an adapter executable is missing."""

    @core.needs_bwrap
    def test_doctor_strict_exits_3_when_not_dispatch_ready_and_default_keeps_0(self):
        self.default_config()
        from quintet_rt import adapters
        broken = {"binary": "/x/pi", "version": "1", "auth": "missing", "usable": False, "class": "auth",
                  "reason": "not logged in"}
        with mock.patch.object(adapters.fake.Adapter, "probe", return_value=broken):
            self.assertEqual(self.rt("doctor")[0], 0)
            self.assertEqual(self.rt("doctor", "--json")[0], 0)
            code, data = self.rt("doctor", "--strict", "--json")
            self.assertEqual(code, 3, data)
            self.assertFalse(data["dispatch_ready"])
            self.assertEqual(self.rt("doctor", "--strict")[0], 3)

        # Config error also sets dispatch_ready=False: default exits 0 when sandbox works, --strict exits 3.
        with open(os.path.join(self.project, ".quintet", "runtime.json"), "w") as f:
            f.write('{"version": 1, "main": {"harness": "bogus"}}')
        self.assertEqual(self.rt("doctor")[0], 0)
        self.assertEqual(self.rt("doctor", "--strict")[0], 3)

        # When dispatch_ready is True, --strict exits 0.
        self.default_config()
        usable = {"binary": "/x/pi", "version": "1", "auth": "ok", "usable": True}
        with mock.patch.object(adapters.fake.Adapter, "probe", return_value=usable):
            code, data = self.rt("doctor", "--strict", "--json")
            self.assertEqual((code, data["dispatch_ready"]), (0, True))

    @core.needs_bwrap
    def test_dispatch_fails_fast_with_blocked_when_adapter_executable_missing(self):
        os.environ.pop("QUINTET_RT_FAKE_ADAPTER")
        bwrap_only = os.path.join(self.tmp, "bwrap-only")
        os.makedirs(bwrap_only)
        os.symlink(policy.find_bwrap(), os.path.join(bwrap_only, "bwrap"))
        cwd = self.cwd()
        with mock.patch.dict(os.environ, {"PATH": bwrap_only}):
            for harness in ("claude", "pi", "codex", "agy"):
                main_h = "pi" if harness != "pi" else "claude"
                self.write_config(main_h, {"vera": {"harness": harness}})
                code, data = self.rt("dispatch", "vera", "--cwd", cwd, "--brief", self.brief("hello"))
                self.assertEqual(code, 3, (harness, data))
                self.assertEqual(data["status"], "blocked", (harness, data))
                self.assertIn("not found", data["reason"], (harness, data))
        self.assertEqual(self.rt("status")[1]["sessions"], [])


class AccountIsolationTests(core.Base):
    """Fix 4: project configs may only pick accounts registered globally, and sandbox_argv masks all account dirs."""

    def _write_raw(self, path, doc):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def _tmpfs_targets(self, argv):
        return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--tmpfs"]

    def test_project_unlisted_account_and_project_allowlist_rejected_with_config_error(self):
        from quintet_rt import config
        acct_ok = os.path.join(self.tmp, "acct-ok")
        acct_bad = os.path.join(self.tmp, "acct-bad")
        os.makedirs(acct_ok)
        os.makedirs(acct_bad)
        gpath, ppath = config.config_paths(self.project)

        # No global config: project account is rejected.
        self._write_raw(ppath, {"version": 1, "main": {"harness": "claude"},
                                "agents": {"vera": {"harness": "pi", "account": acct_bad}}})
        with self.assertRaises(config.ConfigError):
            config.load(self.project)
        self.assertEqual(self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))[0], 2)

        # Global config lists acct_ok in bindings: project referencing acct_bad is still rejected, acct_ok passes.
        self._write_raw(gpath, {"version": 1, "main": {"harness": "claude"},
                                "agents": {"iris": {"harness": "codex", "account": acct_ok}}})
        with self.assertRaises(config.ConfigError):
            config.load(self.project)
        self._write_raw(ppath, {"version": 1, "agents": {"vera": {"harness": "pi", "account": acct_ok}}})
        cfg, _ = config.load(self.project)
        self.assertEqual(cfg["agents"]["vera"]["account"], acct_ok)

        # Global config uses `accounts` allow-list (keeping existing v1 globals valid too).
        self._write_raw(gpath, {"version": 1, "accounts": [acct_ok]})
        self._write_raw(ppath, {"version": 1, "main": {"harness": "claude"},
                                "agents": {"vera": {"harness": "pi", "account": acct_ok}}})
        cfg, _ = config.load(self.project)
        self.assertEqual(cfg["agents"]["vera"]["account"], acct_ok)
        self.assertEqual(cfg["accounts"], [acct_ok])

        # Project config cannot declare its own `accounts` allow-list.
        self._write_raw(ppath, {"version": 1, "main": {"harness": "claude"}, "accounts": [acct_bad],
                                "agents": {"vera": {"harness": "pi", "account": acct_bad}}})
        with self.assertRaises(config.ConfigError):
            config.load(self.project)

        # Existing global config without `accounts` validates identically to v1.
        v1 = {"version": 1, "main": {"harness": "claude"}, "agents": {"vera": {"harness": "pi", "account": acct_ok}}}
        self.assertEqual(config.validate(v1)["agents"]["vera"]["account"], acct_ok)

        # Control characters in account path are rejected.
        with self.assertRaises(config.ConfigError):
            config.validate({"version": 1, "main": {"harness": "claude"},
                             "agents": {"vera": {"harness": "pi", "account": "/tmp/a\nb"}}})

    def test_sandbox_argv_masks_own_and_other_role_account_dirs_outside_home(self):
        from quintet_rt import config
        own = os.path.join(self.tmp, "acct-own")
        other = os.path.join(self.tmp, "acct-other")
        extra = os.path.join(self.tmp, "acct-extra")
        inside_home = os.path.join(self.home, ".codex-alt")
        for d in (own, other, extra, inside_home):
            os.makedirs(d)
        with open(os.path.join(own, "auth.json"), "w") as f:
            f.write('{"own": "SECRET_OWN"}')
        with open(os.path.join(other, "auth.json"), "w") as f:
            f.write('{"other": "SECRET_OTHER"}')

        gpath, _ = config.config_paths(self.project)
        self._write_raw(gpath, {
            "version": 1, "main": {"harness": "claude"}, "accounts": [extra],
            "agents": {"vera": {"harness": "pi", "account": own},
                       "iris": {"harness": "codex", "account": other},
                       "nora": {"harness": "codex", "account": inside_home}},
        })
        code, plan = self.rt("plan", "vera", "--cwd", self.cwd(), "--json")
        self.assertEqual(code, 0, plan)
        if plan["sandbox_argv"] is not None:
            masked = self._tmpfs_targets(plan["sandbox_argv"])
            self.assertIn(os.path.realpath(own), masked)
            self.assertIn(os.path.realpath(other), masked)
            self.assertIn(os.path.realpath(extra), masked)
            self.assertNotIn(os.path.realpath(inside_home), masked)  # already under masked HOME

        argv = policy.sandbox_argv("read", self.cwd(), "bwrap", home=self.home,
                                   accounts=[own, other, extra, inside_home])
        masked = self._tmpfs_targets(argv)
        for d in (own, other, extra):
            self.assertIn(os.path.realpath(d), masked)
        self.assertNotIn(os.path.realpath(inside_home), masked)

    @core.needs_bwrap
    def test_worker_cannot_read_other_or_own_account_dir_directly_only_scratch_home(self):
        own = os.path.join(self.tmp, "acct-own")
        other = os.path.join(self.tmp, "acct-other")
        os.makedirs(own)
        os.makedirs(other)
        with open(os.path.join(own, "auth.json"), "w") as f:
            f.write('{"own": "TOKEN_OWN"}')
        with open(os.path.join(own, "extra.txt"), "w") as f:
            f.write("not-allowlisted")
        with open(os.path.join(other, "auth.json"), "w") as f:
            f.write('{"other": "TOKEN_OTHER"}')
        self.write_config("claude", {
            "vera": {"harness": "pi", "account": own},
            "iris": {"harness": "codex", "account": other},
        }, where="global")
        sid = self.run_to_end("vera", "@fake ls /tmp/qhome\n@fake ls %s\n@fake ls %s" % (own, other))
        t = self.texts(sid)
        self.assertIn("ls auth.json", t)   # seeded into /tmp/qhome
        self.assertIn("ls ", t)            # both own and other account dirs appear empty (tmpfs-masked)
        self.assertFalse(any("extra.txt" in x for x in t), t)
        self.assertEqual(t.count("ls "), 2, t)


if __name__ == "__main__":
    unittest.main()
