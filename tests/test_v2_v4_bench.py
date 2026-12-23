#!/usr/bin/env python3
"""Unit tests for bench/compare_v2_v4.py (matched frozen-repo V2 vs V4 benchmark)."""

from __future__ import annotations

import importlib.util
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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

    def test_v4_arm_source_has_zero_synthetic_shortcuts_or_raw_land_resets(self) -> None:
        spec = importlib.util.spec_from_file_location("compare_v2_v4_mod", BENCH_SCRIPT)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        v4_src = inspect.getsource(mod.run_v4_scenario)
        v4_verify_src = inspect.getsource(mod._v4_verify)
        # Fail-closed real verify must pass --worktree, --exec, and explicit verdict/verdict-file
        self.assertIn('"--worktree"', v4_verify_src)
        self.assertIn('"--exec"', v4_verify_src)
        self.assertTrue('"--verdict"' in v4_verify_src or '"--verdict-file"' in v4_verify_src)
        # No raw merge or reset bypasses on repo_core/repo_app outside v4-driver.py
        self.assertNotIn('_git(core, "merge"', v4_src)
        self.assertNotIn('_git(app, "merge"', v4_src)
        self.assertNotIn('_git(core, "reset"', v4_src)
        self.assertNotIn('_git(app, "reset"', v4_src)
        self.assertNotIn("create_stream_wt", v4_src)
        # Must exercise real preflight-all --exec and land --exec
        self.assertIn('"preflight-all"', v4_src)
        self.assertIn('"--join-verdict"', v4_src)
        self.assertIn('"--contract-manifest"', v4_src)
        self.assertIn('"land", "--exec"', v4_src)

    def test_v4_arm_runtime_executes_real_v4_driver_flags_and_no_raw_repo_bypasses(self) -> None:
        spec = importlib.util.spec_from_file_location("compare_v2_v4_runtime", BENCH_SCRIPT)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        orig_coord_cmd = mod.ArmContext.coord_cmd
        orig_git = mod._git
        recorded_cmds: dict[str, list[list[str]]] = {s: [] for s in EXPECTED_SCENARIOS}
        recorded_git: dict[str, list[tuple[Path, tuple[str, ...]]]] = {s: [] for s in EXPECTED_SCENARIOS}

        def spy_coord_cmd(self_ctx, argv, cwd=None, check=True):
            if self_ctx.arm == "v4":
                recorded_cmds[self_ctx.scenario].append(list(argv))
            return orig_coord_cmd(self_ctx, argv, cwd=cwd, check=check)

        current_scenario = {"name": ""}

        def spy_git(repo, *args, check=True):
            if current_scenario["name"]:
                recorded_git[current_scenario["name"]].append((Path(repo), tuple(args)))
            return orig_git(repo, *args, check=check)

        with tempfile.TemporaryDirectory(prefix="test-v4-runtime-audit-") as tmp:
            tmp_path = Path(tmp)
            fixture_root = tmp_path / "fixture"
            base_shas = mod.build_frozen_fixture(fixture_root)

            with mock.patch.object(mod.ArmContext, "coord_cmd", spy_coord_cmd), mock.patch.object(
                mod, "_git", spy_git
            ):
                for scenario in EXPECTED_SCENARIOS:
                    current_scenario["name"] = scenario
                    work_root = tmp_path / f"v4_{scenario}"
                    work_root.mkdir(parents=True, exist_ok=True)
                    row = mod.run_v4_scenario(scenario, fixture_root, base_shas, work_root)
                    self.assertTrue(row["passed"], f"V4 scenario {scenario} failed: {row}")
                    self.assertTrue(row["rollback_ok"], f"V4 scenario {scenario} rollback_ok=False")

                    driver_calls = [
                        cmd for cmd in recorded_cmds[scenario] if len(cmd) >= 4 and cmd[2].endswith("v4-driver.py")
                    ]
                    self.assertTrue(driver_calls, f"no v4-driver.py calls recorded in {scenario}")

                    inits = [c for c in driver_calls if c[3] == "init"]
                    spawns = [c for c in driver_calls if c[3] == "spawn"]
                    verifies = [c for c in driver_calls if c[3] == "verify"]
                    preflights = [c for c in driver_calls if c[3] == "preflight-all"]
                    lands = [c for c in driver_calls if c[3] == "land"]

                    self.assertEqual(len(inits), 1, f"{scenario}: expected 1 init")
                    self.assertIn("--workspaces", inits[0])
                    self.assertIn("--validate-workspaces", inits[0])

                    self.assertGreater(len(spawns), 0, f"{scenario}: expected spawns")
                    for c in spawns:
                        self.assertIn("--repo-root", c, f"{scenario}: spawn missing --repo-root: {c}")
                        self.assertIn("--base", c, f"{scenario}: spawn missing --base: {c}")
                        self.assertIn("--task-id", c, f"{scenario}: spawn missing --task-id: {c}")

                    self.assertGreater(len(verifies), 0, f"{scenario}: expected verifies")
                    for c in verifies:
                        self.assertIn("--worktree", c, f"{scenario}: verify missing --worktree: {c}")
                        self.assertIn("--exec", c, f"{scenario}: verify missing --exec: {c}")
                        self.assertTrue(
                            "--verdict" in c or "--verdict-file" in c,
                            f"{scenario}: fail-closed verify missing --verdict/--verdict-file: {c}",
                        )

                    self.assertEqual(len(preflights), 1, f"{scenario}: expected 1 preflight-all")
                    self.assertIn("--exec", preflights[0], f"{scenario}: preflight-all missing --exec")
                    self.assertIn("--join-verdict", preflights[0], f"{scenario}: preflight-all missing --join-verdict")
                    if scenario in ("S3_contract_cutoff", "S6_saga_rollback"):
                        self.assertIn(
                            "--contract-manifest",
                            preflights[0],
                            f"{scenario}: preflight-all missing --contract-manifest",
                        )

                    self.assertEqual(len(lands), 1, f"{scenario}: expected 1 land")
                    self.assertIn("--exec", lands[0], f"{scenario}: land missing --exec")

                    # Verify zero raw merge/reset bypasses directly on repo_core or repo_app
                    core_repo = (work_root / "repos" / "repo_core").resolve()
                    app_repo = (work_root / "repos" / "repo_app").resolve()
                    for repo_path, git_args in recorded_git[scenario]:
                        resolved = repo_path.resolve()
                        if resolved in (core_repo, app_repo) and git_args:
                            self.assertNotIn(
                                git_args[0],
                                ("merge", "reset"),
                                f"{scenario}: raw git {git_args} bypass on {resolved}",
                            )

    def test_v2_arm_parity_lands_targets_and_exercises_real_fault_injection(self) -> None:
        spec = importlib.util.spec_from_file_location("compare_v2_v4_v2_parity", BENCH_SCRIPT)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        orig_coord_cmd = mod.ArmContext.coord_cmd
        recorded: dict[str, list[tuple[list[str], int]]] = {s: [] for s in EXPECTED_SCENARIOS}

        def spy_coord_cmd(self_ctx, argv, cwd=None, check=True):
            proc = orig_coord_cmd(self_ctx, argv, cwd=cwd, check=check)
            if self_ctx.arm == "v2":
                recorded[self_ctx.scenario].append((list(argv), proc.returncode))
            return proc

        with tempfile.TemporaryDirectory(prefix="test-v2-parity-audit-") as tmp:
            tmp_path = Path(tmp)
            fixture_root = tmp_path / "fixture"
            base_shas = mod.build_frozen_fixture(fixture_root)

            with mock.patch.object(mod.ArmContext, "coord_cmd", spy_coord_cmd):
                for scenario in EXPECTED_SCENARIOS:
                    work_root = tmp_path / f"v2_{scenario}"
                    work_root.mkdir(parents=True, exist_ok=True)
                    row = mod.run_v2_scenario(scenario, fixture_root, base_shas, work_root)
                    self.assertTrue(row["passed"], f"V2 scenario {scenario} failed: {row}")
                    self.assertTrue(row["rollback_ok"], f"V2 scenario {scenario} rollback_ok=False")

                    core_repo = work_root / "repos" / "repo_core"
                    app_repo = work_root / "repos" / "repo_app"
                    core_head = mod._git(core_repo, "rev-parse", "HEAD").stdout.strip()
                    app_head = mod._git(app_repo, "rev-parse", "HEAD").stdout.strip()

                    if scenario in (
                        "S1_single_stream",
                        "S2_parallel_4",
                        "S3_contract_cutoff",
                        "S4_failure_recovery",
                        "S5_dynamic_extend",
                    ):
                        self.assertNotEqual(
                            core_head,
                            base_shas["repo_core"],
                            f"V2 {scenario} did not land onto repo_core target branch",
                        )
                    if scenario == "S3_contract_cutoff":
                        self.assertNotEqual(
                            app_head,
                            base_shas["repo_app"],
                            "V2 S3 did not land onto repo_app target branch",
                        )
                        jf_ok = [
                            cmd
                            for cmd, rc in recorded[scenario]
                            if len(cmd) >= 4 and cmd[2].endswith("v2-gate.py") and cmd[3] == "join-federated" and rc == 0
                        ]
                        self.assertEqual(len(jf_ok), 1, "V2 S3 must land via v2-gate.py join-federated")
                    if scenario == "S4_failure_recovery":
                        failed_verify = [
                            cmd
                            for cmd, rc in recorded[scenario]
                            if len(cmd) >= 4 and cmd[2].endswith("v2-gate.py") and cmd[3] == "verify-stream" and rc != 0
                        ]
                        self.assertEqual(
                            len(failed_verify),
                            2,
                            "V2 S4 must trigger 2 real verify-stream ownership failures",
                        )
                    if scenario == "S6_saga_rollback":
                        self.assertEqual(core_head, base_shas["repo_core"], "V2 S6 failed to restore repo_core")
                        self.assertEqual(app_head, base_shas["repo_app"], "V2 S6 left repo_app modified")
                        jf_fail = [
                            cmd
                            for cmd, rc in recorded[scenario]
                            if len(cmd) >= 4 and cmd[2].endswith("v2-gate.py") and cmd[3] == "join-federated" and rc == 1
                        ]
                        self.assertEqual(len(jf_fail), 1, "V2 S6 must trigger real join-federated Phase-2 failure")
                        fed_plans = [
                            cmd
                            for cmd, rc in recorded[scenario]
                            if "federation-plan" in cmd and rc == 0
                        ]
                        self.assertGreaterEqual(len(fed_plans), 2, "V2 S6 must query check-recovery.py federation-plan")
                        fed_reverts = [
                            cmd
                            for cmd, rc in recorded[scenario]
                            if "federation-record" in cmd and "reverted" in cmd and rc == 0
                        ]
                        self.assertEqual(len(fed_reverts), 1, "V2 S6 must record Saga revert in check-recovery.py")





