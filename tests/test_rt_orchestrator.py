"""Unit and E2E tests for V3 DAG/fast-path task orchestration (worktrees, gates, recovery, dag, cli task)."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import dag, gates, recovery, worktrees  # noqa: E402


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


class OrchestratorE2ETests(core.Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def _init_project_repo(self, files=None):
        repo = os.path.join(self.tmp, "proj-repo")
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
        self.assertIn("bindings", rejected["error"])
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
        core.until(lambda: self.meta(sid).get("child_pid"), what="child_pid")
        os.kill(self.meta(sid)["supervisor"]["pid"], signal.SIGKILL)
        core.until(lambda: not core.pid_alive(self.meta(sid)["supervisor"]["pid"]), what="sup dead")

        rc, res2 = self.rt("task", "resume", tid2)
        self.assertEqual(rc, 1)
        self.assertEqual(res2["streams"]["b"]["state"], "failed")
        self.assertTrue(res2["recovery"]["initialized"])
        self.assertEqual(res2["recovery"]["scopes"]["b"]["state"], "ready")


if __name__ == "__main__":
    unittest.main()
