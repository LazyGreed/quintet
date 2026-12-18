#!/usr/bin/env python3
"""Unit tests for bench/compare_v2_v4.py (matched frozen-repo V2 vs V4 benchmark)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_SCRIPT = REPO_ROOT / "bench" / "compare_v2_v4.py"

EXPECTED_SCENARIOS = (
    "S1_single_stream",
    "S2_parallel_4",
    "S3_contract_cutoff",
    "S4_failure_recovery",
    "S5_dynamic_extend",
    "S6_saga_rollback",
)

REQUIRED_METRIC_KEYS = (
    "arm",
    "scenario",
    "wall_ms",
    "cmd_count",
    "retries",
    "early_cutoffs",
    "invalidations",
    "rollback_ok",
    "passed",
)


def _run_bench(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(BENCH_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


class TestV2V4Bench(unittest.TestCase):
    def test_self_test_passes_and_renders_markdown(self) -> None:
        proc = _run_bench("--self-test")
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("N/A (offline harness)", proc.stdout)
        self.assertIn("| Scenario | Arm | wall_ms | cmd_count |", proc.stdout)
        self.assertIn("Overall status:** PASS", proc.stdout)
        for scenario in EXPECTED_SCENARIOS:
            self.assertIn(scenario, proc.stdout)

    def test_json_output_schema_all_six_scenarios(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-v2-v4-bench-") as tmp:
            json_path = Path(tmp) / "v2_v4_report.json"
            proc = _run_bench("--scenarios", "all", "--runs", "1", "--json", str(json_path))
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertTrue(json_path.is_file(), "JSON report was not written")

            doc = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["suite"], "compare_v2_v4")
            self.assertEqual(doc["mode"], "offline")
            self.assertEqual(doc["runs"], 1)
            self.assertEqual(doc["scenarios"], list(EXPECTED_SCENARIOS))
            self.assertEqual(doc["llm_token_telemetry"], "N/A (offline harness)")
            self.assertTrue(doc["verdict"]["all_passed"])
            self.assertEqual(doc["verdict"]["llm_token_telemetry"], "N/A (offline harness)")

            # 6 scenarios * 2 arms = 12 trial records
            self.assertEqual(len(doc["trials"]), 12)
            for trial in doc["trials"]:
                for key in REQUIRED_METRIC_KEYS:
                    self.assertIn(key, trial, f"missing key {key} in trial {trial}")
                self.assertIn(trial["arm"], ("v2", "v4"))
                self.assertIsInstance(trial["wall_ms"], (int, float))
                self.assertGreaterEqual(trial["wall_ms"], 0.0)
                self.assertIsInstance(trial["cmd_count"], int)
                self.assertGreater(trial["cmd_count"], 0)
                self.assertIsInstance(trial["retries"], int)
                self.assertIsInstance(trial["early_cutoffs"], int)
                self.assertIsInstance(trial["invalidations"], int)
                self.assertIsInstance(trial["rollback_ok"], bool)
                self.assertTrue(trial["passed"])

            # Verify aggregated structure and scenario-specific invariants
            agg = doc["aggregated"]
            self.assertEqual(set(agg.keys()), set(EXPECTED_SCENARIOS))
            for scenario in EXPECTED_SCENARIOS:
                self.assertEqual(set(agg[scenario].keys()), {"v2", "v4"})
                for arm in ("v2", "v4"):
                    row = agg[scenario][arm]
                    for key in REQUIRED_METRIC_KEYS:
                        self.assertIn(key, row)
                    self.assertTrue(row["passed"])

            self.assertEqual(agg["S3_contract_cutoff"]["v2"]["early_cutoffs"], 1)
            self.assertEqual(agg["S3_contract_cutoff"]["v2"]["invalidations"], 0)
            self.assertEqual(agg["S3_contract_cutoff"]["v4"]["early_cutoffs"], 1)
            self.assertEqual(agg["S3_contract_cutoff"]["v4"]["invalidations"], 0)
            self.assertEqual(agg["S4_failure_recovery"]["v2"]["retries"], 2)
            self.assertEqual(agg["S4_failure_recovery"]["v4"]["retries"], 2)
            self.assertTrue(agg["S6_saga_rollback"]["v2"]["rollback_ok"])
            self.assertTrue(agg["S6_saga_rollback"]["v4"]["rollback_ok"])

    def test_scenario_subset_and_invalid_scenario(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-v2-v4-subset-") as tmp:
            json_path = Path(tmp) / "subset.json"
            proc = _run_bench(
                "--scenarios", "S1_single_stream,S6_saga_rollback", "--runs", "1", "--json", str(json_path)
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            doc = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["scenarios"], ["S1_single_stream", "S6_saga_rollback"])
            self.assertEqual(len(doc["trials"]), 4)

        bad = _run_bench("--scenarios", "S99_nonexistent")
        self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
