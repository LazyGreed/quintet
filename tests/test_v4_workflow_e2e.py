#!/usr/bin/env python3
"""End-to-end CLI tests for skills/verification/scripts/v4-driver.py (ADR 0010)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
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
BOARD_PATH = REPO_ROOT / "skills" / "verification" / "scripts" / "v4-board.py"


def _run_driver(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(DRIVER_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _run_board(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(BOARD_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _load_driver_module():
    spec = importlib.util.spec_from_file_location("v4_driver_test_mod", str(DRIVER_PATH))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["v4_driver_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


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

    def test_11_extend_invalidates_ready_downstream_on_unverified_upstream(self) -> None:
        plan_path = self._write_json(
            "extend_inv.json",
            {
                "streams": [
                    {"id": "a", "project": "core", "write": ["src/a.py"]},
                    {"id": "b", "project": "core", "write": ["src/b.py"]},
                    {"id": "c", "project": "core", "write": ["src/c.py"], "depends": ["b"]},
                ],
                "limits": {"max_workers": 2},
            },
        )
        sd = self.root / "state_extend_inv"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)

        # Leave 'a' in P_pending; drive 'b' and 'c' all the way to P_ready_to_land
        for sid in ("b", "c"):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", sid).returncode, 0)
            self.assertEqual(
                _run_driver(
                    "verify", "--state-dir", str(sd), "--stream", sid,
                    "--verdict", "PASS", "--digest", f"d_{sid}",
                ).returncode,
                0,
            )

        # Add edge a -> b while 'a' is still P_pending -> 'b' and transitive 'c' must be invalidated to P_pending
        p_ext = _run_driver("extend", "--state-dir", str(sd), "--add-edge", "a:b")
        self.assertEqual(p_ext.returncode, 0, p_ext.stdout + p_ext.stderr)
        ext_res = json.loads(p_ext.stdout)
        self.assertEqual(ext_res["transition"], "T_extend")
        self.assertEqual(ext_res["invalidated"], ["b", "c"])

        status = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertIn("P_pending:a", status["tokens"])
        self.assertIn("P_pending:b", status["tokens"])
        self.assertIn("P_pending:c", status["tokens"])
        self.assertNotIn("P_ready_to_land:b", status["tokens"])
        self.assertNotIn("P_ready_to_land:c", status["tokens"])
        self.assertNotIn("P_contract:b->c", status["tokens"])
        self.assertIn("P_lock:core:src/b.py", status["tokens"])
        self.assertIn("P_lock:core:src/c.py", status["tokens"])
        self.assertEqual(status["tokens"].count("P_permit:global"), 2)

        # Attempting to spawn 'b' before 'a' is verified must now fail closed
        p_bad_spawn = _run_driver("spawn", "--state-dir", str(sd), "--stream", "b")
        self.assertEqual(p_bad_spawn.returncode, 1)

    def test_12_extend_rollback_on_persist_failure_no_desync(self) -> None:
        import argparse
        import importlib.util

        plan_path = self._write_json(
            "extend_rb.json",
            {
                "streams": [
                    {"id": "s1", "project": "core", "write": ["src/s1.py"]},
                ],
                "limits": {"max_workers": 2},
            },
        )
        sd = self.root / "state_extend_rb"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)

        net_before = (sd / "net.json").read_text(encoding="utf-8")
        ledger_net_before = (sd / "ledger-net.json").read_text(encoding="utf-8")
        events_before = (sd / "net-events.jsonl").read_text(encoding="utf-8")
        marking_before = (sd / "net-marking.json").read_text(encoding="utf-8")

        spec = importlib.util.spec_from_file_location("v4_driver_test_rb", DRIVER_PATH)
        assert spec is not None and spec.loader is not None
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)

        orig_write = drv._atomic_write_json_0600

        def _boom_on_ledger_net(path: Path, data: dict) -> None:
            if path.name == "ledger-net.json":
                raise OSError("simulated disk full on ledger-net.json")
            orig_write(path, data)

        drv._atomic_write_json_0600 = _boom_on_ledger_net
        try:
            args = argparse.Namespace(
                state_dir=str(sd),
                add_edge=[],
                add_lock=[],
                add_stream_json=[json.dumps({"id": "s2", "project": "core", "write": ["src/s2.py"]})],
                add_plan=None,
            )
            with self.assertRaises(OSError):
                drv._cmd_extend(args)
        finally:
            drv._atomic_write_json_0600 = orig_write

        # Zero desync across net.json, ledger-net.json, net-events.jsonl, and net-marking.json
        self.assertEqual((sd / "net.json").read_text(encoding="utf-8"), net_before)
        self.assertEqual((sd / "ledger-net.json").read_text(encoding="utf-8"), ledger_net_before)
        self.assertEqual((sd / "net-events.jsonl").read_text(encoding="utf-8"), events_before)
        self.assertEqual((sd / "net-marking.json").read_text(encoding="utf-8"), marking_before)

    def test_13_concurrent_verify_atomic_locked(self) -> None:
        plan_path = self._write_json(
            "conc_verify.json",
            {
                "streams": [
                    {"id": "s1", "project": "core", "write": ["src/s1.py"]},
                    {"id": "s2", "project": "core", "write": ["src/s2.py"]},
                    {"id": "s3", "project": "core", "write": ["src/s3.py"]},
                ],
                "limits": {"max_workers": 3},
            },
        )
        sd = self.root / "state_conc_verify"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)
        for sid in ("s1", "s2", "s3"):
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", sid).returncode, 0)

        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(DRIVER_PATH),
                    "verify",
                    "--state-dir",
                    str(sd),
                    "--stream",
                    sid,
                    "--verdict",
                    "PASS",
                    "--digest",
                    f"dig_{sid}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for sid in ("s1", "s2", "s3")
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, out + err)

        rep = _run_driver("replay", "--state-dir", str(sd))
        self.assertEqual(rep.returncode, 0, rep.stderr)
        marking = json.loads(rep.stdout)
        for sid in ("s1", "s2", "s3"):
            self.assertIn(f"P_ready_to_land:{sid}", marking["tokens"])
        self.assertEqual(marking["tokens"].count("P_permit:global"), 3)

    def test_14_typed_failure_classes_recovery_hints_and_stagnation_intact(self) -> None:
        plan_path = self._write_json(
            "typed_fail.json",
            {
                "streams": [
                    {"id": "s1", "project": "core", "write": ["src/s1.py"]},
                ],
                "limits": {"max_workers": 2, "attempt_limit": 0, "stagnation_limit": 2},
            },
        )
        sd = self.root / "state_typed_fail"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "s1").returncode, 0)

        # Invalid failure_class rejected by CLI (exit 2)
        p_bad = _run_driver(
            "verify", "--state-dir", str(sd), "--stream", "s1",
            "--verdict", "FAIL", "--failure-class", "not_a_class",
        )
        self.assertEqual(p_bad.returncode, 2)

        # First FAIL with flake + error_hash h1 -> T_recover with recovery_hint
        p1 = _run_driver(
            "verify", "--state-dir", str(sd), "--stream", "s1",
            "--verdict", "FAIL", "--failure-class", "flake",
            "--error-hash", "h_flake_1", "--failure-message", "transient network timeout",
        )
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        r1 = json.loads(p1.stdout)
        self.assertEqual(r1["transition"], "T_recover")
        self.assertEqual(r1["failure_class"], "flake")
        self.assertEqual(r1["error_hash"], "h_flake_1")
        self.assertIn("Immediate retry", r1["recovery_hint"])
        self.assertEqual(r1["last_failure"], "transient network timeout")

        st1 = json.loads(_run_driver("status", "--state-dir", str(sd)).stdout)
        self.assertEqual(st1["streams"]["s1"]["failure_class"], "flake")
        self.assertEqual(st1["streams"]["s1"]["error_hash"], "h_flake_1")
        self.assertIn("Immediate retry", st1["streams"]["s1"]["recovery_hint"])

        # Recover and hit stagnation circuit-breaker with same error_hash -> T_halt
        self.assertEqual(_run_driver("recover", "--state-dir", str(sd), "--stream", "s1").returncode, 0)
        p2 = _run_driver(
            "verify", "--state-dir", str(sd), "--stream", "s1",
            "--verdict", "FAIL", "--failure-class", "flake",
            "--error-hash", "h_flake_1",
        )
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        r2 = json.loads(p2.stdout)
        self.assertEqual(r2["transition"], "T_halt")
        self.assertTrue(r2["halted"])
        self.assertEqual(r2["repeat_count"], 2)
        self.assertEqual(r2["failure_class"], "flake")
        self.assertEqual(r2["error_hash"], "h_flake_1")

    def test_15_brief_compiler_spawn_retry_verify_synthetic(self) -> None:
        plan_path = self._write_json(
            "brief_synth.json",
            {
                "streams": [
                    {
                        "id": "a",
                        "project": "lib",
                        "write": ["lib/api.py", "lib/schema.json"],
                        "contract_exports": ["lib/schema.json"],
                    },
                    {
                        "id": "b",
                        "project": "app",
                        "write": ["app/main.py"],
                        "depends": ["a"],
                    },
                ],
                "limits": {"max_workers": 2, "attempt_limit": 3, "stagnation_limit": 2},
            },
        )
        sd = self.root / "state_brief_synth"
        self.assertEqual(_run_driver("init", "--plan", str(plan_path), "--state-dir", str(sd)).returncode, 0)

        # 1. T_spawn brief inferred for pending stream 'a'
        p_a_md = _run_driver("brief", "--run-dir", str(sd), "--stream", "a")
        self.assertEqual(p_a_md.returncode, 0, p_a_md.stderr)
        self.assertIn("STREAM a  TRANSITION T_spawn", p_a_md.stdout)
        self.assertIn("WRITE OWNERSHIP: lib/api.py, lib/schema.json", p_a_md.stdout)
        self.assertNotIn("## UPSTREAM_DIFFS", p_a_md.stdout)
        self.assertNotIn("## LAST_FAILURE", p_a_md.stdout)

        # Spawn and verify 'a' PASS
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "a").returncode, 0)
        dig_a = "1" * 64
        self.assertEqual(
            _run_driver(
                "verify", "--state-dir", str(sd), "--stream", "a",
                "--verdict", "PASS", "--digest", dig_a,
            ).returncode,
            0,
        )

        # 2. T_spawn brief for 'b' includes exact CONTRACT_BINDINGS from 'a' and omits upstream_diffs in synthetic mode
        p_b_json = _run_driver("brief", "--run-dir", str(sd), "--stream", "b", "--format", "json")
        self.assertEqual(p_b_json.returncode, 0, p_b_json.stderr)
        b_data = json.loads(p_b_json.stdout)
        self.assertEqual(b_data["transition"], "T_spawn")
        self.assertEqual(b_data["write_ownership"], ["app/main.py"])
        self.assertEqual(len(b_data["contract_bindings"]), 1)
        self.assertEqual(b_data["contract_bindings"][0]["upstream"], "a")
        self.assertEqual(b_data["contract_bindings"][0]["paths"], ["lib/schema.json"])
        self.assertEqual(b_data["contract_bindings"][0]["expected_digest"], dig_a)
        self.assertEqual(b_data["upstream_diffs"], [])
        self.assertIsNone(b_data["last_failure"])

        # 3. Spawn 'b' -> brief infers T_verify
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "b").returncode, 0)
        p_b_ver = _run_driver("brief", "--run-dir", str(sd), "--stream", "b", "--format", "json")
        self.assertEqual(p_b_ver.returncode, 0, p_b_ver.stderr)
        self.assertEqual(json.loads(p_b_ver.stdout)["transition"], "T_verify")

        # 4. Fail 'b' with contract_drift -> brief infers T_retry and includes LAST_FAILURE fingerprint
        self.assertEqual(
            _run_driver(
                "verify", "--state-dir", str(sd), "--stream", "b",
                "--verdict", "FAIL", "--failure-class", "contract_drift",
                "--error-hash", "eh_drift_99", "--failure-message", "schema digest mismatch",
            ).returncode,
            0,
        )
        p_b_retry_md = _run_driver("brief", "--run-dir", str(sd), "--stream", "b")
        self.assertEqual(p_b_retry_md.returncode, 0, p_b_retry_md.stderr)
        self.assertIn("TRANSITION T_retry", p_b_retry_md.stdout)
        self.assertIn("## LAST_FAILURE", p_b_retry_md.stdout)
        self.assertIn("failure_class: contract_drift", p_b_retry_md.stdout)
        self.assertIn("error_hash: eh_drift_99", p_b_retry_md.stdout)
        self.assertIn("schema digest mismatch", p_b_retry_md.stdout)


    def test_16_classify_failure_precedence_brief_fields_workspace_account_and_preflight_exec(self) -> None:
        # Load driver module directly to test _classify_failure precedence
        import importlib.util

        spec = importlib.util.spec_from_file_location("v4_driver_test_mod", str(DRIVER_PATH))
        assert spec and spec.loader
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)

        # Test failure containing "conflict" or "contract" must still classify as test_fail
        self.assertEqual(
            drv._classify_failure(
                "pytest failed: AssertionError: contract conflict in unit test",
                default="test_fail",
            ),
            "test_fail",
        )
        self.assertEqual(
            drv._classify_failure(
                "AssertionError: merge conflict handler test failed",
                default="unknown",
            ),
            "test_fail",
        )

        # Plan with GOAL, READS, DO NOT EDIT, ACCEPT + workspaces with account
        plan = self._write_json(
            "rich_plan.json",
            {
                "streams": [
                    {
                        "id": "s1",
                        "project": "alpha",
                        "write": ["src/a.py"],
                        "reads": ["docs/spec.md"],
                        "goal": "Implement parser",
                        "do_not_edit": ["src/frozen.py"],
                        "accept": "pytest -q tests/test_a.py",
                    }
                ]
            },
        )
        ws = self._write_json(
            "ws.json",
            {
                "projects": {
                    "alpha": {
                        "repo_root": str(self.root / "alpha"),
                        "default_branch": "main",
                        "account": "acct-alpha",
                    }
                }
            },
        )
        sd = self.root / "rich_state"
        p_init = _run_driver("init", "--plan", str(plan), "--workspaces", str(ws), "--state-dir", str(sd))
        self.assertEqual(p_init.returncode, 0, p_init.stderr)

        net_data = json.loads((sd / "net.json").read_text(encoding="utf-8"))
        self.assertEqual(net_data["workspaces"]["alpha"]["account"], "acct-alpha")

        # Extend via --add-plan should inherit workspaces from existing net
        add_plan = self._write_json(
            "add_plan.json",
            {
                "streams": [
                    {"id": "s2", "project": "alpha", "write": ["src/b.py"], "depends": ["s1"]}
                ]
            },
        )
        p_ext = _run_driver("extend", "--state-dir", str(sd), "--add-plan", str(add_plan))
        self.assertEqual(p_ext.returncode, 0, p_ext.stderr)
        net_data2 = json.loads((sd / "net.json").read_text(encoding="utf-8"))
        self.assertEqual(net_data2["streams"]["s2"]["repo"], str(self.root / "alpha"))

        # Brief should render GOAL, READS, DO NOT EDIT, ACCEPT
        p_brief = _run_driver("brief", "--state-dir", str(sd), "--stream", "s1")
        self.assertEqual(p_brief.returncode, 0, p_brief.stderr)
        self.assertIn("GOAL: Implement parser", p_brief.stdout)
        self.assertIn("READS: docs/spec.md", p_brief.stdout)
        self.assertIn("DO NOT EDIT: src/frozen.py", p_brief.stdout)
        self.assertIn("ACCEPT: pytest -q tests/test_a.py", p_brief.stdout)

        # preflight-all --exec must fail closed when streams have no real repo_root/ref bindings
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "s1").returncode, 0)
        self.assertEqual(
            _run_driver("verify", "--state-dir", str(sd), "--stream", "s1", "--verdict", "PASS").returncode,
            0,
        )
        self.assertEqual(_run_driver("spawn", "--state-dir", str(sd), "--stream", "s2").returncode, 0)
        self.assertEqual(
            _run_driver("verify", "--state-dir", str(sd), "--stream", "s2", "--verdict", "PASS").returncode,
            0,
        )
        p_pre = _run_driver("preflight-all", "--state-dir", str(sd), "--exec")
        self.assertEqual(p_pre.returncode, 1)
        pre_out = json.loads(p_pre.stdout)
        reasons = {c["reason"] for c in pre_out["conflicts"]}
        self.assertIn("missing_real_binding", reasons)
        self.assertIn("no_real_streams", reasons)



class TestV4DriverSmatExtensions(unittest.TestCase):
    def test_wait_wake_propose_stream_and_context_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([{"id": "s1", "project": "app", "write": ["src/a.py"], "context_mode": "inherit_parent"}]),
                encoding="utf-8",
            )
            r_init = _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path), "--limits-json", json.dumps({"max_workers": 1}))
            self.assertEqual(r_init.returncode, 0, r_init.stderr)

            r_spawn = _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s1")
            self.assertEqual(r_spawn.returncode, 0, r_spawn.stderr)

            prop_s2 = json.dumps({"stream_id": "s2", "project": "app", "write_paths": ["src/b.py"], "proposer_stream": "s1"})
            r_ext = _run_driver("extend", "--state-dir", str(state_dir), "--propose-stream", prop_s2)
            self.assertEqual(r_ext.returncode, 0, r_ext.stderr)

            prop_s3_bad = json.dumps({"stream_id": "s3", "project": "app", "write_paths": ["src/b.py"], "proposer_stream": "s1"})
            r_ext_bad = _run_driver("extend", "--state-dir", str(state_dir), "--propose-stream", prop_s3_bad)
            self.assertNotEqual(r_ext_bad.returncode, 0)

            r_wait = _run_driver("wait", "--state-dir", str(state_dir), "--stream", "s1", "--reason", "awaiting_peer", "--wake-on", "s2")
            self.assertEqual(r_wait.returncode, 0, r_wait.stderr)
            self.assertEqual(json.loads(r_wait.stdout)["state"], "P_waiting:s1")

            r_spawn2 = _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s2")
            self.assertEqual(r_spawn2.returncode, 0, r_spawn2.stderr)

            r_brief = _run_driver("brief", "--run-dir", str(state_dir), "--stream", "s1", "--format", "json")
            self.assertEqual(r_brief.returncode, 0, r_brief.stderr)
            self.assertEqual(json.loads(r_brief.stdout)["context_mode"], "inherit_parent")

            r_ver2 = _run_driver("verify", "--state-dir", str(state_dir), "--stream", "s2", "--verdict", "PASS")
            self.assertEqual(r_ver2.returncode, 0, r_ver2.stderr)
            r_wake = _run_driver("wake", "--state-dir", str(state_dir), "--stream", "s1")
            self.assertEqual(r_wake.returncode, 0, r_wake.stderr)
            self.assertEqual(json.loads(r_wake.stdout)["state"], "P_active:s1")

    def test_compensate_waiting_stream_with_locks_and_wait_meta_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([{"id": "s1", "project": "app", "write": ["src/a.py"]}]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            r_wait = _run_driver(
                "wait",
                "--state-dir",
                str(state_dir),
                "--stream",
                "s1",
                "--reason",
                "awaiting_review",
                "--wake-on",
                "review_ok",
                "--wait-until",
                future_iso,
            )
            self.assertEqual(r_wait.returncode, 0, r_wait.stderr)

            r_comp = _run_driver("compensate", "--state-dir", str(state_dir))
            self.assertEqual(r_comp.returncode, 0, r_comp.stderr)
            comp_out = json.loads(r_comp.stdout)
            self.assertIn("P_lock:app:src/a.py", comp_out["released_locks"])

            status = json.loads(_run_driver("status", "--state-dir", str(state_dir)).stdout)
            self.assertNotIn("P_waiting:s1", status["tokens"])
            self.assertIn("P_compensated:s1", status["tokens"])
            self.assertIn("P_lock:app:src/a.py", status["tokens"])
            s1_meta = status["streams"]["s1"]
            self.assertIsNone(s1_meta.get("wait_reason"))
            self.assertIsNone(s1_meta.get("wake_on"))
            self.assertIsNone(s1_meta.get("wait_until"))

    def test_compensate_waiting_failed_stream_and_lockless_waiting_stream(self) -> None:
        driver_mod = _load_driver_module()
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([
                    {"id": "s1", "project": "app", "write": ["src/a.py"]},
                    {"id": "s2", "project": "app", "write": []},
                ]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s2").returncode,
                0,
            )
            self.assertEqual(
                _run_driver("wait", "--state-dir", str(state_dir), "--stream", "s1", "--reason", "r1", "--wake-on", "e1").returncode,
                0,
            )
            self.assertEqual(
                _run_driver("wait", "--state-dir", str(state_dir), "--stream", "s2", "--reason", "r2", "--wake-on", "e2").returncode,
                0,
            )
            net = json.loads((state_dir / "net.json").read_text(encoding="utf-8"))
            ledger = driver_mod.v4_ledger.NetLedger(state_dir)
            terminal: list[str] = []
            _, released = driver_mod._execute_compensation(
                net, ledger, ["s1", "s2"], failed_stream="s1", terminal_streams_out=terminal
            )
            self.assertIn("P_lock:app:src/a.py", released)
            self.assertEqual(terminal, ["s1", "s2"])

            status = json.loads(_run_driver("status", "--state-dir", str(state_dir)).stdout)
            self.assertNotIn("P_waiting:s1", status["tokens"])
            self.assertNotIn("P_waiting:s2", status["tokens"])
            self.assertIn("P_failed:s1", status["tokens"])
            self.assertIn("P_compensated:s2", status["tokens"])
            for sid in ("s1", "s2"):
                self.assertIsNone(status["streams"][sid].get("wait_reason"))
                self.assertIsNone(status["streams"][sid].get("wake_on"))
                self.assertIsNone(status["streams"][sid].get("wait_until"))

    def test_wait_until_validation_and_utc_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([{"id": "s1", "project": "app", "write": ["src/a.py"]}]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )

            past_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            for bad in ("2099-01-01T00:00:00", "2099-01-01", "not-a-timestamp", "", past_iso):
                r_bad = _run_driver(
                    "wait", "--state-dir", str(state_dir), "--stream", "s1", "--wait-until", bad
                )
                self.assertEqual(r_bad.returncode, 2, f"expected exit 2 for {bad!r}, got {r_bad.returncode}: {r_bad.stderr}")

            # Non-UTC offset (+05:30) normalized to UTC ...Z
            future_utc = (datetime.now(timezone.utc) + timedelta(hours=4)).replace(microsecond=0)
            tz_plus = timezone(timedelta(hours=5, minutes=30))
            offset_str = future_utc.astimezone(tz_plus).isoformat()
            expected_utc = future_utc.isoformat().replace("+00:00", "Z")
            r_ok1 = _run_driver(
                "wait", "--state-dir", str(state_dir), "--stream", "s1", "--wait-until", offset_str
            )
            self.assertEqual(r_ok1.returncode, 0, r_ok1.stderr)
            self.assertEqual(json.loads(r_ok1.stdout)["wait_until"], expected_utc)
            status1 = json.loads(_run_driver("status", "--state-dir", str(state_dir)).stdout)
            self.assertEqual(status1["streams"]["s1"]["wait_until"], expected_utc)

            # Wake, then test lowercase 'z' normalized to uppercase 'Z'
            self.assertEqual(
                _run_driver("wake", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )
            future_lower_z = future_utc.strftime("%Y-%m-%dT%H:%M:%Sz")
            r_ok2 = _run_driver(
                "wait", "--state-dir", str(state_dir), "--stream", "s1", "--wait-until", future_lower_z
            )
            self.assertEqual(r_ok2.returncode, 0, r_ok2.stderr)
            self.assertEqual(json.loads(r_ok2.stdout)["wait_until"], expected_utc)
            status2 = json.loads(_run_driver("status", "--state-dir", str(state_dir)).stdout)
            self.assertEqual(status2["streams"]["s1"]["wait_until"], expected_utc)

    def test_extend_add_edge_invalidates_waiting_consumer_and_clears_wait_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([
                    {"id": "u", "project": "app", "write": ["src/u.py"]},
                    {"id": "v", "project": "app", "write": ["src/v.py"]},
                ]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "v").returncode,
                0,
            )
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.assertEqual(
                _run_driver(
                    "wait",
                    "--state-dir",
                    str(state_dir),
                    "--stream",
                    "v",
                    "--reason",
                    "blocked",
                    "--wake-on",
                    "sig",
                    "--wait-until",
                    future_iso,
                ).returncode,
                0,
            )
            r_ext = _run_driver("extend", "--state-dir", str(state_dir), "--add-edge", "u:v")
            self.assertEqual(r_ext.returncode, 0, r_ext.stderr)
            self.assertIn("v", json.loads(r_ext.stdout)["invalidated"])

            status = json.loads(_run_driver("status", "--state-dir", str(state_dir)).stdout)
            self.assertNotIn("P_waiting:v", status["tokens"])
            self.assertIn("P_pending:v", status["tokens"])
            self.assertIn("P_lock:app:src/v.py", status["tokens"])
            v_meta = status["streams"]["v"]
            self.assertIsNone(v_meta.get("wait_reason"))
            self.assertIsNone(v_meta.get("wake_on"))
            self.assertIsNone(v_meta.get("wait_until"))

    def test_brief_waiting_infers_t_wake_and_accepts_explicit_t_wake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([{"id": "s1", "project": "app", "write": ["src/a.py"]}]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            self.assertEqual(
                _run_driver("spawn", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )
            self.assertEqual(
                _run_driver("wait", "--state-dir", str(state_dir), "--stream", "s1").returncode,
                0,
            )
            r_inferred = _run_driver("brief", "--run-dir", str(state_dir), "--stream", "s1", "--format", "json")
            self.assertEqual(r_inferred.returncode, 0, r_inferred.stderr)
            self.assertEqual(json.loads(r_inferred.stdout)["transition"], "T_wake")

            r_explicit = _run_driver(
                "brief",
                "--run-dir",
                str(state_dir),
                "--stream",
                "s1",
                "--transition",
                "T_wake",
                "--format",
                "json",
            )
            self.assertEqual(r_explicit.returncode, 0, r_explicit.stderr)
            self.assertEqual(json.loads(r_explicit.stdout)["transition"], "T_wake")

    def test_board_claims_pruned_on_land_halt_and_compensate(self) -> None:
        def _setup_run(tmp: str, name: str, limits: dict | None = None) -> Path:
            sd = Path(tmp) / name
            pp = Path(tmp) / f"{name}.json"
            plan = {"streams": [{"id": "s1", "project": "app", "write": ["src/a.py"]}]}
            if limits:
                plan["limits"] = limits
            pp.write_text(json.dumps(plan), encoding="utf-8")
            self.assertEqual(_run_driver("init", "--state-dir", str(sd), "--plan", str(pp)).returncode, 0)
            self.assertEqual(_run_board("init", "--run-dir", str(sd)).returncode, 0)
            self.assertEqual(
                _run_board("post", "--run-dir", str(sd), "--stream", "s1", "--type", "claim", "--title", "Claim").returncode,
                0,
            )
            self.assertEqual(
                _run_board("post", "--run-dir", str(sd), "--stream", "s1", "--type", "finding", "--title", "Finding").returncode,
                0,
            )
            self.assertEqual(
                _run_board("post", "--run-dir", str(sd), "--stream", "s1", "--type", "interface", "--title", "Interface").returncode,
                0,
            )
            return sd

        with tempfile.TemporaryDirectory() as tmp:
            # 1. T_land
            sd_land = _setup_run(tmp, "land")
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_land), "--stream", "s1").returncode, 0)
            self.assertEqual(_run_driver("verify", "--state-dir", str(sd_land), "--stream", "s1", "--verdict", "PASS").returncode, 0)
            self.assertEqual(_run_driver("preflight-all", "--state-dir", str(sd_land)).returncode, 0)
            r_land = _run_driver("land", "--state-dir", str(sd_land))
            self.assertEqual(r_land.returncode, 0, r_land.stderr)
            notes_land = json.loads(_run_board("search", "--run-dir", str(sd_land)).stdout)["notes"]
            self.assertEqual({n["type"] for n in notes_land}, {"finding", "interface"})

            # 2. T_halt
            sd_halt = _setup_run(tmp, "halt", limits={"attempt_limit": 1, "stagnation_limit": 1})
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_halt), "--stream", "s1").returncode, 0)
            r_halt = _run_driver("verify", "--state-dir", str(sd_halt), "--stream", "s1", "--verdict", "FAIL", "--error-hash", "e1")
            self.assertEqual(r_halt.returncode, 0, r_halt.stderr)
            self.assertTrue(json.loads(r_halt.stdout)["halted"])
            notes_halt = json.loads(_run_board("search", "--run-dir", str(sd_halt)).stdout)["notes"]
            self.assertEqual({n["type"] for n in notes_halt}, {"finding", "interface"})

            # 3. T_compensate (unlanded P_waiting stream)
            sd_comp = _setup_run(tmp, "comp")
            self.assertEqual(_run_driver("spawn", "--state-dir", str(sd_comp), "--stream", "s1").returncode, 0)
            self.assertEqual(_run_driver("wait", "--state-dir", str(sd_comp), "--stream", "s1").returncode, 0)
            r_comp = _run_driver("compensate", "--state-dir", str(sd_comp))
            self.assertEqual(r_comp.returncode, 0, r_comp.stderr)
            notes_comp = json.loads(_run_board("search", "--run-dir", str(sd_comp)).stdout)["notes"]
            self.assertEqual({n["type"] for n in notes_comp}, {"finding", "interface"})

    def test_extend_propose_stream_long_inline_json_no_enametoolong(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps([{"id": "s1", "project": "app", "write": ["src/a.py"]}]),
                encoding="utf-8",
            )
            self.assertEqual(
                _run_driver("init", "--state-dir", str(state_dir), "--plan", str(plan_path)).returncode,
                0,
            )
            long_goal = "x" * 400
            long_prop = json.dumps({
                "stream_id": "s2",
                "project": "app",
                "write_paths": ["src/b.py"],
                "goal": long_goal,
            })
            self.assertGreater(len(long_prop), 255)
            r_ext = _run_driver("extend", "--state-dir", str(state_dir), "--propose-stream", long_prop)
            self.assertEqual(r_ext.returncode, 0, r_ext.stderr)
            self.assertIn("s2", json.loads(r_ext.stdout)["added_streams"])


if __name__ == "__main__":
    unittest.main()
