"""Unit and E2E tests for V3 DAG/fast-path task orchestration (worktrees, gates, recovery, dag, cli task)."""
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import dag, gates, recovery, supervisor, worktrees  # noqa: E402


def _git(repo, *args):
    r = subprocess.run(
        ["git", "-C", repo] + list(args),
        env=worktrees.clean_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if r.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), r.stderr))
    return r.stdout.strip()


def _commit(repo, rel, content, msg):
    p = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _fake_commit_brief(files_dict, msg, verdict_line=None):
    lines = []
    for rel, content in files_dict.items():
        lines.append("@fake sh python3 -c %s" % json.dumps(
            "import pathlib; p=pathlib.Path(%r); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(%s)"
            % (rel, json.dumps(content))
        ))
    lines.append("@fake sh git add -A")
    lines.append("@fake sh git -c user.name=felix -c user.email=felix@local.invalid commit -qm %s" % json.dumps(msg))
    lines.append("@fake usage 100 25")
    lines.append("@fake result " + (verdict_line or ("done " + msg)))
    return "\n".join(lines)


class GatesAndRecoveryUnitTests(unittest.TestCase):
    def test_find_script_requires_runtime_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = os.path.join(tmp, "project")
            script = os.path.join(project, ".pi", "skills", "verification", "scripts", "check-graph.sh")
            os.makedirs(os.path.dirname(script))
            with open(script, "w", encoding="utf-8"):
                pass
            runtime_root = os.path.join(tmp, "installed-runtime")
            missing = os.path.join(runtime_root, "skills", "verification", "scripts", "check-graph.sh")
            with mock.patch.object(gates, "ROOT_DEFAULT", runtime_root):
                with self.assertRaises(FileNotFoundError) as error:
                    gates.find_script("check-graph.sh", project=project)
            self.assertIn(missing, str(error.exception))

    def test_patterns_overlap_matches_check_graph_rules(self):
        self.assertTrue(gates.patterns_overlap("src/**", "src/a.py"))
        self.assertTrue(gates.patterns_overlap("shared/types/**", "shared/types/error.py"))
        self.assertFalse(gates.patterns_overlap("src/*.py", "src/sub/a.py"))
        self.assertFalse(gates.patterns_overlap("a.py", "b.py"))

    def test_verdict_parsers_strict(self):
        self.assertIsNone(gates.parse_stream_verdict("VERDICT PASS without bindings"))
        v = gates.parse_stream_verdict(
            "notes\nSTREAM api; VERDICT PASS; REF wt/api@1234567; BASE abcdef0; VERIFIED_AGAINST none"
        )
        self.assertEqual(v["stream"], "api")
        self.assertEqual(v["status"], "PASS")
        self.assertEqual(v["verdict_ref"], "wt/api@1234567")
        self.assertEqual(v["verified_against"], {})
        self.assertIsNone(gates.parse_stream_verdict(
            "STREAM api; VERDICT PASS; REF wt/api@1234567; BASE abcdef0; VERIFIED_AGAINST none",
            expected_stream="consumer",
        ))
        jv = gates.parse_join_verdict(
            "JOIN; VERDICT PASS; INTEGRATION_REF integration/t@1234567; BASE abcdef0; INPUT_REFS a=wt/a@1111111,b=wt/b@2222222"
        )
        self.assertEqual(jv["input_refs"], {"a": "wt/a@1111111", "b": "wt/b@2222222"})

    def test_check_read_diff_disjoint_vs_intersecting_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.name", "t")
            _git(repo, "config", "user.email", "t@t")
            c0 = _commit(repo, "shared/types/error.py", "KEY='a'\n", "init")
            c1 = _commit(repo, "other.py", "x=1\n", "other")
            d1 = gates.check_read_diff(repo, ["shared/types/**"], c0, c1)
            self.assertFalse(d1["stale"])
            c2 = _commit(repo, "shared/types/error.py", "KEY='b'\n", "change read")
            d2 = gates.check_read_diff(repo, ["shared/types/**"], c0, c2)
            self.assertTrue(d2["stale"])
            self.assertIn("shared/types/error.py", d2["intersecting"])

    def test_lazy_recovery_zero_db_on_happy_path_and_stagnation_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = recovery.TaskStore(tmp, quintet_root=core.ROOT, retry_limit=8)
            st0 = ts.recovery_status()
            self.assertFalse(st0["initialized"])
            self.assertFalse(os.path.exists(ts.ledger_path))

            # First failure initializes ledger lazily.
            st1 = ts.record_failure("a", "first fail", ["test_fail"], session_id="s1", ref="wt/a@1234567")
            self.assertTrue(os.path.exists(ts.ledger_path))
            self.assertEqual(st1["scopes"]["a"]["state"], "ready")
            self.assertEqual(st1["scopes"]["a"]["remaining"], 8)

            att1, _ = ts.begin_recovery_attempt("a", "edit", "retry 1", session_id="s2")
            ts.record_failure("a", "same fail 1", ["test_fail"], session_id="s2")
            att2, _ = ts.begin_recovery_attempt("a", "edit", "retry 2", session_id="s3")
            st2 = ts.record_failure("a", "same fail 2", ["test_fail"], session_id="s3")
            self.assertEqual(st2["scopes"]["a"]["state"], "change_strategy")
            self.assertEqual(st2["scopes"]["a"]["stagnation"], 2)
            with self.assertRaises(recovery.RecoveryBlocked):
                ts.begin_recovery_attempt("a", "edit", "blocked retry", session_id="s4")

    def test_publish_batches_task_and_attempt_writes_and_reuses_ledger_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = recovery.TaskStore(tmp, quintet_root=core.ROOT)
            ts.record_attempt("a", 1, None, "felix", "felix", None, None)
            connect = ts._connect
            statements = []

            def traced_connect():
                db = connect()
                db.set_trace_callback(statements.append)
                return db

            doc = {"tid": "task-fixture"}
            with mock.patch.object(ts, "_connect", side_effect=traced_connect), mock.patch.object(
                ts, "_run_recovery", wraps=ts._run_recovery,
            ) as recovery_cli:
                with ts.publish(doc) as outcome:
                    outcome.bind_native_session("a", 1, "native-session")
                    outcome.update_attempt("a", 1, "failed")
                    outcome.record_failure("a", "observed failure", ["checks"])
                self.assertEqual(ts.recovery_status(reuse=True)["scopes"]["a"]["state"], "ready")
                self.assertEqual(recovery_cli.call_count, 1)
            self.assertEqual(statements.count("BEGIN IMMEDIATE"), 1)
            row = ts.attempts("a")[0]
            self.assertEqual((row["session_id"], row["status"]), ("native-session", "failed"))


