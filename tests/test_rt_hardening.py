"""Regression tests for the runtime hardening round (fake adapters and stubs only: no real harness, no network).

Run: python3 -B -m unittest discover -s tests -p 'test_rt_hardening.py'
"""
import errno
import json
import os
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import events, policy, state, supervisor, supervisor_process, supervisor_recovery  # noqa: E402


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
                f.write("#!/bin/sh\n"
                        "if [ \"$1\" = --version ]; then echo 2.1.259; exit 0; fi\n"
                        "echo $$ > \"$QRT_STUB_PIDFILE\" 2>/dev/null\nexec sleep 600\n")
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


class NormalTeardownTests(core.Base):
    def run_writer_with_teardown_failure(self, fail_group):
        _, wt1, wt2 = self.git_worktrees()
        sid = state.new_id()
        store = state.Store(self.state)
        common = policy.git_dirs(wt1)[1]
        store.create(sid, {"id": sid, "status": "starting", "access": "write", "role": "felix", "stream": None,
                           "harness": "codex", "cwd": wt1, "git": {"common": common}, "native_session_id": None,
                           "owned_paths": ["src/**"], "model": None, "effort": None, "timeout": None,
                           "resume_id": None}, "@fake text finished")
        claim = supervisor.claim_owned(common, sid, self.state, ["src/**"], wt1)
        with supervisor.contextlib.ExitStack() as leases:
            fds = supervisor._hold_write_leases(leases, store, sid, common, wt1, "felix", None)
            if fail_group:
                leases.enter_context(mock.patch.object(supervisor, "_group_alive", return_value=True))
                err = policy.Blocked
                message = "process group.*has not stopped"
            else:
                close = os.close

                def fail_close(fd):
                    if fd == fds[1]:
                        raise OSError("injected lease close failure")
                    close(fd)

                # Hand the descriptors to run. Restore the failed descriptor for the competing dispatch check.
                leases.pop_all()
                leases.callback(close, fds[1])
                leases.enter_context(mock.patch.object(os, "close", side_effect=fail_close))
                err, message = OSError, "injected lease close failure"
            with mock.patch.object(signal, "signal"), mock.patch.object(supervisor, "GRACE", 0.05):
                with self.assertRaisesRegex(err, message):
                    supervisor.run(store, sid, lease_fds=fds)
            self.assertEqual(store.read(sid)["status"], "running")
            self.assertNotIn("session.finished", [e["type"] for e in self.evs(sid)])
            with self.assertRaisesRegex(policy.Blocked, "overlaps"):
                supervisor._owned_conflict(store, "replacement", ["src/**"], common)
            self.assertTrue(os.path.isfile(claim))

    @core.needs_git
    def test_stuck_group_prevents_terminal_publication(self):
        self.run_writer_with_teardown_failure(fail_group=True)

    @core.needs_git
    def test_lease_close_failure_does_not_publish_terminal(self):
        self.run_writer_with_teardown_failure(fail_group=False)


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
        auth = {"binary": "/x/pi", "version": "1", "auth": "missing", "usable": False, "class": "auth",
                "reason": "not logged in"}
        with mock.patch.object(adapters.fake.Adapter, "probe", return_value=auth):
            self.assertEqual(self.rt("doctor")[0], 0)
            code, data = self.rt("doctor", "--strict", "--json")
            self.assertEqual((code, data["dispatch_ready"]), (0, True), data)
        broken = {"binary": "", "version": "", "auth": "unknown", "usable": False, "class": "binary",
                  "reason": "not found"}
        with mock.patch.object(adapters.fake.Adapter, "probe", return_value=broken):
            self.assertEqual(self.rt("doctor")[0], 0)
            self.assertEqual(self.rt("doctor", "--json")[0], 0)
            code, data = self.rt("doctor", "--strict", "--json")
            self.assertEqual(code, 3, data)
            self.assertFalse(data["dispatch_ready"])
            self.assertEqual(self.rt("doctor", "--strict")[0], 3)

        # Config error also sets dispatch_ready=False: default exits 0, --strict exits 3.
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
        empty = os.path.join(self.tmp, "empty-bin")
        os.makedirs(empty)
        cwd = self.cwd()
        with mock.patch.dict(os.environ, {"PATH": empty}):
            for harness in ("claude", "pi", "codex", "agy"):
                main_h = "pi" if harness != "pi" else "claude"
                self.write_config(main_h, {"vera": {"harness": harness}})
                code, data = self.rt("dispatch", "vera", "--cwd", cwd, "--brief", self.brief("hello"))
                self.assertEqual(code, 3, (harness, data))
                self.assertEqual(data["status"], "blocked", (harness, data))
                self.assertIn("not found", data["reason"], (harness, data))
        self.assertEqual(self.rt("status")[1]["sessions"], [])


