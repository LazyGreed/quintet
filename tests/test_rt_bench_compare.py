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

        env = dict(os.environ)
        env.pop("QUINTET_LIVE", None)
        r_live = subprocess.run(
            [sys.executable, "-B", script, "--live"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        self.assertEqual(r_live.returncode, 0, r_live.stderr)
        self.assertIn("NOT RUN", r_live.stdout)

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