class OrchestratorE2ETests(core.Base):
    pidfd_group_supported = core.SessionTests.pidfd_group_supported

    def setUp(self):
        super().setUp()
        self.default_config()

    def _init_project_repo(self, files=None, name="proj-repo"):
        repo = os.path.join(self.tmp, name)
        os.makedirs(repo, exist_ok=True)
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@t")
        for k, v in (files or {"a.py": "def value(n):\n    return n - 1\n"}).items():
            base = _commit(repo, k, v, "init " + k)
        return repo, _git(repo, "rev-parse", "HEAD")

    def _attach_vera(self, tid, state, sid, check, verdict="PASS"):
        review = next(item for item in state["native_ready"] if item["stream"] == sid and item["stage"] == "vera")
        result = subprocess.run([sys.executable, "-B", "-c", check], cwd=review["worktree"], check=False)
        self.assertEqual(result.returncode == 0, verdict == "PASS")
        bindings = ",".join("%s=%s" % pair for pair in sorted(review["verified_against"].items())) or "none"
        path = os.path.join(self.tmp, "vera-%s.txt" % sid)
        with open(path, "w") as f:
            f.write("STREAM %s; VERDICT %s; REF %s; BASE %s; VERIFIED_AGAINST %s\n"
                    % (sid, verdict, review["ref"], review["base"], bindings))
        return self.rt("task", "attach", tid, sid, "--stage", "vera", "--verdict-file", path)

    def _submit_native_task(self, repo, base, streams):
        self.write_config("claude", {})
        spec_path = os.path.join(self.tmp, "native-task.json")
        with open(spec_path, "w") as f:
            json.dump({"repo": repo, "base": "main@" + base, "streams": streams}, f)
        rc, task = self.rt("task", "submit", "--spec", spec_path)
        self.assertEqual(rc, 0, task)
        return task

    def _verify_native_task(self, task):
        tid = task["task_id"]
        for sid in task["order"]:
            rc, step = self.rt("task", "step", tid)
            self.assertEqual(rc, 0, step)
            stream = step["streams"][sid]
            rel = sid + ".txt"
            _commit(stream["worktree"], rel, sid, "implement " + sid)
            rc, attached = self.rt("task", "attach", tid, sid)
            self.assertEqual(rc, 0, attached)
            rc, step = self.rt("task", "step", tid)
            self.assertEqual(rc, 0, step)
            rc, task = self._attach_vera(tid, step, sid, "assert open(%r).read() == %r" % (rel, sid))
            self.assertEqual(rc, 0, task)
        self.assertEqual(task["status"], "verified")
        return task

    def _verified_native_pair(self, name):
        repo, base = self._init_project_repo(name=name)
        task = self._submit_native_task(repo, base, [
            {"id": sid, "write": [sid + ".txt"], "brief": "Add " + sid + ".txt"} for sid in ("a", "b")
        ])
        return repo, base, self._verify_native_task(task)

    def _attach_join(self, tid, integration, base):
        cwd = integration["worktree"]
        for sid in integration["input_refs"]:
            with open(os.path.join(cwd, sid + ".txt")) as f:
                self.assertEqual(f.read(), sid)
        path = os.path.join(self.tmp, "join.txt")
        inputs = ",".join("%s=%s" % item for item in sorted(integration["input_refs"].items()))
        with open(path, "w") as f:
            f.write("JOIN; VERDICT PASS; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s\n"
                    % (integration["ref"], base, inputs))
        return self.rt("task", "land", tid, "--combined-verdict-file", path)

    def test_resume_uses_runtime_helpers_with_stale_saved_root(self):
        repo, base = self._init_project_repo()
        task = self._submit_native_task(repo, base, [{"id": "a", "write": ["a.txt"], "brief": "Add a.txt"}])
        tid = self._verify_native_task(task)["task_id"]
        tstore = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
        with mock.patch.object(worktrees, "create_integration_worktree", side_effect=RuntimeError("create failed")), \
                mock.patch.object(recovery.TaskStore, "record_failure", side_effect=recovery.RecoveryBlocked("interrupted")):
            rc, interrupted = self.rt("task", "land", tid)
        self.assertEqual((rc, interrupted.get("reason")), (3, "interrupted"))
        doc = tstore.load_task(tid)
        self.assertIn("recovery_outbox", doc)

        old_root = os.path.join(self.tmp, "old-quintet")
        scripts = os.path.join(old_root, "skills", "verification", "scripts")
        os.makedirs(scripts)
        with open(os.path.join(scripts, "check-recovery.py"), "w", encoding="utf-8") as f:
            f.write("raise SystemExit('old check-recovery.py: unrecognized argument --all-scopes')\n")
        with open(os.path.join(scripts, "check-ownership.sh"), "w", encoding="utf-8") as f:
            f.write("echo 'old check-ownership.sh: unrecognized option --clean or --commits' >&2\nexit 2\n")
        doc["quintet_root"] = old_root
        tstore.save_task(tid, doc)

        rc, resumed = self.rt("task", "resume", tid)
        self.assertEqual(rc, 1, resumed)
        self.assertEqual(resumed["integration"]["last_error"], "create failed")
        self.assertEqual(resumed["streams"]["a"]["state"], "verified")
        self.assertEqual(resumed["recovery"]["scopes"]["integration"]["state"], "ready")
        saved = tstore.load_task(tid)
        self.assertNotIn("recovery_outbox", saved)
        self.assertEqual(saved["quintet_root"], old_root)
        rc, landed = self.rt("task", "retry", tid, "integration", "--evidence", "worktree can be created")
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed["status"], "landed")
        self.assertEqual(landed["recovery"]["scopes"]["integration"]["state"], "complete")

    def test_cleanup_only_retry_invalidates_bound_dependents(self):
        repo, base = self._init_project_repo()
        task = self._submit_native_task(repo, base, [
            {"id": "api", "write": ["api.txt", "internal.txt"], "brief": "Add API and internal files"},
            {"id": "hard", "write": ["hard.txt"], "depends": ["api"], "brief": "Use the API"},
            {"id": "reader", "write": ["reader.txt"], "read": ["api.txt"], "read_depends": ["api"],
             "brief": "Read the API"},
            {"id": "disjoint", "write": ["disjoint.txt"], "read": ["internal.txt"], "read_depends": ["api"],
             "brief": "Read internal files"},
        ])
        verified = self._verify_native_task(task)
        tid = verified["task_id"]
        api = verified["streams"]["api"]
        rc, updated = self.rt("task", "retry", tid, "api", "--evidence", "API contract changes")
        self.assertEqual(rc, 0, updated)
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        head = _commit(api["worktree"], "api.txt", "new API", "update API")
        dirty = os.path.join(api["worktree"], "dirty.txt")
        with open(dirty, "w") as f:
            f.write("temporary work")
        rc, failed = self.rt("task", "attach", tid, "api")
        self.assertEqual(rc, 1, failed)
        self.assertEqual(failed["streams"]["api"]["state"], "ownership_failed")
        self.assertEqual(failed["streams"]["api"]["head"], head)
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        os.unlink(dirty)
        rc, updated = self.rt("task", "attach", tid, "api")
        self.assertEqual(rc, 0, updated)
        self.assertEqual(updated["streams"]["api"]["head"], head)
        self.assertEqual(updated["streams"]["hard"]["state"], "stale")
        self.assertEqual(updated["streams"]["reader"]["state"], "stale")
        self.assertEqual(updated["streams"]["disjoint"]["state"], "verified")
        for sid in ("hard", "reader", "disjoint"):
            self.assertEqual(updated["streams"][sid]["verified_against"], {"api": api["ref"]})

    def test_transitive_downstream_staleness_in_three_hop_chain(self):
        repo, base = self._init_project_repo(name="transitive-stale")
        task = self._submit_native_task(repo, base, [
            {"id": "a", "write": ["a.txt"], "brief": "Stream A"},
            {"id": "b", "write": ["b.txt"], "depends": ["a"], "brief": "Stream B"},
            {"id": "c", "write": ["c.txt"], "depends": ["b"], "brief": "Stream C"},
        ])
        verified = self._verify_native_task(task)
        tid = verified["task_id"]
        b_head = verified["streams"]["b"]["head"]
        rc, retried = self.rt("task", "retry", tid, "a", "--evidence", "A changed")
        self.assertEqual(rc, 0, retried)
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        _commit(verified["streams"]["a"]["worktree"], "a.txt", "a v2", "update A")
        rc, updated = self.rt("task", "attach", tid, "a")
        self.assertEqual(rc, 0, updated)
        self.assertEqual(updated["streams"]["b"]["head"], b_head)
        self.assertEqual(updated["streams"]["b"]["state"], "stale")
        self.assertEqual(updated["streams"]["c"]["state"], "stale")
        self.assertIn("invalidated by a", updated["streams"]["c"]["last_error"])

    def test_landed_bindings_revalidated_and_dirty_checkout_can_be_rechecked(self):
        for change in ("dirty", "integration head", "target head"):
            with self.subTest(change=change):
                repo, base, verified = self._verified_native_pair(change)
                tid = verified["task_id"]
                rc, prepared = self.rt("task", "land", tid)
                self.assertEqual(rc, 0, prepared)
                integration = prepared["integration"]
                rc, landed = self._attach_join(tid, integration, base)
                self.assertEqual(rc, 0, landed)
                self.assertEqual(landed["status"], "landed")
                self.assertTrue(landed["approval_required_for_target_merge"])

                cwd = integration["worktree"]
                if change == "dirty":
                    dirty = os.path.join(cwd, "dirty.txt")
                    with open(dirty, "w") as f:
                        f.write("keep this work")
                elif change == "integration head":
                    changed_head = _commit(cwd, "unreviewed.txt", "keep this commit", "unreviewed integration")
                else:
                    changed_head = _commit(repo, "target.txt", "new target", "move target")
                commands = ("resume", "status") if change == "dirty" else ("status", "resume")
                for command in commands:
                    rc, stale = self.rt("task", command, tid)
                    self.assertEqual(rc, 1 if command == "resume" else 0, stale)
                    self.assertEqual(stale["status"], "failed")
                    self.assertFalse(stale["approval_required_for_target_merge"])
                    self.assertEqual(stale["integration"]["status"], "FAIL")
                    self.assertEqual(stale["integration"]["ref"], integration["ref"])
                    self.assertEqual(stale["integration"]["verdict"], landed["integration"]["verdict"])
                    self.assertEqual(stale["recovery"]["scopes"]["integration"]["state"], "ready")
                tstore = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
                self.assertEqual(tstore.attempts("integration")[0]["status"], "completed")
                if change == "dirty":
                    with open(dirty) as f:
                        self.assertEqual(f.read(), "keep this work")
                    os.unlink(dirty)
                    rc, recheck = self.rt("task", "land", tid)
                    self.assertEqual(rc, 0, recheck)
                    self.assertEqual(recheck["status"], "awaiting_combined")
                    self.assertEqual(recheck["integration"]["ref"], integration["ref"])
                    self.assertEqual(recheck["recovery"]["scopes"]["integration"]["state"], "in_flight")
                    rc, recovered = self._attach_join(tid, integration, base)
                    self.assertEqual(rc, 0, recovered)
                    self.assertEqual(recovered["status"], "landed")
                    self.assertEqual(recovered["recovery"]["scopes"]["integration"]["state"], "complete")
                    self.assertEqual([a["status"] for a in tstore.attempts("integration")], ["completed", "completed"])
                elif change == "integration head":
                    self.assertEqual(_git(cwd, "rev-parse", "HEAD"), changed_head)
                else:
                    self.assertEqual(_git(repo, "rev-parse", "main"), changed_head)

    def test_interrupted_assembly_resumes_only_with_reviewed_tree_and_ancestry(self):
        for corruption in (None, "tree", "ancestry", "same candidate by operator"):
            with self.subTest(corruption=corruption):
                _, base, verified = self._verified_native_pair(corruption or "clean restart")
                tid = verified["task_id"]
                apply = worktrees.apply_integration_candidate
                observed = {}

                def interrupt_during_apply(cwd, candidate, *args):
                    if corruption != "same candidate by operator":
                        apply(cwd, candidate, *args)
                    observed.update(worktrees.checkout_info(cwd), candidate=candidate)
                    raise KeyboardInterrupt

                with mock.patch.object(worktrees, "apply_integration_candidate", side_effect=interrupt_during_apply):
                    with self.assertRaises(KeyboardInterrupt):
                        self.rt("task", "land", tid)
                cwd, assembled = observed["worktree"], observed["head"]
                head = assembled
                if corruption == "tree":
                    with open(os.path.join(cwd, "unreviewed.txt"), "w") as f:
                        f.write("should survive reconciliation")
                    _git(cwd, "add", "unreviewed.txt")
                    _git(cwd, "commit", "--amend", "--no-edit")
                    head = _git(cwd, "rev-parse", "HEAD")
                elif corruption == "ancestry":
                    _git(cwd, "commit", "--allow-empty", "-m", "unreviewed commit")
                    head = _git(cwd, "rev-parse", "HEAD")
                elif corruption == "same candidate by operator":
                    head = observed["candidate"]
                    _git(cwd, "reset", "--hard", head)

                rc, resumed = self.rt("task", "resume", tid)
                self.assertEqual(rc, 1 if corruption else 0, resumed)
                self.assertEqual(resumed["status"], "failed" if corruption else "awaiting_combined")
                self.assertFalse(resumed["approval_required_for_target_merge"])
                self.assertEqual(_git(cwd, "rev-parse", "HEAD"), head)
                if corruption:
                    self.assertEqual(resumed["integration"]["status"], "FAIL")
                    self.assertEqual(resumed["integration"]["head"], base)
                    self.assertEqual(resumed["recovery"]["scopes"]["integration"]["state"], "ready")
                    rc, refused = self.rt("task", "land", tid)
                    self.assertEqual(rc, 1, refused)
                    self.assertEqual(_git(cwd, "rev-parse", "HEAD"), head)
                else:
                    self.assertEqual(resumed["integration"]["head"], assembled)
                    rc, prepared = self.rt("task", "land", tid)
                    self.assertEqual(rc, 0, prepared)
                    self.assertEqual(prepared["integration"]["ref"], observed["ref"])
                    rc, landed = self._attach_join(tid, prepared["integration"], base)
                    self.assertEqual(rc, 0, landed)
                    self.assertEqual(landed["status"], "landed")

    def test_native_vera_and_join_handoffs_pin_v2_and_distinct_checks(self):
        repo, base = self._init_project_repo()
        task = self._submit_native_task(repo, base, [
            {"id": "a", "write": ["a.txt"], "brief": "Add a.txt"},
            {"id": "b", "write": ["b.txt"], "brief": "Add b.txt"},
        ])
        tid = task["task_id"]
        rc, pending = self.rt("task", "handoff", tid, "a", "--stage", "vera")
        self.assertEqual(rc, 0, pending)
        self.assertIn("Runtime ownership evidence is unavailable", pending["brief"])
        self.assertNotIn("OWNERSHIP PASS", pending["brief"])

        verified = self._verify_native_task(task)
        rc, stream = self.rt("task", "handoff", tid, "a", "--stage", "vera")
        self.assertEqual(rc, 0, stream)
        self.assertIn("WORKFLOW: v2", stream["brief"])
        self.assertIn("OWNERSHIP PASS: 1 path(s) verified", stream["brief"])
        self.assertIn(verified["streams"]["a"]["ref"], stream["brief"])

        tstore = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
        doc = tstore.load_task(tid)
        doc["streams"]["a"].pop("ownership_evidence")
        tstore.save_task(tid, doc)
        rc, legacy = self.rt("task", "handoff", tid, "a", "--stage", "vera")
        self.assertEqual(rc, 0, legacy)
        self.assertIn("Runtime ownership evidence is unavailable", legacy["brief"])
        self.assertNotIn("check-ownership.sh", legacy["brief"])
        self.assertNotIn("OWNERSHIP PASS", legacy["brief"])
        rc, prepared = self.rt("task", "land", tid)
        self.assertEqual(rc, 0, prepared)
        rc, combined = self.rt("task", "handoff", tid, "--stage", "combined")
        self.assertEqual(rc, 0, combined)
        brief = combined["brief"]
        self.assertIn("WORKFLOW: v2", brief)
        self.assertIn("separate combined checks", brief)
        self.assertIn("check-graph.sh join", brief)
        self.assertIn(prepared["integration"]["ref"], brief)
        for sid, ref in prepared["integration"]["input_refs"].items():
            self.assertIn("%s=%s" % (sid, ref), brief)

    @core.needs_bwrap
    def test_routed_dependent_vera_receives_observed_ownership_without_access_to_source(self):
        repo, base = self._init_project_repo()
        consumer = worktrees.create_worktree(repo, self.home, "hidden", "consumer", base)["worktree"]
        # Host execution can see the consumer worktree; there is no mount hiding it.
        check = ("from pathlib import Path; assert Path(%r).exists(); "
                 "assert [Path(p).read_text() for p in ('api.txt', 'b.txt', 'c.txt')] == ['api', 'b', 'c']"
                 % consumer)
        task = self._submit_native_task(repo, base, [
            {"id": "api", "write": ["api.txt"], "brief": "Implement API"},
            {"id": "consumer", "depends": ["api"], "write": ["b.txt", "c.txt"], "worktree": consumer,
             "route_vera": "runtime", "vera_brief": "@fake sh " + shlex.join([sys.executable, "-B", "-c", check])},
        ])
        self.write_config("claude", {"vera": {"harness": "pi"}})
        tid = task["task_id"]
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        _commit(step["streams"]["api"]["worktree"], "api.txt", "api", "implement API")
        rc, attached = self.rt("task", "attach", tid, "api")
        self.assertEqual(rc, 0, attached)
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        rc, verified = self._attach_vera(tid, step, "api", "assert open('api.txt').read() == 'api'")
        self.assertEqual(rc, 0, verified)
        rc, step = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, step)
        first = _commit(consumer, "b.txt", "b", "implement b")
        head = _commit(consumer, "c.txt", "c", "implement c")
        rc, attached = self.rt("task", "attach", tid, "consumer")
        self.assertEqual(rc, 0, attached)
        ref = attached["streams"]["consumer"]["ref"]
        rc, routed = self.rt("task", "step", tid)
        self.assertEqual(rc, 0, routed)
        review = routed["streams"]["consumer"]["active_session"]
        session = review["session_id"]
        with open(os.path.join(self.state, "sessions", session, "prompt.txt")) as f:
            brief = f.read().split("## Brief\n", 1)[1]
        self.assertNotIn("Confirm mechanical ownership evidence", brief)
        self.assertIn("Observed by the runtime", brief)
        self.assertIn("REF %s and BASE %s" % (ref, base), brief)
        expected_trial = os.path.join(repo, ".wt", tid, ".review", "consumer-2")
        self.assertEqual(review["review_worktree"], expected_trial)
        self.assertIn("CHECKOUT: %s (detached at %s)" % (expected_trial, review["review_candidate"]), brief)
        self.assertIn(verified["streams"]["api"]["ref"], brief)
        script = gates.find_script("check-ownership.sh", quintet_root=core.ROOT)
        argv = ["bash", script, "--repo", consumer, "--base", base, "--head", head,
                "--commits", "--require-changes", "--", "b.txt", "c.txt"]
        self.assertIn("    %s\n    Exit status 0\n    OWNERSHIP PASS: 2 path(s) verified" % shlex.join(argv), brief)
        self.assertEqual(brief.count(script), 1)
        for commit in (head, first):
            self.assertIn("    COMMIT %s OWNERSHIP PASS: 1 path(s) verified" % commit, brief)
        rc, done = self.rt("wait", session, "--timeout", "15")
        self.assertEqual(rc, 0, done)
        self.assertEqual(self.tools(session).get("sh"), "ok")

    @core.needs_bwrap
    def test_single_stream_fast_path_and_approval_boundary(self):
        repo, base = self._init_project_repo({"a.py": "def value(n):\n    return n - 1\n"})
        spec_p = os.path.join(self.tmp, "s1.json")
        with open(spec_p, "w") as f:
            json.dump({
                "repo": repo,
                "base": "main@" + base,
                "verify": False,
                "streams": [{"id": "a", "write": ["a.py"], "brief": _fake_commit_brief({"a.py": "def value(n):\n    return n + 1\n"}, "fix a")}],
            }, f)
        rc, sub = self.rt("task", "submit", "--spec", spec_p)
        self.assertEqual(rc, 0, sub)
        self.assertEqual(sub["mode"], "fast")
        tid = sub["task_id"]
        # Fast path must NOT create plan or recovery.sqlite3.
        tdir = os.path.join(self.state, "tasks", tid)
        self.assertFalse(os.path.exists(os.path.join(tdir, "plan")))
        self.assertFalse(os.path.exists(os.path.join(tdir, "recovery.sqlite3")))

        rc, res = self.rt("task", "run", tid, "--land", "--cleanup", "--timeout", "60")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["status"], "landed")
        self.assertTrue(res["approval_required_for_target_merge"])
        # main branch remains untouched at base; integration branch has fix.
        self.assertEqual(_git(repo, "rev-parse", "main"), base)
        self.assertIn("def value(n):\n    return n + 1", _git(repo, "show", res["integration"]["branch"] + ":a.py"))

    @core.needs_bwrap
    def test_dag_mixed_native_and_runtime_with_vera_attach_and_stale_reads(self):
        repo, base = self._init_project_repo({
            "a.py": "KEY = 'old'\n",
            "shared/types.py": "KEY = 'old'\n",
            "b.py": "raise NotImplementedError\n",
            "c.py": "def value(n):\n    return n\n",
        })
        # Make vera native while felix stays runtime (pi).
        self.write_config("claude", {"felix": {"harness": "pi"}})
        spec_p = os.path.join(self.tmp, "dag.json")
        with open(spec_p, "w") as f:
            json.dump({
                "repo": repo,
                "base": "main@" + base,
                "streams": [
                    {
                        "id": "api",
                        "write": ["a.py", "shared/types.py"],
                        "brief": _fake_commit_brief({"shared/types.py": "KEY = 'errorCode'\n"}, "update key"),
                    },
                    {
                        "id": "consumer",
                        "write": ["b.py"],
                        "read": ["shared/**"],
                        "read_depends": ["api"],
                        "brief": _fake_commit_brief({"b.py": "from shared.types import KEY\n"}, "use key"),
                    },
                    {
                        "id": "ind",
                        "write": ["c.py"],
                        "brief": _fake_commit_brief({"c.py": "def value(n):\n    return n * 3\n"}, "ind value"),
                    },
                ],
            }, f)
        rc, sub = self.rt("task", "submit", "--spec", spec_p)
        self.assertEqual(rc, 0, sub)
        self.assertEqual(sub["mode"], "dag")
        tid = sub["task_id"]

        # Step 1: root runtime Felixes (api, ind) run; vera is native so pauses at vera_awaiting_native.
        rc, res1 = self.rt("task", "run", tid, "--timeout", "60")
        self.assertEqual(rc, 0, res1)
        self.assertEqual(res1["status"], "awaiting_native")
        self.assertEqual(res1["streams"]["api"]["state"], "vera_awaiting_native")
        self.assertEqual(res1["streams"]["ind"]["state"], "vera_awaiting_native")
        self.assertEqual(res1["streams"]["consumer"]["state"], "pending")

        rc, err = self.rt("task", "attach", tid, "api", "--stage", "vera", "--verdict", "PASS")
        self.assertEqual(rc, 2, err)
        root_checks = {"api": "from shared.types import KEY; assert KEY == 'errorCode'",
                       "ind": "from c import value; assert value(7) == 21"}
        for sid, check in root_checks.items():
            rc, att_res = self._attach_vera(tid, res1, sid, check)
            self.assertEqual(rc, 0, att_res)

        # Now consumer becomes ready -> runs runtime Felix -> awaits native Vera!
        rc, hand = self.rt("task", "handoff", tid, "consumer", "--stage", "felix")
        self.assertEqual(rc, 0, hand)
        self.assertIn("api (read_depends): REF=" + res1["streams"]["api"]["ref"], hand["brief"])

        rc, res2 = self.rt("task", "run", tid, "--timeout", "60")
        self.assertEqual(rc, 0, res2)
        self.assertEqual(res2["streams"]["consumer"]["state"], "vera_awaiting_native")
        rc, res3 = self._attach_vera(tid, res2, "consumer", "from b import KEY; assert KEY == 'errorCode'")
        self.assertEqual(rc, 0, res3)
        self.assertEqual(res3["status"], "verified")

        patch = os.path.join(self.tmp, "api-v2.txt")
        with open(patch, "w") as f:
            f.write(_fake_commit_brief({"shared/types.py": "KEY = 'errorCode2'\n"}, "api v2"))
        rc, retried = self.rt("task", "retry", tid, "api", "--evidence", "change API key", "--brief", patch)
        self.assertEqual(rc, 0, retried)
        rc, res4 = self.rt("task", "run", tid, "--timeout", "60")
        self.assertEqual(rc, 0, res4)
        self.assertEqual(res4["streams"]["consumer"]["state"], "stale")
        self.assertEqual(res4["streams"]["ind"]["state"], "verified")
        self.assertEqual(res4["recovery"]["scopes"]["consumer"]["state"], "ready")
        rc, res5 = self._attach_vera(tid, res4, "api", "from shared.types import KEY; assert KEY == 'errorCode2'")
        self.assertEqual(rc, 0, res5)
        rc, res6 = self.rt("task", "run", tid, "--timeout", "60")
        self.assertEqual(rc, 0, res6)
        self.assertEqual(res6["streams"]["consumer"]["state"], "vera_awaiting_native")
        rc, verified = self._attach_vera(tid, res6, "consumer", "from b import KEY; assert KEY == 'errorCode2'")
        self.assertEqual(rc, 0, verified)
        self.assertEqual(verified["recovery"]["scopes"]["consumer"]["state"], "complete")
        rc, rejected = self.rt("task", "land", tid, "--integration-branch", verified["streams"]["api"]["branch"])
        self.assertEqual(rc, 2, rejected)
        rc, prepared = self.rt("task", "land", tid)
        self.assertEqual(rc, 0, prepared)
        self.assertEqual(prepared["status"], "awaiting_combined")
        self.assertFalse(prepared["approval_required_for_target_merge"])
        integration = prepared["integration"]
        inputs = ",".join("%s=%s" % pair for pair in sorted(integration["input_refs"].items()))
        verdict = os.path.join(self.tmp, "combined.txt")
        with open(verdict, "w") as f:
            f.write("JOIN; VERDICT PASS; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s\n"
                    % (integration["ref"], base, inputs.replace(verified["streams"]["api"]["ref"], "wrong@1234567")))
        rc, rejected = self.rt("task", "land", tid, "--combined-verdict-file", verdict)
        self.assertEqual(rc, 1, rejected)
        self.assertIn("bindings", rejected["integration"]["last_error"])
        rc, prepared = self.rt("task", "land", tid)
        self.assertEqual(rc, 0, prepared)
        self.assertEqual(prepared["integration"]["ref"], integration["ref"])
        subprocess.run([sys.executable, "-B", "-c", "from b import KEY; from c import value; assert (KEY,value(2)) == ('errorCode2',6)"],
                       cwd=integration["worktree"], check=True)
        with open(verdict, "w") as f:
            f.write("JOIN; VERDICT PASS; INTEGRATION_REF %s; BASE %s; INPUT_REFS %s\n"
                    % (integration["ref"], base[:12], inputs))
        rc, landed = self.rt("task", "land", tid, "--combined-verdict-file", verdict)
        self.assertEqual(rc, 0, landed)
        self.assertEqual(landed["status"], "landed")
        self.assertEqual(landed["integration"]["verdict"]["verdict_base"], base[:12])
        self.assertEqual(landed["recovery"]["scopes"]["integration"]["state"], "complete")
        self.assertEqual(_git(repo, "rev-parse", "main"), base)

    @core.needs_bwrap
    def test_ownership_violation_caught_and_resume_reconciles_sigkill(self):
        repo, base = self._init_project_repo({"a.py": "def value(n):\n    return n - 1\n"})
        spec_p = os.path.join(self.tmp, "s_own.json")
        with open(spec_p, "w") as f:
            json.dump({
                "repo": repo,
                "base": "main@" + base,
                "verify": False,
                "streams": [{"id": "a", "write": ["a.py"], "brief": _fake_commit_brief({"stray.txt": "bad\n"}, "unowned")}],
            }, f)
        tid = self.rt("task", "submit", "--spec", spec_p)[1]["task_id"]
        rc, res = self.rt("task", "run", tid, "--no-auto-retry", "--timeout", "60")
        self.assertEqual(rc, 1)
        self.assertEqual(res["streams"]["a"]["state"], "ownership_failed")
        self.assertTrue(res["recovery"]["initialized"])
        self.assertEqual(res["recovery"]["scopes"]["a"]["state"], "ready")

        # Test task resume reconciling a SIGKILLed supervisor mid-flight.
        spec2_p = os.path.join(self.tmp, "s_res.json")
        with open(spec2_p, "w") as f:
            json.dump({
                "repo": repo,
                "base": "main@" + base,
                "verify": False,
                "streams": [{"id": "b", "write": ["b.py"], "brief": "@fake sleep 60"}],
            }, f)
        tid2 = self.rt("task", "submit", "--spec", spec2_p)[1]["task_id"]
        st_step = self.rt("task", "step", tid2)[1]
        sid = st_step["dispatched"][0]["session"]
        child = core.until(lambda: self.meta(sid).get("child_pid"), what="child_pid")
        automatic = self.pidfd_group_supported(child)
        sup = self.meta(sid)["supervisor"]["pid"]
        os.kill(sup, signal.SIGKILL)
        core.until(lambda: not core.pid_alive(sup), what="supervisor gone")
        if not automatic:
            core.until(lambda: not supervisor._group_alive(child), what="orphan exiting on stdin EOF")

        rc, res2 = self.rt("task", "resume", tid2)
        self.assertEqual(rc, 1, res2)
        self.assertEqual(res2["streams"]["b"]["state"], "failed")
        self.assertTrue(res2["recovery"]["initialized"])
        self.assertEqual(res2["recovery"]["scopes"]["b"]["state"], "ready")

    def test_task_submit_timeout_zero_and_worker_status_guard(self):
        repo, base = self._init_project_repo({"a.py": "x = 1\n"})
        brief = self.brief("do work")
        rc, bad = self.rt("task", "submit", "--repo", repo, "--base", "main@" + base,
                          "--brief", brief, "--owned", "a.py", "--timeout", "-1")
        self.assertEqual(rc, 2, bad)
        rc, ok = self.rt("task", "submit", "--repo", repo, "--base", "main@" + base,
                         "--brief", brief, "--owned", "a.py", "--timeout", "0")
        self.assertEqual(rc, 0, ok)
        tid = ok["task_id"]
        tstore = recovery.TaskStore(os.path.join(self.state, "tasks", tid))
        self.assertEqual(tstore.load_task(tid)["timeout"], 0.0)
        with mock.patch.dict(os.environ, {"QUINTET_WORKER": "1"}):
            rc_guard, blocked = self.rt("task", "status", tid)
            self.assertEqual(rc_guard, 3, blocked)
            self.assertIn("QUINTET_WORKER", blocked["reason"])


if __name__ == "__main__":
    unittest.main()