class LaunchValidationTests(core.Base):
    def test_dispatch_probes_once_and_doctor_probes_fresh(self):
        os.environ.pop("QUINTET_RT_FAKE_ADAPTER")
        bindir = self.cwd("bin")
        binary = os.path.join(bindir, "agy")
        calls = os.path.join(self.tmp, "version-calls")
        version = os.path.join(self.tmp, "version")
        with open(version, "w") as f:
            f.write("1.5.20\n")
        with open(binary, "w") as f:
            f.write('#!/bin/sh\nif [ "$1" = --version ]; then\n'
                    '  printf "probe\\n" >> "$QRT_PROBE_CALLS"\n'
                    '  IFS= read -r version < "$QRT_PROBE_VERSION"\n'
                    '  printf "agy %s\\n" "$version"\n  exit 0\nfi\n'
                    'IFS= read -r prompt\n'
                    'printf \'%s\\n\' \'{"event":"result","result":{"status":"SUCCESS","response":"stub"}}\'\n')
        os.chmod(binary, 0o755)
        self.write_config("agy", {"vera": {"harness": "agy", "effort": "low"}})
        with mock.patch.dict(os.environ, {"PATH": bindir, "QRT_PROBE_CALLS": calls, "QRT_PROBE_VERSION": version}):
            sid = self.run_to_end("vera", "hello")
            self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
            with open(calls) as f:
                self.assertEqual(f.read().splitlines(), ["probe"])
            with open(version, "w") as f:
                f.write("1.5.19\n")
            code, report = self.rt("doctor", "--strict", "--json")
            self.assertEqual(code, 3, report)
            self.assertEqual(report["adapters"]["agy"]["probe"]["version"], "1.5.19")
            code, res = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("hello"))
            self.assertEqual(code, 3, res)
            self.assertIn("minimum supported", res["reason"])
            with open(calls) as f:
                self.assertEqual(f.read().splitlines(), ["probe"] * 3)

    def test_doctor_and_plan_report_codex_bypass_policy(self):
        os.environ.pop("QUINTET_RT_FAKE_ADAPTER")
        bindir = self.cwd("bin")
        binary = os.path.join(bindir, "codex")
        with open(binary, "w") as f:
            f.write("#!/bin/sh\nprintf 'codex-cli 0.172.0\\n'\n")
        os.chmod(binary, 0o755)
        self.write_config("codex", {"vera": {"harness": "codex", "permissions": "bypass"},
                                    "iris": {"harness": "codex", "effort": "low"}})
        with mock.patch.dict(os.environ, {"PATH": bindir}):
            code, report = self.rt("doctor", "--strict", "--json")
            self.assertEqual(code, 0, report)
            rows = {row["role"]: row for row in report["matrix"]}
            self.assertEqual((rows["vera"]["permissions"], rows["vera"]["tool_restriction"]), ("bypass", "none"))
            self.assertEqual((rows["iris"]["permissions"], rows["iris"]["tool_restriction"]), ("role", "enforced"))
            self.assertEqual(rows["nora"]["tool_restriction"], "set by host harness")
            code, plan = self.rt("plan", "vera", "--cwd", self.cwd())
            self.assertEqual((code, plan["permissions"], plan["tool_restriction"]), (0, "bypass", "none"))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux procfs")
