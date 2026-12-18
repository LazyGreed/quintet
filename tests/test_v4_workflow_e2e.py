#!/usr/bin/env python3
"""End-to-end CLI tests for skills/verification/scripts/v4-driver.py (ADR 0010)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER_PATH = REPO_ROOT / "skills" / "verification" / "scripts" / "v4-driver.py"


def _run_driver(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(DRIVER_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _three_repo_plan(limits: dict | None = None) -> dict:
    plan: dict = {
        "streams": [
            {
                "id": "proto",
                "project": "proto_repo",
                "write": ["proto/schema.proto"],
                "contract_exports": ["proto_v1"],
            },
            {
                "id": "api",
                "project": "api_repo",
                "depends": ["proto"],
                "contract_depends": ["proto_v1"],
                "write": ["api/server.py"],
                "contract_exports": ["api_v1"],
            },
            {
                "id": "web",
                "project": "web_repo",
                "depends": ["api"],
                "contract_depends": ["api_v1"],
                "write": ["web/app.ts"],
            },
        ]
    }
    if limits is not None:
        plan["limits"] = limits
    return plan


class TestV4WorkflowE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_json(self, name: str, payload: dict) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def _read_events(self) -> list[dict]:
        events_path = self.state_dir / "net-events.jsonl"
        return [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _assert_zero_leaked_tokens(self, expected_locks: list[str], expected_permits: list[str]) -> None:
        proc = _run_driver("status", "--state-dir", str(self.state_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        marking = json.loads(proc.stdout)
        tokens = marking["tokens"]

        actual_locks = sorted(t for t in tokens if t.startswith("P_lock:"))
        actual_permits = sorted(t for t in tokens if t.startswith("P_permit:"))
        self.assertEqual(actual_locks, sorted(expected_locks))
        self.assertEqual(actual_permits, sorted(expected_permits))

        for sid, smeta in marking["streams"].items():
            self.assertEqual(smeta.get("held_tokens", []), [], f"stream {sid} leaked held_tokens")

    def test_1_three_repo_happy_path_and_upstream_enforcement(self) -> None:
        plan_path = self._write_json(
            "plan.json",
            _three_repo_plan(limits={"max_workers": 2, "max_per_project": 1}),
        )

        # Init compiles, verifies, writes 0600 net.json, initializes ledger
        p_init = _run_driver("init", "--plan", str(plan_path), "--state-dir", str(self.state_dir))
        self.assertEqual(p_init.returncode, 0, p_init.stderr)
        init_res = json.loads(p_init.stdout)
        self.assertTrue(init_res["ok"])
        self.assertEqual(stat.S_IMODE((self.state_dir / "net.json").stat().st_mode), 0o600)

        # Fail-closed: cannot spawn api before proto is ready
        p_early = _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", "api")
        self.assertEqual(p_early.returncode, 1)

        # proto -> spawn -> verify PASS
        self.assertEqual(
            _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", "proto", "--pid", str(os.getpid())).returncode,
            0,
        )
        p_vp = _run_driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "proto",
            "--verdict", "PASS", "--digest", "sha256_proto_v1",
        )
        self.assertEqual(p_vp.returncode, 0, p_vp.stderr)

        # api -> spawn -> verify PASS
        p_sa = _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", "api")
        self.assertEqual(p_sa.returncode, 0, p_sa.stderr)
        p_va = _run_driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "api",
            "--verdict", "PASS", "--digest", "sha256_api_v1",
        )
        self.assertEqual(p_va.returncode, 0, p_va.stderr)

        # web -> spawn -> verify PASS
        p_sw = _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", "web")
        self.assertEqual(p_sw.returncode, 0, p_sw.stderr)
        p_vw = _run_driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "web",
            "--verdict", "PASS", "--digest", "sha256_web_v1",
        )
        self.assertEqual(p_vw.returncode, 0, p_vw.stderr)

        # Phase 1: preflight-all
        p_pre = _run_driver("preflight-all", "--state-dir", str(self.state_dir))
        self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
        pre_res = json.loads(p_pre.stdout)
        self.assertTrue(pre_res["ok"])
        self.assertEqual(pre_res["phase"], "commit")
        self.assertEqual(pre_res["order"], ["proto", "api", "web"])

        # Phase 2: land
        p_land = _run_driver("land", "--state-dir", str(self.state_dir))
        self.assertEqual(p_land.returncode, 0, p_land.stderr)
        land_res = json.loads(p_land.stdout)
        self.assertTrue(land_res["ok"])
        self.assertEqual([item["stream"] for item in land_res["landed"]], ["proto", "api", "web"])

        # All streams P_landed, landed_sha recorded, zero leaked locks/permits
        status = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        for sid in ("proto", "api", "web"):
            self.assertIn(f"P_landed:{sid}", status["tokens"])
            self.assertTrue(status["streams"][sid]["landed_sha"])

        self._assert_zero_leaked_tokens(
            expected_locks=[
                "P_lock:proto_repo:proto/schema.proto",
                "P_lock:api_repo:api/server.py",
                "P_lock:web_repo:web/app.ts",
            ],
            expected_permits=[
                "P_permit:global",
                "P_permit:global",
                "P_permit:project:api_repo",
                "P_permit:project:proto_repo",
                "P_permit:project:web_repo",
            ],
        )

    def test_2_early_cutoff_vs_transitive_invalidation(self) -> None:
        plan_path = self._write_json("plan.json", _three_repo_plan())
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(self.state_dir)).returncode, 0)

        for sid, digest in (("proto", "digest_p1"), ("api", "digest_a1"), ("web", "digest_w1")):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver(
                    "verify", "--state-dir", str(self.state_dir), "--stream", sid,
                    "--verdict", "PASS", "--digest", digest,
                ).returncode,
                0,
            )

        # Case A: proto re-verifies with SAME digest -> T_early_cutoff keeps api & web in P_ready_to_land
        p_same = _run_driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "proto",
            "--verdict", "PASS", "--digest", "digest_p1",
        )
        self.assertEqual(p_same.returncode, 0, p_same.stderr)
        same_res = json.loads(p_same.stdout)
        self.assertEqual(same_res["cutoff"], [{"stream": "api", "transition": "T_early_cutoff", "invalidate": False}])

        status_same = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        for sid in ("proto", "api", "web"):
            self.assertIn(f"P_ready_to_land:{sid}", status_same["tokens"])
        txs = [e["tx"] for e in self._read_events()]
        self.assertIn("T_early_cutoff", txs)

        # Case B: proto re-verifies with DIFFERENT digest -> T_invalidate moves api and transitively web to P_pending
        p_diff = _run_driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "proto",
            "--verdict", "PASS", "--digest", "digest_p2",
        )
        self.assertEqual(p_diff.returncode, 0, p_diff.stderr)
        diff_res = json.loads(p_diff.stdout)
        self.assertEqual(
            diff_res["cutoff"],
            [
                {"stream": "api", "transition": "T_invalidate", "invalidate": True},
                {"stream": "web", "transition": "T_invalidate", "invalidate": True},
            ],
        )

        status_diff = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        self.assertIn("P_ready_to_land:proto", status_diff["tokens"])
        self.assertIn("P_pending:api", status_diff["tokens"])
        self.assertIn("P_pending:web", status_diff["tokens"])
        self.assertNotIn("P_ready_to_land:api", status_diff["tokens"])
        self.assertNotIn("P_ready_to_land:web", status_diff["tokens"])

        # Re-run api and web cleanly to completion after invalidation
        for sid, digest in (("api", "digest_a2"), ("web", "digest_w2")):
            p_sp = _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", sid)
            self.assertEqual(p_sp.returncode, 0, p_sp.stderr)
            p_vr = _run_driver(
                "verify", "--state-dir", str(self.state_dir), "--stream", sid,
                "--verdict", "PASS", "--digest", digest,
            )
            self.assertEqual(p_vr.returncode, 0, p_vr.stderr)

        self.assertEqual(_run_driver("preflight-all", "--state-dir", str(self.state_dir)).returncode, 0)
        self.assertEqual(_run_driver("land", "--state-dir", str(self.state_dir)).returncode, 0)

    def test_3_cyclic_recovery_unlimited_attempt_limit_and_stagnation(self) -> None:
        single_plan = {
            "streams": [{"id": "s1", "project": "core", "write": ["src/app.py"]}],
        }
        plan_path = self._write_json("single.json", single_plan)

        # Subcase A: attempt_limit=0 (unlimited) succeeds on attempt 4
        sd_a = self.root / "state_unlimited"
        self.assertEqual(
            _run_driver(
                "init", "--plan", str(plan_path), "--state-dir", str(sd_a),
                "--limits-json", json.dumps({"attempt_limit": 0, "stagnation_limit": 0, "max_workers": 1}),
            ).returncode,
            0,
        )
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_a), "--stream", "s1").returncode, 0)
        for idx in range(1, 4):
            p_f = _run_driver(
                "verify", "--state-dir", str(sd_a), "--stream", "s1",
                "--verdict", "FAIL", "--error-hash", "same_err",
            )
            self.assertEqual(p_f.returncode, 0, p_f.stderr)
            res = json.loads(p_f.stdout)
            self.assertEqual(res["transition"], "T_recover")
            self.assertFalse(res["halted"])
            self.assertEqual(res["attempt"], idx)
            p_r = _run_driver("recover", "--state-dir", str(sd_a), "--stream", "s1")
            self.assertEqual(p_r.returncode, 0, p_r.stderr)

        p_ok = _run_driver("verify", "--state-dir", str(sd_a), "--stream", "s1", "--verdict", "PASS")
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        st_a = json.loads(_run_driver("status", "--state-dir", str(sd_a)).stdout)
        self.assertIn("P_ready_to_land:s1", st_a["tokens"])

        # Subcase B: attempt_limit=2 halts to P_failed and releases locks + permits
        sd_b = self.root / "state_attempt_cap"
        self.assertEqual(
            _run_driver(
                "init", "--plan", str(plan_path), "--state-dir", str(sd_b),
                "--limits-json", json.dumps({"attempt_limit": 2, "stagnation_limit": 0, "max_workers": 1}),
            ).returncode,
            0,
        )
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_b), "--stream", "s1").returncode, 0)
        p_b1 = _run_driver("verify", "--state-dir", str(sd_b), "--stream", "s1", "--verdict", "FAIL", "--error-hash", "e1")
        self.assertEqual(json.loads(p_b1.stdout)["transition"], "T_recover")
        self.assertEqual(_run_driver("recover", "--state-dir", str(sd_b), "--stream", "s1").returncode, 0)
        p_b2 = _run_driver("verify", "--state-dir", str(sd_b), "--stream", "s1", "--verdict", "FAIL", "--error-hash", "e2")
        res_b2 = json.loads(p_b2.stdout)
        self.assertEqual(res_b2["transition"], "T_halt")
        self.assertTrue(res_b2["halted"])

        st_b = json.loads(_run_driver("status", "--state-dir", str(sd_b)).stdout)
        self.assertIn("P_failed:s1", st_b["tokens"])
        self.assertIn("P_lock:core:src/app.py", st_b["tokens"])
        self.assertIn("P_permit:global", st_b["tokens"])
        self.assertEqual(st_b["streams"]["s1"]["held_tokens"], [])

        # Subcase C: stagnation_limit=2 with repeated error_hash halts to P_failed
        sd_c = self.root / "state_stagnation"
        self.assertEqual(
            _run_driver(
                "init", "--plan", str(plan_path), "--state-dir", str(sd_c),
                "--limits-json", json.dumps({"attempt_limit": 0, "stagnation_limit": 2, "max_workers": 1}),
            ).returncode,
            0,
        )
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_c), "--stream", "s1").returncode, 0)
        p_c1 = _run_driver("verify", "--state-dir", str(sd_c), "--stream", "s1", "--verdict", "FAIL", "--error-hash", "deadlock_42")
        self.assertEqual(json.loads(p_c1.stdout)["transition"], "T_recover")
        self.assertEqual(_run_driver("recover", "--state-dir", str(sd_c), "--stream", "s1").returncode, 0)
        p_c2 = _run_driver("verify", "--state-dir", str(sd_c), "--stream", "s1", "--verdict", "FAIL", "--error-hash", "deadlock_42")
        res_c2 = json.loads(p_c2.stdout)
        self.assertEqual(res_c2["transition"], "T_halt")
        self.assertTrue(res_c2["halted"])
        self.assertEqual(res_c2["repeat_count"], 2)

        st_c = json.loads(_run_driver("status", "--state-dir", str(sd_c)).stdout)
        self.assertIn("P_failed:s1", st_c["tokens"])
        self.assertIn("P_lock:core:src/app.py", st_c["tokens"])
        self.assertIn("P_permit:global", st_c["tokens"])
        self.assertEqual(st_c["streams"]["s1"]["held_tokens"], [])

    def test_4_crash_replay_and_dead_pid_reclamation(self) -> None:
        plan_path = self._write_json(
            "single.json",
            {
                "streams": [{"id": "s1", "project": "core", "write": ["src/main.py"]}],
                "limits": {"max_workers": 1, "max_per_project": 1},
            },
        )
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(self.state_dir)).returncode, 0)

        # Spawn with a guaranteed dead PID (short-lived child that exits immediately)
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead_proc.pid
        dead_proc.wait()

        p_sp = _run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", "s1", "--pid", str(dead_pid))
        self.assertEqual(p_sp.returncode, 0, p_sp.stderr)

        # Simulate crash by removing snapshot before replay
        (self.state_dir / "net-marking.json").unlink()

        p_rep = _run_driver("replay", "--state-dir", str(self.state_dir), "--reclaim-dead-pids")
        self.assertEqual(p_rep.returncode, 0, p_rep.stderr)
        rep = json.loads(p_rep.stdout)
        self.assertIn("P_recovering:s1", rep["tokens"])
        self.assertNotIn("P_active:s1", rep["tokens"])
        self.assertIn("P_lock:core:src/main.py", rep["tokens"])
        self.assertIn("P_permit:global", rep["tokens"])
        self.assertIn("P_permit:project:core", rep["tokens"])
        self.assertEqual(rep["streams"]["s1"]["held_tokens"], [])

        # Recover -> verify PASS -> preflight-all -> land cleanly with exact token conservation
        p_rec = _run_driver("recover", "--state-dir", str(self.state_dir), "--stream", "s1", "--pid", str(os.getpid()))
        self.assertEqual(p_rec.returncode, 0, p_rec.stderr)
        p_ver = _run_driver("verify", "--state-dir", str(self.state_dir), "--stream", "s1", "--verdict", "PASS")
        self.assertEqual(p_ver.returncode, 0, p_ver.stderr)
        p_pre = _run_driver("preflight-all", "--state-dir", str(self.state_dir))
        self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
        p_lnd = _run_driver("land", "--state-dir", str(self.state_dir))
        self.assertEqual(p_lnd.returncode, 0, p_lnd.stderr)

        self._assert_zero_leaked_tokens(
            expected_locks=["P_lock:core:src/main.py"],
            expected_permits=["P_permit:global", "P_permit:project:core"],
        )

    def test_5_mid_landing_saga_failure_reverse_topological_compensation(self) -> None:
        plan_path = self._write_json(
            "plan.json",
            _three_repo_plan(limits={"max_workers": 2}),
        )
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(self.state_dir)).returncode, 0)

        for sid, digest in (("proto", "d_proto"), ("api", "d_api"), ("web", "d_web")):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver(
                    "verify", "--state-dir", str(self.state_dir), "--stream", sid,
                    "--verdict", "PASS", "--digest", digest,
                ).returncode,
                0,
            )

        self.assertEqual(_run_driver("preflight-all", "--state-dir", str(self.state_dir)).returncode, 0)

        # Inject mid-landing failure on web (after proto and api have landed)
        p_land = _run_driver("land", "--state-dir", str(self.state_dir), "--fail-stream", "web")
        self.assertEqual(p_land.returncode, 1)
        comp = json.loads(p_land.stdout)
        self.assertFalse(comp["ok"])
        self.assertEqual(comp["phase"], "compensated")
        self.assertEqual(comp["failed_stream"], "web")
        self.assertEqual(comp["compensated"], ["api", "proto"])

        # Verify reverse-topological T_compensate order in event journal
        events = self._read_events()
        comp_streams = [e["stream"] for e in events if e["tx"] == "T_compensate"]
        self.assertEqual(comp_streams[:2], ["api", "proto"])
        self.assertIn("T_saga_compensate", [e["tx"] for e in events])

        # Verify proto and api are P_compensated, web is P_failed, all locks & permits restored
        status = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        self.assertIn("P_compensated:api", status["tokens"])
        self.assertIn("P_compensated:proto", status["tokens"])
        self.assertIn("P_failed:web", status["tokens"])
        self.assertNotIn("P_landed:api", status["tokens"])
        self.assertNotIn("P_landed:proto", status["tokens"])

        self._assert_zero_leaked_tokens(
            expected_locks=[
                "P_lock:proto_repo:proto/schema.proto",
                "P_lock:api_repo:api/server.py",
                "P_lock:web_repo:web/app.ts",
            ],
            expected_permits=["P_permit:global", "P_permit:global"],
        )

    def test_6_preflight_conflict_leaves_zero_mutations(self) -> None:
        plan_path = self._write_json("plan.json", _three_repo_plan())
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(self.state_dir)).returncode, 0)

        for sid, digest in (("proto", "d1"), ("api", "d2"), ("web", "d3")):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(self.state_dir), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver(
                    "verify", "--state-dir", str(self.state_dir), "--stream", sid,
                    "--verdict", "PASS", "--digest", digest,
                ).returncode,
                0,
            )

        before = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        events_before = self._read_events()

        p_pre = _run_driver("preflight-all", "--state-dir", str(self.state_dir), "--conflict-stream", "api")
        self.assertEqual(p_pre.returncode, 1)
        pre_res = json.loads(p_pre.stdout)
        self.assertFalse(pre_res["ok"])
        self.assertEqual(pre_res["phase"], "prepare_aborted")

        after = json.loads(_run_driver("status", "--state-dir", str(self.state_dir)).stdout)
        events_after = self._read_events()

        # Zero ledger mutations; all streams remain in P_ready_to_land
        self.assertEqual(before["seq"], after["seq"])
        self.assertEqual(before["last_hash"], after["last_hash"])
        self.assertEqual(len(events_before), len(events_after))
        for sid in ("proto", "api", "web"):
            self.assertIn(f"P_ready_to_land:{sid}", after["tokens"])
        self.assertNotIn("P_saga_commit", after["tokens"])

    def test_7_init_fails_closed_on_cyclic_plan(self) -> None:
        cyclic_plan = self._write_json(
            "cyclic.json",
            {
                "streams": [
                    {"id": "a", "project": "p", "depends": ["b"], "write": ["a.py"]},
                    {"id": "b", "project": "p", "depends": ["a"], "write": ["b.py"]},
                ]
            },
        )
        p_init = _run_driver("init", "--plan", str(cyclic_plan), "--state-dir", str(self.state_dir))
        self.assertEqual(p_init.returncode, 2)
        self.assertFalse((self.state_dir / "net.json").exists())
        self.assertFalse((self.state_dir / "net-events.jsonl").exists())


    def test_8_early_cutoff_invalidates_inflight_active_consumer(self) -> None:
        plan_path = self._write_json(
            "inflight.json",
            {
                "streams": [
                    {
                        "id": "proto",
                        "project": "core",
                        "write": ["proto/api.proto"],
                        "contract_exports": ["api_v1"],
                    },
                    {
                        "id": "api",
                        "project": "core",
                        "write": ["src/api.py"],
                        "depends": ["proto"],
                        "contract_depends": ["api_v1"],
                    },
                ],
                "limits": {"max_workers": 2},
            },
        )
        sd = self.root / "state_inflight"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "proto").returncode, 0)
        self.assertEqual(
            _run_driver("verify", "--state-dir", str(sd), "--stream", "proto", "--verdict", "PASS", "--digest", "aaa").returncode,
            0,
        )
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "api").returncode, 0)

        # Upstream proto changes contract digest while api is still P_active
        p_rev = _run_driver(
            "verify", "--state-dir", str(sd), "--stream", "proto", "--verdict", "PASS", "--digest", "bbb"
        )
        self.assertEqual(p_rev.returncode, 0, p_rev.stderr)
        status = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertIn("P_pending:api", status["tokens"])
        self.assertNotIn("P_active:api", status["tokens"])
        self.assertIn("P_lock:core:src/api.py", status["tokens"])
        self.assertEqual(status["tokens"].count("P_permit:global"), 2)

    def test_9_saga_compensate_token_consumed(self) -> None:
        plan_path = self._write_json(
            "comp_leak.json",
            {
                "streams": [
                    {"id": "proto", "project": "core", "write": ["proto/api.proto"], "contract_exports": ["api_v1"]},
                    {"id": "api", "project": "core", "write": ["src/api.py"], "depends": ["proto"], "contract_depends": ["api_v1"]},
                    {"id": "web", "project": "core", "write": ["src/web.py"], "depends": ["api"]},
                ],
                "limits": {"max_workers": 2},
            },
        )
        sd = self.root / "state_comp_leak"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)
        for sid in ("proto", "api", "web"):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver("verify", "--state-dir", str(sd), "--stream", sid, "--verdict", "PASS", "--digest", f"d_{sid}").returncode,
                0,
            )
        self.assertEqual(_run_driver("preflight-all", "--state-dir", str(sd)).returncode, 0)
        p_land = _run_driver("land", "--state-dir", str(sd), "--fail-stream", "web")
        self.assertEqual(p_land.returncode, 1)
        status = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertNotIn("P_saga_compensate", status["tokens"])
        self.assertNotIn("P_saga_commit", status["tokens"])

    def test_10_extend_lock_and_dynamic_stream_mid_run_stress(self) -> None:
        base_plan = self._write_json(
            "wave1.json",
            {
                "streams": [
                    {
                        "id": "proto",
                        "project": "core",
                        "write": ["proto/api.proto"],
                        "contract_exports": ["api_v1"],
                    },
                    {
                        "id": "api",
                        "project": "core",
                        "write": ["src/api.py"],
                        "depends": ["proto"],
                        "contract_depends": ["api_v1"],
                    },
                ],
                "limits": {"max_workers": 2},
            },
        )
        sd = self.root / "state_extend_stress"
        self.assertEqual(_run_driver("init", "--plan", str(base_plan), "--state-dir", str(sd)).returncode, 0)

        # Bring proto and api to P_ready_to_land
        for sid in ("proto", "api"):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver("verify", "--state-dir", str(sd), "--stream", sid, "--verdict", "PASS", "--digest", f"v1_{sid}").returncode,
                0,
            )

        # Dynamically extend with a new lock on api (not yet landed) + new wave stream 'restore' depending on api
        new_stream_json = json.dumps(
            {
                "id": "restore",
                "project": "core",
                "write": ["scripts/restore.py"],
                "depends": ["api"],
            }
        )
        p_ext = _run_driver(
            "extend",
            "--state-dir",
            str(sd),
            "--add-lock",
            "restore:core:scripts/extra_fixture.py",
            "--add-stream-json",
            new_stream_json,
        )
        self.assertEqual(p_ext.returncode, 0, p_ext.stdout + p_ext.stderr)
        ext_res = json.loads(p_ext.stdout)
        self.assertEqual(ext_res["transition"], "T_extend")
        self.assertIn("P_pending:restore", ext_res["minted"])
        self.assertIn("P_lock:core:scripts/extra_fixture.py", ext_res["minted"])

        # Spawn and verify the dynamically added stream 'restore' using the minted lock token
        p_spawn = _run_driver("spawn", "--state-dir", str(sd), "--stream", "restore", "--pid", "999998")
        self.assertEqual(p_spawn.returncode, 0, p_spawn.stdout + p_spawn.stderr)

        # Crash replay while 'restore' is active with dead PID -> reclaimed cleanly back to P_recovering
        p_rep = _run_driver("replay", "--state-dir", str(sd), "--reclaim-dead-pids")
        self.assertEqual(p_rep.returncode, 0, p_rep.stderr)
        rep_status = json.loads(p_rep.stdout)
        self.assertIn("P_recovering:restore", rep_status["tokens"])
        self.assertIn("P_lock:core:scripts/extra_fixture.py", rep_status["tokens"])

        # Upstream proto digest changes -> invalidates api (P_ready_to_land) AND restore (P_recovering) transitively
        p_inv = _run_driver(
            "verify", "--state-dir", str(sd), "--stream", "proto", "--verdict", "PASS", "--digest", "v2_proto"
        )
        self.assertEqual(p_inv.returncode, 0, p_inv.stderr)
        after_inv = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertIn("P_pending:api", after_inv["tokens"])
        self.assertIn("P_pending:restore", after_inv["tokens"])

        # Re-drive api + restore -> preflight -> land with mid-landing failure -> compensation consumes P_saga_compensate
        for sid in ("api", "restore"):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver("verify", "--state-dir", str(sd), "--stream", sid, "--verdict", "PASS", "--digest", f"v2_{sid}").returncode,
                0,
            )
        self.assertEqual(_run_driver("preflight-all", "--state-dir", str(sd)).returncode, 0)
        p_fail_land = _run_driver("land", "--state-dir", str(sd), "--fail-stream", "restore")
        self.assertEqual(p_fail_land.returncode, 1)
        final_status = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertIn("P_compensated:proto", final_status["tokens"])
        self.assertIn("P_compensated:api", final_status["tokens"])
        self.assertIn("P_failed:restore", final_status["tokens"])
        self.assertNotIn("P_saga_compensate", final_status["tokens"])
        self.assertEqual(final_status["tokens"].count("P_permit:global"), 2)


if __name__ == "__main__":
    unittest.main()
