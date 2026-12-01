"""Tests for bench/run.py Sampler cleanup and bench/compare_v2_v3.py 3-arm harness."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BenchCompareTests(unittest.TestCase):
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