class GroupLivenessTests(unittest.TestCase):
    def test_zombie_leader_with_remaining_threads_keeps_group_alive(self):
        for threads, expected in ((2, True), (1, False)):
            with self.subTest(threads=threads), tempfile.TemporaryDirectory() as proc_root:
                pid = os.getpid()
                for entry, member, state_char in (("self", pid, "R"), (str(pid), pid, "R"), ("200", 200, "Z")):
                    os.mkdir(os.path.join(proc_root, entry))
                    with open(os.path.join(proc_root, entry, "stat"), "wb") as f:
                        f.write(b"%d (worker \xff)) %s 1 %d %d 0 -1 0 0 0 0 0 0 0 0 0 20 0 %d 0 10\n"
                                % (member, state_char.encode(), member, member, threads))
                with mock.patch.object(os, "killpg") as killpg, mock.patch.object(supervisor_process, "_PROC", proc_root):
                    self.assertEqual(supervisor._group_alive(200), expected)
                killpg.assert_called_once_with(200, 0)

    def test_existing_group_not_visible_in_procfs_is_unconfirmed(self):
        with mock.patch.object(os, "killpg") as killpg:
            with self.assertRaisesRegex(policy.Blocked, "cannot see members of process group"):
                supervisor._group_alive(2 ** 22 + 1)
        self.assertEqual(killpg.call_args_list, [mock.call(2 ** 22 + 1, 0)] * 2)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux pidfd signaling")
class OrphanRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.meta = {"id": "session", "child_pid": 200, "child_token": "1000"}
        self.calls = mock.Mock()
        for module, name, result in (
            (supervisor_recovery, "proc_token", "1000"),
            (os, "pidfd_open", 42),
            (os, "getpgrp", 100),
            (os, "getpgid", 200),
            (os, "getsid", 200),
            (os, "killpg", None),
            (os, "close", None),
            (signal, "pidfd_send_signal", None),
            (select, "poll", mock.Mock()),
            (supervisor, "_group_alive", False),
        ):
            patch = mock.patch.object(module, name, return_value=result, create=True)
            self.calls.attach_mock(patch.start(), name)
            self.addCleanup(patch.stop)
        self.calls.poll.return_value.poll.return_value = []

    def test_orphan_reconciliation_never_signals_reused_pid(self):
        self.calls.proc_token.return_value = "2000"
        supervisor._reconcile_child(self.meta)
        self.calls.pidfd_open.assert_not_called()
        self.calls.pidfd_send_signal.assert_not_called()
        self.calls.killpg.assert_not_called()

    def test_signal_only_through_pidfd_after_verifying_leader(self):
        supervisor._reconcile_child(self.meta)
        self.assertEqual(self.calls.mock_calls[:3],
                         [mock.call.proc_token(200), mock.call.pidfd_open(200), mock.call.proc_token(200)])
        self.calls.getpgid.assert_called_once_with(200)
        self.calls.getsid.assert_called_once_with(200)
        self.calls.poll.return_value.register.assert_called_once_with(42, select.POLLIN)
        self.calls.poll.return_value.poll.assert_called_once_with(0)
        self.calls.pidfd_send_signal.assert_called_once_with(42, signal.SIGKILL, None, 1 << 2)
        self.calls.close.assert_called_once_with(42)
        self.calls.killpg.assert_not_called()

    def test_handle_verification_failure_requires_manual_recovery(self):
        self.calls._group_alive.return_value = True
        for failure in ("reused PID", "wrong group", "wrong session", "exited pidfd target"):
            with self.subTest(failure=failure):
                self.calls.reset_mock()
                self.calls.proc_token.side_effect = ["1000", "2000"] if failure == "reused PID" else None
                self.calls.getpgid.return_value = 100 if failure == "wrong group" else 200
                self.calls.getsid.return_value = 100 if failure == "wrong session" else 200
                self.calls.poll.return_value.poll.return_value = [(42, select.POLLIN)] if failure == "exited pidfd target" else []
                with self.assertRaisesRegex(policy.Blocked, "manually.*retry reconciliation"):
                    supervisor._reconcile_child(self.meta)
                self.calls.close.assert_called_once_with(42)
                self.calls.pidfd_send_signal.assert_not_called()
                self.calls.killpg.assert_not_called()

    def test_kernel_or_policy_rejection_retains_live_orphan_for_manual_recovery(self):
        for error in (errno.EINVAL, errno.EPERM, errno.ESRCH):
            with self.subTest(errno=error):
                self.calls.reset_mock()
                self.calls.pidfd_send_signal.side_effect = OSError(error, os.strerror(error))
                self.calls._group_alive.side_effect = [True, False]
                message = "PIDFD_SIGNAL_PROCESS_GROUP.*6.9.*manually" if error == errno.EINVAL else "manually.*retry reconciliation"
                with self.assertRaisesRegex(policy.Blocked, message):
                    supervisor._reconcile_child(self.meta)
                supervisor._reconcile_child(self.meta)
                self.assertEqual(self.calls.close.call_args_list, [mock.call(42), mock.call(42)])
                self.calls.killpg.assert_not_called()

    def test_missing_pidfd_support_blocks_only_while_group_is_alive(self):
        self.calls._group_alive.side_effect = [True, False]
        with mock.patch.object(os, "pidfd_open", None):
            with self.assertRaisesRegex(policy.Blocked, "Python pidfd signaling is unavailable"):
                supervisor._reconcile_child(self.meta)
            supervisor._reconcile_child(self.meta)
        self.calls.pidfd_send_signal.assert_not_called()
        self.calls.killpg.assert_not_called()

    def test_non_linux_orphan_path_does_not_attempt_pidfd(self):
        self.calls._group_alive.side_effect = [True, False]
        with mock.patch.object(supervisor_recovery, "_linux", return_value=False):
            with self.assertRaisesRegex(policy.Blocked, "requires Linux pidfds.*manually"):
                supervisor._reconcile_child(self.meta)
            supervisor._reconcile_child(self.meta)
        self.calls.proc_token.assert_not_called()
        self.calls.pidfd_open.assert_not_called()
        self.calls.pidfd_send_signal.assert_not_called()
        self.calls.killpg.assert_not_called()

    def test_legacy_ps_harness_token_does_not_prove_pid_reuse(self):
        self.meta["child_token"] = "Thu Dec  3 13:10:05 2026"
        self.calls._group_alive.return_value = True
        with self.assertRaisesRegex(policy.Blocked, "no Linux start-time token.*manually"):
            supervisor._reconcile_child(self.meta)
        self.calls.pidfd_open.assert_not_called()
        self.calls.killpg.assert_not_called()


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux regression host")
class SupervisorCapabilityTests(core.Base):
    def procfs_fixture(self, malformed):
        root = os.path.join(self.tmp, "malformed-proc" if malformed else "missing-proc")
        if malformed:
            os.makedirs(os.path.join(root, "self"), exist_ok=True)
            with open(os.path.join(root, "self", "stat"), "w") as f:
                f.write("bad procfs stat")
        return mock.patch.object(supervisor_process, "_PROC", root)

    def test_dispatch_blocks_before_launch_with_unusable_procfs(self):
        self.default_config()
        for malformed in (False, True):
            with self.subTest(malformed=malformed), self.procfs_fixture(malformed):
                with mock.patch.object(supervisor_process, "launch_supervisor") as launch:
                    code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("hello"))
                self.assertEqual(code, 3, data)
                self.assertIn("Linux procfs is unavailable", data["reason"])
                if malformed:
                    self.assertIn("malformed", data["reason"])
                launch.assert_not_called()
        self.assertEqual(state.Store(self.state).ids(), [])

    @core.needs_git
    def test_unusable_procfs_keeps_ownership_until_group_is_proven_gone(self):
        _, wt, _ = self.git_worktrees()
        common = policy.git_dirs(wt)[1]
        store = state.Store(self.state)
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                sid = state.new_id()
                with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                      start_new_session=True) as child:
                    try:
                        token = state.pid_token(child.pid)
                        self.assertIsNotNone(token)
                        store.create(sid, {"id": sid, "status": "running", "access": "write", "role": "felix",
                                           "harness": "pi", "stream": None, "cwd": wt, "git": {"common": common},
                                           "native_session_id": None, "supervisor": {"pid": 2, "token": None},
                                           "child_pid": child.pid, "child_token": token}, "")
                        claim = supervisor.claim_owned(common, sid, self.state, ["src/**"], wt)
                        killpg = os.killpg
                        with self.procfs_fixture(malformed), mock.patch.object(os, "killpg", wraps=killpg) as signals:
                            with self.assertRaisesRegex(policy.Blocked, "Linux procfs is unavailable.*manually"):
                                supervisor._owned_conflict(store, "replacement", ["src/**"], common)
                            self.assertTrue(os.path.isfile(claim))
                            self.assertEqual(store.read(sid)["status"], "running")
                            self.assertEqual(self.evs(sid), [])
                            self.assertIsNone(child.poll())
                            child.terminate()
                            child.wait(5)
                            supervisor._owned_conflict(store, "replacement", ["src/**"], common)
                            self.assertFalse(os.path.isfile(claim))
                            self.assertEqual(store.read(sid)["status"], "crashed")
                            self.assertEqual(self.evs(sid)[-1]["type"], "session.finished")
                        self.assertEqual(signals.call_args_list, [mock.call(child.pid, 0)] * 2)
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_real_dispatch_and_cancel_with_pidfds_unavailable(self):
        self.check_launch_and_cancel(linux=True)

    def test_real_dispatch_and_cancel_on_simulated_non_linux_posix(self):
        self.check_launch_and_cancel(linux=False)

    def check_launch_and_cancel(self, linux):
        self.default_config()
        boot = ("import os, signal, sys; sys.path.insert(0, sys.argv[1]); "
                "from quintet_rt import supervisor_process; "
                "supervisor_process._linux = lambda: %r; "
                "os.pidfd_open = signal.pidfd_send_signal = None; " % linux) + supervisor.BOOT
        with mock.patch.object(supervisor, "BOOT", boot), \
                mock.patch.object(supervisor_process, "_linux", return_value=linux), \
                mock.patch.object(os, "pidfd_open", None, create=True), \
                mock.patch.object(signal, "pidfd_send_signal", None, create=True):
            sid = self.dispatch("vera", "@fake text ready\n@fake sleep 60")
            core.until(lambda: "ready" in self.texts(sid), what="detached harness output")
            meta = self.meta(sid)
            self.assertEqual(meta["status"], "running")
            self.assertEqual(meta["supervisor"]["token"], supervisor_process.pid_token(meta["supervisor"]["pid"]))
            self.assertEqual(meta["child_token"], supervisor_process.pid_token(meta["child_pid"]))
            with mock.patch.object(os, "kill", wraps=os.kill) as kill:
                self.assertEqual(self.rt("cancel", sid), (0, {"id": sid, "cancel": "requested"}))
                kill.assert_not_called()
            rc, data = self.rt("wait", sid, "--timeout", 10)
            self.assertEqual(rc, 1, data)
            self.assertEqual(self.meta(sid)["status"], "cancelled", self.evs(sid))
            self.assertEqual(self.evs(sid)[-1]["type"], "session.finished")
            with self.assertRaises(ProcessLookupError):
                os.killpg(meta["child_pid"], 0)