def _load_compare_mod():
    import importlib.util
    p = Path(__file__).resolve().parent.parent / "bench" / "compare_v2_v4.py"
    spec = importlib.util.spec_from_file_location("compare_v2_v4", str(p))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestSmatUnionAtK(unittest.TestCase):
    def test_union_at_k_collective_intelligence_and_telemetry(self) -> None:
        runs = [
            {"passed_tests": ["t1", "t2"], "total_tests": 10, "cost": 10.0},
            {"passed_tests": ["t2", "t3"], "total_tests": 10, "cost": 10.0},
            {"passed_tests": ["t3", "t4"], "total_tests": 10, "cost": 10.0},
        ]
        team = {
            "passed_tests": ["t1", "t2", "t3", "t4", "t5", "t6"],
            "total_tests": 10,
            "cost": 21.0,
            "stale_claim_reads": 0,
            "wait_wake_saved_tokens": 4200,
            "proposed_streams_accepted": 2,
            "proposed_streams_rejected": 1,
        }
        res = _load_compare_mod().compute_union_at_k(runs, team)
        self.assertEqual(res["k"], 3)
        self.assertAlmostEqual(res["mean_at_k"], 20.0)
        self.assertAlmostEqual(res["best_at_k"], 20.0)
        self.assertAlmostEqual(res["union_at_k"], 40.0)
        self.assertAlmostEqual(res["team_pass_rate"], 60.0)
        self.assertAlmostEqual(res["team_vs_union_pp"], 20.0)
        self.assertAlmostEqual(res["cost_delta_pct"], -30.0)
        self.assertTrue(res["collective_intelligence"])
        self.assertEqual(res["stale_claim_reads"], 0)
        self.assertEqual(res["wait_wake_saved_tokens"], 4200)
        self.assertEqual(res["proposed_streams_accepted"], 2)
        self.assertEqual(res["proposed_streams_rejected"], 1)

    def test_union_at_k_legacy_defaults_and_non_ci(self) -> None:
        runs = [{"pass_rate": 50.0, "cost": 5.0}, {"pass_rate": 70.0, "cost": 5.0}]
        team = {"pass_rate": 65.0, "cost": 12.0}
        res = _load_compare_mod().compute_union_at_k(runs, team)
        self.assertFalse(res["collective_intelligence"])
        self.assertEqual(res["stale_claim_reads"], 0)
        self.assertEqual(res["wait_wake_saved_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
