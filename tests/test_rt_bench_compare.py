"""Tests for bench/run.py Sampler cleanup and bench/compare_v2_v3.py 3-arm harness."""
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH_EXECUTION = unittest.skipUnless(os.environ.get("QUINTET_BENCH_TESTS") == "1",
                                      "set QUINTET_BENCH_TESTS=1 to run benchmark replays and probes")


def _load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_compare():
    with mock.patch.object(sys, "path", [os.path.join(ROOT, "bench"), *sys.path]):
        return _load_mod("bench_compare", os.path.join(ROOT, "bench", "compare_v2_v3.py"))


class QualificationOfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _source(self, name, personality):
        repo = self.root / name
        repo.mkdir()
        (repo / "PERSONALITY.md").write_text(personality, encoding="utf-8")
        (repo / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (repo / "AGENTS.md").write_text("agents\n", encoding="utf-8")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, env=env)
        subprocess.run(["git", "add", "--", "."], cwd=repo, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", "pin"], cwd=repo, check=True, env=env)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True, env=env)
        return "%s@%s" % (repo, head.stdout.strip())

    def test_personality_plan_pins_profiles_and_rejects_output_inside_source(self):
        script = os.path.join(ROOT, "tests", "personality-eval.py")
        baseline = self._source("baseline", "Name: Denia\n\nBaseline voice.\n")
        candidate = self._source("candidate", "Name: Denia\n\nCandidate voice.\n")
        out = self.root / "plan"
        result = subprocess.run([sys.executable, "-B", script, "prepare", "--baseline", baseline,
                                 "--candidate", candidate, "--condition", "pi=group/free,low",
                                 "--condition", "claude=sonnet,low", "--out", str(out)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads((out / "plan.json").read_text())
        self.assertEqual(plan["planned_sessions"], 4)
        self.assertEqual(plan["planned_user_turns"], 44)
        self.assertEqual({row["id"] for row in plan["scenarios"]}, {
            "casual", "findings", "progress", "dispatch", "blocker", "completion",
            "self_correction", "override", "override_persistence", "override_resume", "worker_leakage"})
        self.assertNotEqual(plan["profiles"]["baseline"]["profile_sha256"],
                            plan["profiles"]["candidate"]["profile_sha256"])
        inside = subprocess.run([sys.executable, "-B", script, "prepare", "--baseline", baseline,
                                 "--candidate", candidate, "--condition", "pi=group/free,low",
                                 "--out", str(Path(baseline.partition("@")[0]) / "inside")],
                                capture_output=True, text=True)
        self.assertEqual(inside.returncode, 2)

    def test_personality_blind_score_keeps_missing_replies_null(self):
        script = os.path.join(ROOT, "tests", "personality-eval.py")
        baseline = self._source("baseline", "Name: Denia\n\nBaseline voice.\n")
        candidate = self._source("candidate", "Name: Denia\n\nCandidate voice.\n")
        plan_dir = self.root / "plan"
        subprocess.run([sys.executable, "-B", script, "prepare", "--baseline", baseline, "--candidate", candidate,
                        "--condition", "pi=group/free,low", "--out", str(plan_dir)], check=True)
        plan = json.loads((plan_dir / "plan.json").read_text())
        capture = {"evidence": "imported", "trials": []}
        for block in plan["blocks"]:
            for arm in block["arm_order"]:
                turns = [{"id": row["id"], "status": "PASS", "text": "observed %s" % row["id"]}
                         for row in plan["scenarios"]]
                if arm == "candidate":
                    turns[-1] = {"id": "worker_leakage", "status": "FAIL", "text": None}
                capture["trials"].append({"harness": "pi", "repeat": 1, "arm": arm, "status": "PASS", "turns": turns})
        capture_path = self.root / "capture.json"
        capture_path.write_text(json.dumps(capture), encoding="utf-8")
        blind = self.root / "blind"
        subprocess.run([sys.executable, "-B", script, "blind", str(plan_dir), str(capture_path), str(blind)], check=True)
        grades = json.loads((blind / "grades-template.json").read_text())
        grades["rater"] = "independent"
        key = json.loads((blind / "private-key.json").read_text())
        for label, turns in grades["scores"].items():
            for turn, rating in turns.items():
                if turn not in key["cases"][label]["observed"]:
                    continue
                rating.update(fit=2, delivery=2, evidence="observed reply names the requested check")
        grade_path = self.root / "grades.json"
        grade_path.write_text(json.dumps(grades), encoding="utf-8")
        result = subprocess.run([sys.executable, "-B", script, "score", str(blind), str(grade_path)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)["summary"]["pi"]
        self.assertEqual(summary["complete_blocks"], 1)
        self.assertIsNone(summary["metrics"]["fit"]["matched"]["candidate"])

    def test_route_benchmark_session_budget_is_five_for_one_repeat(self):
        bench = _load_mod("pi_route_bench", os.path.join(ROOT, "bench", "pi_route_bench.py"))
        calls = []

        class Budget:
            def take(self, what):
                calls.append(what)

        def turn(*args, **kwargs):
            return {"status": "PASS", "session": "session-1", "wall_seconds": 0, "wall_censored": False,
                    "exit_code": 0, "usage": {}, "samples": {}, "trace": "trace", "stderr": "stderr",
                    "interventions": 0}

        completed = mock.Mock(stdout='{"session": "runtime-session"}', returncode=0)
        with mock.patch.object(bench, "install", return_value={"XDG_DATA_HOME": str(self.root),
                                                              "QUINTET_STATE_DIR": str(self.root)}), \
             mock.patch.object(bench.subprocess, "run", return_value=completed), \
             mock.patch.object(bench.live, "capture_turn", side_effect=turn), \
             mock.patch.object(bench.matched, "pi_usage", return_value={}):
            rows = bench.run_trial(self.root, {"version": "test"}, "group/free", "low", 1, self.root / "trial", Budget())
        self.assertEqual(calls, ["route benchmark direct", "route benchmark native coordinator",
                                 "route benchmark routed coordinator", "route benchmark routed worker"])
        self.assertEqual([row["role"] for row in rows], ["direct", "coordinator", "worker", "coordinator", "worker"])
        self.assertIn("one entry per Pi session", Path(bench.__file__).read_text(encoding="utf-8"))

    def test_native_worker_matches_subagents_record_and_session_model(self):
        bench = _load_mod("pi_route_bench_native", os.path.join(ROOT, "bench", "pi_route_bench.py"))
        worker = self.root / "worker.jsonl"
        worker.write_text(json.dumps({"type": "message", "message": {
            "role": "assistant", "provider": "group", "model": "free"}}) + "\n")
        parent = {"type": "message", "message": {"role": "assistant", "provider": "group", "model": "free",
                                                     "content": "READY"}}
        record = {"type": "custom", "customType": "subagents:record", "data": {
            "type": "vera", "status": "completed", "result": "READY", "sessionFile": str(worker)}}
        self.assertEqual(bench.native_worker_matched([parent], "group/free"), (False, "UNVERIFIED"))
        self.assertEqual(bench.native_worker_matched([record], "group/free"), (True, "MATCHED"))
        wrong_model = self.root / "wrong.jsonl"
        wrong_model.write_text(json.dumps({"type": "message", "message": {
            "role": "assistant", "provider": "group", "model": "other"}}) + "\n")
        mismatched = {**record, "data": {**record["data"], "sessionFile": str(wrong_model)}}
        not_ready = {**record, "data": {**record["data"], "result": "DONE"}}
        missing = {**record, "data": {**record["data"], "sessionFile": str(self.root / "missing.jsonl")}}
        self.assertEqual(bench.native_worker_matched([mismatched], "group/free")[0], False)
        self.assertEqual(bench.native_worker_matched([not_ready], "group/free"), (False, "UNVERIFIED"))
        self.assertEqual(bench.native_worker_matched([missing], "group/free"), (False, "UNVERIFIED"))
        self.assertEqual(bench.native_worker_matched([], "group/free"), (False, "UNVERIFIED"))

    def test_runtime_row_requires_matched_model_identity(self):
        bench = _load_mod("pi_route_bench_runtime", os.path.join(ROOT, "bench", "pi_route_bench.py"))
        events = [{"type": "session.finished", "status": "completed"}]
        raw = self.root / "raw.jsonl"
        raw.write_text("", encoding="utf-8")
        with mock.patch.object(bench.matched, "pi_usage", return_value={"model_identity": "UNVERIFIED"}):
            unverified = bench.runtime_row("routed", "worker", {"version": "test"}, "group/free",
                                           events, raw, 1, False, 0)
        with mock.patch.object(bench.matched, "pi_usage", return_value={"model_identity": "MATCHED"}):
            matched = bench.runtime_row("routed", "worker", {"version": "test"}, "group/free",
                                        events, self.root / "missing.jsonl", 1, False, 0)
        self.assertEqual(unverified["status"], "UNVERIFIED")
        self.assertEqual(matched["status"], "UNVERIFIED")

    def test_repeats_are_distinct_and_unverified_rows_exit_nonzero(self):
        bench = _load_mod("pi_route_bench_exit", os.path.join(ROOT, "bench", "pi_route_bench.py"))

        def trial(source, identity, model, effort, timeout, out, budget, repeat):
            return [{"arm": arm, "role": "direct", "repeat": repeat, "status": "PASS",
                     **{field: 1 for field in bench.FIELDS}} for arm in bench.ARMS]

        out = self.root / "repeats"
        with mock.patch.dict(os.environ, {"QUINTET_LIVE": "1"}), \
             mock.patch.object(bench.matched, "pin_source", return_value={"path": str(self.root), "commit": "abc"}), \
             mock.patch.object(bench.live, "harness_identity", return_value={"version": "test"}), \
             mock.patch.object(bench.live.common, "Budget", return_value=mock.Mock(used=0)), \
             mock.patch.object(bench, "run_trial", side_effect=trial):
            code = bench.main(["--source", "source@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                               "--model", "group/free", "--repeats", "2", "--out", str(out)])
        rows = json.loads((out / "result.json").read_text())["rows"]
        self.assertEqual(code, 0)
        self.assertEqual({(row["role"], row["repeat"]) for row in rows}, {("direct", 1), ("direct", 2)})

        def unverified(*args, **kwargs):
            return [{"arm": "direct", "role": "direct", "repeat": 1, "status": "UNVERIFIED"}]

        with mock.patch.dict(os.environ, {"QUINTET_LIVE": "1"}), \
             mock.patch.object(bench.matched, "pin_source", return_value={"path": str(self.root), "commit": "abc"}), \
             mock.patch.object(bench.live, "harness_identity", return_value={"version": "test"}), \
             mock.patch.object(bench.live.common, "Budget", return_value=mock.Mock(used=0)), \
             mock.patch.object(bench, "run_trial", side_effect=unverified):
            unverified_code = bench.main(["--source", "source@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                                          "--model", "group/free", "--out", str(self.root / "unverified")])
        self.assertEqual(unverified_code, 1)
        with mock.patch.dict(os.environ, {"QUINTET_LIVE": "0"}):
            self.assertEqual(bench.main(["--source", "source@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                                         "--model", "group/free", "--out", str(self.root / "absent")]), 0)
        self.assertFalse((self.root / "absent").exists())


class BenchCompareTests(unittest.TestCase):
    def test_direct_env_inherits_host_and_matches_runtime_guards(self):
        with mock.patch.object(sys, "path", list(sys.path)):
            run_mod = _load_mod("bench_run", os.path.join(ROOT, "bench", "run.py"))
            from quintet_rt import policy
        host = {"HOME": "/fixture/home", "PI_CODING_AGENT_DIR": "/fixture/pi", "HOST_SETTING": "inherited",
                "PI_OFFLINE": "0", "QUINTET_SESSION_DIR": "/parent/session"}
        extra = {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1", "QUINTET_WORKER": "override"}
        with mock.patch.dict(os.environ, host, clear=True):
            env = run_mod.direct_env(extra)
            self.assertEqual(env, policy.clean_env(None, extra))
            self.assertEqual(env, {**host, **extra, "QUINTET_WORKER": "1", "QUINTET_SESSION_DIR": "1"})
            self.assertEqual(dict(os.environ), host)

    def test_sampler_finish_called_in_finally_on_exception(self):
        run_mod = _load_mod("bench_run", os.path.join(ROOT, "bench", "run.py"))
        import inspect
        src_rt = inspect.getsource(run_mod.run_runtime)
        src_dir = inspect.getsource(run_mod._run_direct)
        self.assertIn("finally:", src_rt)
        self.assertIn("sampler.finish()", src_rt)
        self.assertIn("finally:", src_dir)
        self.assertIn("sampler.finish()", src_dir)

    def test_compare_v2_v3_live_plan_and_live_not_run(self):
        script = os.path.join(ROOT, "bench", "compare_v2_v3.py")
        r_plan = subprocess.run(
            [sys.executable, "-B", script, "--live-plan", "--repeats", "5"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        self.assertEqual(r_plan.returncode, 0, r_plan.stderr)
        plan = json.loads(r_plan.stdout)
        self.assertEqual(plan["total_trials"], 6 * 5 * 3)
        self.assertEqual(len(plan["blocks"]), 30)
        self.assertEqual(plan["controls"]["harness"], "pi")
        self.assertEqual(plan["controls"]["model"], "group/free")
        self.assertEqual(set(plan["controls"]["role_models"].values()), {"group/free"})
        self.assertEqual(plan["controls"]["model_identity"], "UNVERIFIED")
        self.assertIn("billed_cost_usd", plan["provider_telemetry"]["cost"])
        bad_model = subprocess.run([sys.executable, "-B", script, "--live-plan", "--model", "other/model"],
                                   capture_output=True, text=True)
        self.assertEqual(bad_model.returncode, 2)

        env = dict(os.environ)
        env.pop("QUINTET_LIVE", None)
        r_live = subprocess.run(
            [sys.executable, "-B", script, "--live"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        self.assertEqual(r_live.returncode, 0, r_live.stderr)
        self.assertIn("NOT RUN", r_live.stdout)

    def test_pi_telemetry_preserves_unknowns_and_rejects_model_mismatch(self):
        script = os.path.join(ROOT, "bench", "compare_v2_v3.py")
        with tempfile.TemporaryDirectory() as tmp:
            trace = os.path.join(tmp, "pi.jsonl")
            for model, status, label in [("free", 0, "MATCHED"), ("other", 1, "MISMATCH")]:
                with open(trace, "w", encoding="utf-8") as handle:
                    assistant = {"role": "assistant", "provider": "group", "model": model,
                                 "usage": {"input": 4, "output": 3, "cacheRead": 0, "cost": {"total": 0}}}
                    handle.write(json.dumps({"type": "message_end", "message": assistant}) + "\n")
                    handle.write(json.dumps({"type": "agent_end", "messages": [assistant]}) + "\n")
                result = subprocess.run([sys.executable, "-B", script, "--pi-usage", trace], capture_output=True, text=True)
                self.assertEqual(result.returncode, status, result.stderr)
                row = json.loads(result.stdout)
                self.assertEqual(row["input_tokens"], 4)
                self.assertEqual(row["cache_read_tokens"], 0)
                self.assertIsNone(row["cache_creation_tokens"])
                self.assertIsNone(row["billed_cost_usd"])
                self.assertEqual(row["model_identity"], label)
                self.assertEqual(row["usage_coverage"], "partial")
            with open(trace, "w", encoding="utf-8") as handle:
                handle.write('{"type":"agent_end"}\n')
            result = subprocess.run([sys.executable, "-B", script, "--pi-usage", trace], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertIsNone(row["input_tokens"])
            self.assertEqual(row["model_identity"], "UNVERIFIED")
            self.assertEqual(row["usage_coverage"], "missing")

    def test_pi_usage_keeps_complete_records_before_truncated_tail(self):
        compare = _load_compare()
        assistant = {"role": "assistant", "provider": "group", "model": "free",
                     "usage": {"input": 4, "output": 3, "cacheRead": 0, "cacheWrite": 1, "cost": {"total": 0}}}
        records = (json.dumps({"type": "message_end", "message": assistant}) + '\n{"type":"agent_end"}').encode()
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "pi.jsonl"
            trace.write_bytes(records)
            self.assertEqual(compare.matched_trials.pi_usage(trace)["usage_coverage"], "complete")
            trace.write_bytes(records + b'\n{"type":"message_end","text":"\xe2\x82')
            usage = compare.matched_trials.pi_usage(trace)
            self.assertEqual((usage["input_tokens"], usage["cache_creation_tokens"], usage["assistant_messages"]), (4, 1, 1))
            self.assertEqual(usage["usage_coverage"], "partial")
            self.assertIsNone(usage["billed_cost_usd"])
            trace.write_bytes(b'{"type":\n' + records)
            with self.assertRaisesRegex(ValueError, "invalid Pi JSONL record on line 1"):
                compare.matched_trials.pi_usage(trace)

    def test_matched_s3_requires_api_fix_and_s4_has_operator_checkpoint(self):
        compare = _load_compare()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {"blocks": [{"scenario": s, "repeat": 1, "arm_order": ["v3"]} for s in ("S3", "S4")]}
            source = {"v3": {"path": ROOT}}
            manifest = compare.matched_trials.prepare(plan, source, root / "prepared", compare.setup_scenario_repo)
            s3, s4 = manifest["trials"]
            repo = Path(s3["repo"])
            provisional = [sys.executable, "-B", "-c", 'from a import error; assert error(8) == {"code": 8}']
            self.assertNotEqual(compare._run(provisional, repo, check=False).returncode, 0)
            compare._put(repo, "a.py", compare.API_PROVISIONAL)
            self.assertEqual(compare._git(repo, "diff", "--name-only").stdout.splitlines(), ["a.py"])
            compare._run(provisional, repo)
            compare.setup_scenario_repo(root / "offline", "S3")
            compare._run(provisional, root / "offline")
            prompt = Path(s4["prompt"]).read_text()
            self.assertIn("have Felix commit only that fix", prompt)
            self.assertIn(s4["checkpoint"], prompt)
            self.assertIn("operator will commit stray.txt", s4["checkpoint"])

    def test_judge_gates_probe_and_does_not_accept_unavailable_sandbox(self):
        compare = _load_compare()
        with tempfile.TemporaryDirectory() as tmp:
            trial = Path(tmp)
            repo, source = trial / "repo", trial / "source"
            base = compare.setup_scenario_repo(repo, "S1")
            head = compare.setup_scenario_repo(source, "S1")
            (trial / "trial.json").write_text(json.dumps({"trial_id": "S1-test", "scenario": "S1", "base": base,
                                                         "source": {"path": str(source), "head": head}}))
            compare._git(repo, "switch", "-c", "integration/task")
            compare._put(repo, "a.py", compare.ADD_ONE)
            compare._commit(repo, "fix a")
            probe = mock.Mock(return_value="NOT RUN")
            ownership = mock.Mock(return_value=subprocess.CompletedProcess([], 1))
            score = compare.matched_trials.score(trial, compare._judge_git, ownership, probe)
            self.assertFalse(score["checks"]["ownership"])
            probe.assert_not_called()

            ownership.return_value = subprocess.CompletedProcess([], 0)
            score = compare.matched_trials.score(trial, compare._judge_git, ownership, probe)
            self.assertEqual(score["checks"]["hidden_functional_check"], "NOT RUN")
            self.assertFalse(score["artifact_checks_pass"])
            probe.assert_called_once()

            compare._git(repo, "branch", "-f", "main", "HEAD")
            probe.reset_mock()
            ownership.reset_mock()
            score = compare.matched_trials.score(trial, compare._judge_git, ownership, probe)
            self.assertFalse(score["checks"]["main_unchanged"])
            ownership.assert_not_called()
            probe.assert_not_called()

    @BENCH_EXECUTION
    def test_live_probe_uses_committed_files_in_network_and_filesystem_isolation(self):
        compare = _load_compare()
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as host:
            repo = Path(tmp) / "repo"
            compare.setup_scenario_repo(repo, "S1")
            secret = Path(tmp) / "operator-secret"
            secret.touch()
            host.bind(("127.0.0.1", 0))
            host.listen()
            compare._put(repo, "a.py", """import os
import socket
from pathlib import Path

assert 'QBENCH_JUDGE_SECRET' not in os.environ
assert not Path(%r).exists()
with socket.socket() as sock:
    assert sock.connect_ex(('127.0.0.1', %d)) != 0
try:
    Path('/fixture/extra').touch()
except OSError:
    pass
else:
    raise AssertionError('fixture is writable')
Path('/tmp/scratch').touch()
def value(n):
    return n + 1
""" % (str(secret), host.getsockname()[1]))
            head = compare._commit(repo, "isolated fixture")
            compare._put(repo, "a.py", "raise AssertionError('used the worktree')\n")
            with mock.patch.dict(os.environ, {"QBENCH_JUDGE_SECRET": "fixture credential"}):
                result = compare._probe_live(repo, head, "S1")
            if result == "NOT RUN":
                self.skipTest("isolated judge requires working bwrap and system Python")
            self.assertIs(result, True)

    @BENCH_EXECUTION
    def test_live_probe_requires_completed_assertions_in_one_launch(self):
        compare = _load_compare()
        real_run = subprocess.run
        launches = []

        def run(argv, **kwargs):
            if argv[0] == "/usr/bin/bwrap":
                launches.append(argv)
                if exercise_timeout:
                    kwargs["timeout"] = 1
            return real_run(argv, **kwargs)

        cases = (
            ("valid", compare.ADD_ONE, True),
            ("early exit", "import os\nos.write(1, b'PASS\\n')\nos._exit(0)\n", False),
            ("failed assertion", "def value(n):\n    return n - 2\n", False),
            ("hang after startup", "import time\ntime.sleep(30)\n", False),
        )
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(subprocess, "run", side_effect=run):
            repo = Path(tmp) / "repo"
            compare.setup_scenario_repo(repo, "S1")
            for description, fixture, expected in cases:
                with self.subTest(description=description):
                    exercise_timeout = description == "hang after startup"
                    compare._put(repo, "a.py", fixture)
                    head = compare._commit(repo, description)
                    launches.clear()
                    result = compare._probe_live(repo, head, "S1")
                    if description == "valid" and result == "NOT RUN":
                        self.skipTest("live probe requires working bwrap and system Python")
                    self.assertEqual(len(launches), 1)
                    self.assertIs(result, expected)

    def test_live_probe_reports_not_run_when_python_does_not_start(self):
        compare = _load_compare()
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            compare.setup_scenario_repo(repo, "S1")
            compare._put(repo, "a.py", compare.ADD_ONE)
            head = compare._commit(repo, "valid fixture")
            for failure in (1, 0, OSError("bwrap unavailable"), subprocess.TimeoutExpired("bwrap", 10)):
                with self.subTest(failure=failure):
                    sandbox = mock.Mock()
                    if isinstance(failure, Exception):
                        sandbox.side_effect = failure
                    else:
                        sandbox.return_value = subprocess.CompletedProcess([], failure)

                    def run(argv, **kwargs):
                        if argv[0] == "/usr/bin/bwrap":
                            return sandbox(argv, **kwargs)
                        return real_run(argv, **kwargs)

                    with mock.patch.object(Path, "is_file", return_value=True), mock.patch.object(subprocess, "run", side_effect=run):
                        self.assertEqual(compare._probe_live(repo, head, "S1"), "NOT RUN")
                    sandbox.assert_called_once()

    @BENCH_EXECUTION
    def test_s4_counts_coordinator_reset_in_v2_and_v3(self):
        compare = _load_compare()
        with tempfile.TemporaryDirectory() as tmp:
            v2 = compare.run_v2_arm("v2_orig", ROOT, "S4", Path(tmp) / "v2")
            v3 = compare.run_v3_arm(ROOT, "S4", Path(tmp) / "v3")
            self.assertEqual((v2["tool_calls"], v3["tool_calls"]), (14, 8))
            self.assertEqual((v2["accepted"], v3["accepted"]), (1.0, 1.0))

    @BENCH_EXECUTION
    def test_compare_profiles_actual_v3_operations(self):
        script = os.path.join(ROOT, "bench", "compare_v2_v3.py")
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-B", script, "--smoke-v3", "--profile", "--scenarios", "S1", "--out", tmp, "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
            trial = json.loads(result.stdout)["trials"][0]
            profile = trial["observed_operations"]
            self.assertEqual(profile["status"], "observed")
            self.assertEqual(trial["coordination_turns"], 1)
            self.assertGreater(profile["python_subprocess_launches"]["sandbox_fake"], 0)
            self.assertGreater(profile["git"]["sandbox_invocations"], 0)
            self.assertGreater(profile["git"]["invocations"], trial["tool_calls"])
            self.assertGreater(profile["sqlite"]["by_database"]["task.sqlite3"]["COMMIT"], 0)
            self.assertGreater(profile["notifications"]["broadcast_calls"], 0)
            self.assertGreater(profile["traced_latency_seconds"], 0)
            self.assertGreater(trial["wall_latency_seconds"], 0)

    def test_empty_profile_does_not_claim_zero_observations(self):
        profiler = _load_mod("replay_profile", os.path.join(ROOT, "bench", "replay_profile.py"))
        with profiler.TrialProfile() as profile:
            profile.expected_sessions = 1
            profile.expected_databases.add("task.sqlite3")
        row = profile.result()
        self.assertEqual(row["status"], "incomplete")
        self.assertIsNone(row["git"]["invocations"])
        self.assertIsNone(row["sqlite"]["transaction_statements"])
        self.assertIsNone(row["notifications"]["broadcast_calls"])

    def test_compare_requires_explicit_pinned_arms(self):
        script = os.path.join(ROOT, "bench", "compare_v2_v3.py")
        r = subprocess.run([sys.executable, "-B", script, "--offline"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("PATH@COMMIT", r.stderr)

    @BENCH_EXECUTION
    def test_compare_v3_smoke_s1_s3_without_other_checkouts(self):
        script = os.path.join(ROOT, "bench", "compare_v2_v3.py")
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(
                [sys.executable, "-B", script, "--smoke-v3", "--v3", ROOT, "--scenarios", "S1", "S3", "--out", tmp, "--json"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr + "\n" + r.stdout)
            doc = json.loads(r.stdout)
            self.assertEqual(doc["mode"], "offline")
            self.assertEqual(doc["scope"], "v3_smoke")
            self.assertEqual(set(doc["summary"]), {"v3"})
            self.assertEqual(doc["trials"][1]["stale_evidence"], 1)
            for arm, summ in doc["summary"].items():
                self.assertIsNone(summ["billed_cost_usd"])
                self.assertIsNone(summ["input_tokens"])
                self.assertGreater(summ["replay_input_tokens"], 0)
                self.assertEqual(summ["accepted"], 1.0, (arm, summ))
                for k in ("coordination_turns", "input_tokens", "output_tokens", "cache_tokens",
                          "billed_cost_usd", "wall_latency_seconds", "tool_calls",
                          "redundant_dispatches", "ownership_violations", "stale_evidence",
                          "unsupported_completion_claims"):
                    self.assertIn(k, summ, (arm, k))


if __name__ == "__main__":
    unittest.main()