class AccountIsolationTests(core.Base):
    """Fix 4: project configs may only pick accounts registered globally. Workers use that host directory."""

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

    def test_plan_points_at_the_host_account_and_does_not_build_a_sandbox(self):
        from quintet_rt import config
        own = os.path.join(self.tmp, "acct-own")
        os.makedirs(own)
        gpath, _ = config.config_paths(self.project)
        self._write_raw(gpath, {
            "version": 1, "main": {"harness": "claude"},
            "agents": {"vera": {"harness": "pi", "account": own}},
        })
        code, plan = self.rt("plan", "vera", "--cwd", self.cwd(), "--json")
        self.assertEqual(code, 0, plan)
        self.assertNotIn("sandbox_argv", plan)
        self.assertEqual(plan["binding"]["account"], own)
        self.assertIn("QUINTET_FAKE_HOME", plan["env_keys"])

    def test_inherited_config_dir_redaction_and_resume_binding(self):
        self.default_config()
        inherited, other = self.cwd("inherited"), self.cwd("other-account")
        token = "INHERITED_AUTH_CANARY"
        auth = os.path.join(inherited, "auth.json")
        with open(auth, "w") as f:
            json.dump({"token": token}, f)
        with mock.patch.dict(os.environ, {"QUINTET_FAKE_HOME": "../inherited"}):
            sid = self.run_to_end("vera", "@fake read " + auth)
            self.assertEqual(self.meta(sid)["config_dir"], inherited)
            self.assertIn("[REDACTED]", "\n".join(self.texts(sid)))
            for name in ("raw.jsonl", "events.jsonl"):
                with open(state.Store(self.state).path(sid, name)) as f:
                    self.assertNotIn(token, f.read())
            code, res = self.rt("resume", sid, "--brief", self.brief("@fake text resumed"))
            self.assertEqual(code, 0, res)
            self.assertEqual(self.rt("wait", res["session"], "--timeout", 20)[0], 0)
        with mock.patch.dict(os.environ, {"QUINTET_FAKE_HOME": other}):
            code, res = self.rt("resume", sid, "--brief", self.brief("@fake text resumed"))
            self.assertEqual(code, 3, res)
            self.assertIn("config directory changed", res["reason"])
            store = state.Store(self.state)
            meta = store.read(sid)
            del meta["config_dir"]
            store.write(sid, meta)
            code, res = self.rt("resume", sid, "--brief", self.brief("@fake text legacy-resume"))
            self.assertEqual(code, 0, res)
            self.assertEqual(self.rt("wait", res["session"], "--timeout", 20)[0], 0)

    def test_resume_rejects_changed_explicit_account(self):
        first, second = self.cwd("first-account"), self.cwd("second-account")
        self.write_config("claude", {"vera": {"harness": "pi", "account": first}}, where="global")
        sid = self.run_to_end("vera", "@fake text start")
        self.write_config("claude", {"vera": {"harness": "pi", "account": second}}, where="global")
        code, res = self.rt("resume", sid, "--brief", self.brief("@fake text resumed"))
        self.assertEqual(code, 3, res)
        self.assertIn("account binding", res["reason"])
        self.assertEqual(state.Store(self.state).ids(), [sid])

    def test_worker_reads_the_host_account_dir_in_place(self):
        own = os.path.join(self.tmp, "acct-own")
        os.makedirs(own)
        with open(os.path.join(own, "auth.json"), "w") as f:
            f.write('{"own": "TOKEN_OWN"}')
        with open(os.path.join(own, "extra.txt"), "w") as f:
            f.write("not-allowlisted")
        self.write_config("claude", {"vera": {"harness": "pi", "account": own}}, where="global")
        with mock.patch.dict(os.environ, {"QUINTET_FAKE_HOME": self.cwd("inherited-account")}):
            sid = self.run_to_end("vera", "@fake env QUINTET_FAKE_HOME\n@fake ls %s\n@fake read %s"
                                  % (own, os.path.join(own, "auth.json")))
        t = "\n".join(self.texts(sid))
        self.assertIn("env QUINTET_FAKE_HOME=%s" % os.path.realpath(own), t)
        self.assertIn("extra.txt", t)  # the host directory is not masked or copied
        self.assertNotIn("TOKEN_OWN", t)
        with open(os.path.join(own, "auth.json")) as f:
            self.assertEqual(f.read(), '{"own": "TOKEN_OWN"}')


if __name__ == "__main__":
    unittest.main()
