#!/usr/bin/env python3
"""Tests for ADR 0009 Wave A2: GlobalResourcePool (0 = unlimited) and V2 recovery Saga."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from quintet_rt.quota import (  # noqa: E402
    GlobalResourcePool,
    QuotaLimits,
    read_cpu_usage_pct,
    read_memory_usage_mb,
)

CHECKER = ROOT / "skills/verification/scripts/check-recovery.py"


class QuotaPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "global" / "quota.sqlite3"
        self.pool = GlobalResourcePool(self.db_path)

    def test_limits_validation_rejects_negative_and_bool(self):
        defaults = QuotaLimits()
        self.assertEqual(
            (
                defaults.max_workers,
                defaults.max_per_project,
                defaults.max_per_account,
                defaults.cpu_cap_pct,
                defaults.max_memory_mb,
                defaults.cooldown_sec,
            ),
            (0, 0, 0, 0, 0, 0),
        )
        for field in (
            "max_workers",
            "max_per_project",
            "max_per_account",
            "cpu_cap_pct",
            "max_memory_mb",
            "cooldown_sec",
        ):
            for bad in (-1, True, False, 1.5, "1"):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(ValueError):
                        QuotaLimits(**{field: bad})

    def test_storage_permissions_and_wal_mode(self):
        dir_mode = stat.S_IMODE(os.stat(self.db_path.parent).st_mode)
        file_mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)
        with closing(sqlite3.connect(self.db_path)) as db:
            (mode,) = db.execute("PRAGMA journal_mode").fetchone()
        self.assertEqual(mode.lower(), "wal")

    def test_zero_is_unlimited_across_all_knobs(self):
        limits = QuotaLimits()
        for i in range(20):
            res = self.pool.acquire(
                slot_id=f"slot-{i}",
                project_id="repo-a",
                harness="codex",
                account="acct-1",
                pid=1000 + i,
                limits=limits,
            )
            self.assertTrue(res["acquired"], res)
            self.assertEqual(res["reason"], "ok")
            self.assertEqual(res["active"], i + 1)
            self.assertIsInstance(res["elapsed_ns"], int)
            self.assertGreater(res["elapsed_ns"], 0)

        snap = self.pool.status()
        self.assertEqual(snap["active"], 20)
        self.assertEqual(snap["by_project"], {"repo-a": 20})
        self.assertEqual(snap["by_account"], {"codex:acct-1": 20})

        self.assertTrue(self.pool.release("slot-0"))
        reacq = self.pool.acquire("slot-0", "repo-a", harness="codex", account="acct-1", limits=limits)
        self.assertTrue(reacq["acquired"])

    def test_bounded_limits_across_three_disconnected_repos(self):
        limits = QuotaLimits(max_workers=2, max_per_project=1, max_per_account=1)

        r1 = self.pool.acquire("s1", "repo-a", harness="codex", account="acct-1", pid=101, limits=limits)
        self.assertTrue(r1["acquired"])
        self.assertEqual(r1["active"], 1)

        # Duplicate slot_id rejected.
        dup = self.pool.acquire("s1", "repo-b", harness="claude", account="acct-2", pid=102, limits=limits)
        self.assertFalse(dup["acquired"])
        self.assertEqual(dup["reason"], "slot_already_active")

        # Same project blocked by max_per_project=1.
        same_proj = self.pool.acquire("s2", "repo-a", harness="claude", account="acct-2", pid=102, limits=limits)
        self.assertFalse(same_proj["acquired"])
        self.assertEqual(same_proj["reason"], "max_per_project")

        # Different project, same account blocked by max_per_account=1.
        same_acct = self.pool.acquire("s2", "repo-b", harness="codex", account="acct-1", pid=103, limits=limits)
        self.assertFalse(same_acct["acquired"])
        self.assertEqual(same_acct["reason"], "max_per_account")

        # Different project and different account succeeds (reaches max_workers=2).
        r2 = self.pool.acquire("s2", "repo-b", harness="claude", account="acct-2", pid=104, limits=limits)
        self.assertTrue(r2["acquired"])
        self.assertEqual(r2["active"], 2)

        # Third disconnected repo blocked by max_workers=2.
        r3 = self.pool.acquire("s3", "repo-c", harness="pi", account="acct-3", pid=105, limits=limits)
        self.assertFalse(r3["acquired"])
        self.assertEqual(r3["reason"], "max_workers")
        self.assertEqual(r3["active"], 2)

        # Release one slot -> third repo can now acquire.
        self.assertTrue(self.pool.release("s1"))
        self.assertFalse(self.pool.release("s1"))
        r3_ok = self.pool.acquire("s3", "repo-c", harness="pi", account="acct-3", pid=105, limits=limits)
        self.assertTrue(r3_ok["acquired"])
        self.assertEqual(r3_ok["active"], 2)

        snap = self.pool.status()
        self.assertEqual(snap["by_project"], {"repo-b": 1, "repo-c": 1})
        self.assertEqual(snap["by_account"], {"claude:acct-2": 1, "pi:acct-3": 1})

    def test_reclaim_stale_frees_dead_slots(self):
        self.pool.acquire("alive-1", "repo-a", pid=11)
        self.pool.acquire("dead-1", "repo-b", pid=22)
        self.pool.acquire("dead-2", "repo-c", pid=33)

        reclaimed = self.pool.reclaim_stale(lambda slot: slot["pid"] == 11)
        self.assertEqual(reclaimed, ["dead-1", "dead-2"])

        snap = self.pool.status()
        self.assertEqual(snap["active"], 1)
        self.assertEqual([s["slot_id"] for s in snap["slots"]], ["alive-1"])

    def test_reclaim_stale_respects_cooldown_sec(self):
        self.pool.acquire("dead-cd", "repo-a", harness="codex", account="acct-cd", pid=999999)
        reclaimed = self.pool.reclaim_stale(lambda slot: False)
        self.assertEqual(reclaimed, ["dead-cd"])

        blocked = self.pool.acquire(
            "next-cd", "repo-a", harness="codex", account="acct-cd", limits=QuotaLimits(cooldown_sec=60)
        )
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "cooldown_sec")

        bypass = self.pool.acquire(
            "next-cd-zero", "repo-a", harness="codex", account="acct-cd", limits=QuotaLimits(cooldown_sec=0)
        )
        self.assertTrue(bypass["acquired"])

    def test_cooldown_sec_blocks_until_elapsed_and_zero_bypasses(self):
        self.pool.acquire("s1", "repo-a", harness="codex", account="acct-1")
        self.pool.release("s1")

        blocked = self.pool.acquire(
            "s2", "repo-b", harness="codex", account="acct-1", limits=QuotaLimits(cooldown_sec=60)
        )
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "cooldown_sec")

        # Different account is unaffected.
        other = self.pool.acquire(
            "s-other", "repo-b", harness="codex", account="acct-2", limits=QuotaLimits(cooldown_sec=60)
        )
        self.assertTrue(other["acquired"])

        # cooldown_sec=0 bypasses cooldown completely.
        bypass = self.pool.acquire(
            "s2-bypass", "repo-b", harness="codex", account="acct-1", limits=QuotaLimits(cooldown_sec=0)
        )
        self.assertTrue(bypass["acquired"])
        self.pool.release("s2-bypass")

        # Real 1-second cooldown elapses and allows re-acquire.
        still_blocked = self.pool.acquire(
            "s3", "repo-b", harness="codex", account="acct-1", limits=QuotaLimits(cooldown_sec=1)
        )
        self.assertFalse(still_blocked["acquired"])
        time.sleep(1.05)
        allowed = self.pool.acquire(
            "s3", "repo-b", harness="codex", account="acct-1", limits=QuotaLimits(cooldown_sec=1)
        )
        self.assertTrue(allowed["acquired"])

    def test_cpu_cap_pct_enforced_and_zero_bypasses(self):
        calls = []
        current_cpu = [45.0]

        def cpu_probe():
            calls.append(current_cpu[0])
            return current_cpu[0]

        pool = GlobalResourcePool(self.db_path, cpu_probe=cpu_probe)

        # cpu_cap_pct=0 (unlimited) bypasses probe completely even when CPU is high.
        current_cpu[0] = 99.5
        unlimited = pool.acquire("cpu-0", "repo-a", limits=QuotaLimits(cpu_cap_pct=0))
        self.assertTrue(unlimited["acquired"])
        self.assertEqual(calls, [])

        # Below cap -> allowed.
        current_cpu[0] = 69.9
        ok = pool.acquire("cpu-1", "repo-a", limits=QuotaLimits(cpu_cap_pct=70))
        self.assertTrue(ok["acquired"])
        self.assertEqual(ok["reason"], "ok")
        self.assertEqual(ok["active"], 2)
        self.assertEqual(len(calls), 1)

        # Equal to cap -> rejected without mutating active_slots.
        current_cpu[0] = 70.0
        at_cap = pool.acquire("cpu-2", "repo-a", limits=QuotaLimits(cpu_cap_pct=70))
        self.assertFalse(at_cap["acquired"])
        self.assertEqual(at_cap["reason"], "cpu_cap_pct")
        self.assertEqual(at_cap["cpu_pct"], 70.0)
        self.assertEqual(at_cap["active"], 2)

        # Above cap -> rejected.
        current_cpu[0] = 92.345
        over_cap = pool.acquire("cpu-3", "repo-a", limits=QuotaLimits(cpu_cap_pct=70))
        self.assertFalse(over_cap["acquired"])
        self.assertEqual(over_cap["reason"], "cpu_cap_pct")
        self.assertEqual(over_cap["cpu_pct"], 92.34)
        self.assertEqual(over_cap["active"], 2)
        self.assertEqual(pool.status()["active"], 2)

    def test_max_memory_mb_enforced_and_zero_bypasses(self):
        calls = []
        current_mem = [1024.0]

        def mem_probe():
            calls.append(current_mem[0])
            return current_mem[0]

        pool = GlobalResourcePool(self.db_path, memory_probe=mem_probe)

        # max_memory_mb=0 (unlimited) bypasses probe completely.
        current_mem[0] = 65536.0
        unlimited = pool.acquire("mem-0", "repo-a", limits=QuotaLimits(max_memory_mb=0))
        self.assertTrue(unlimited["acquired"])
        self.assertEqual(calls, [])

        # Below cap -> allowed.
        current_mem[0] = 4095.5
        ok = pool.acquire("mem-1", "repo-a", limits=QuotaLimits(max_memory_mb=4096))
        self.assertTrue(ok["acquired"])
        self.assertEqual(ok["reason"], "ok")
        self.assertEqual(ok["active"], 2)
        self.assertEqual(len(calls), 1)

        # Equal to cap -> rejected without mutating active_slots.
        current_mem[0] = 4096.0
        at_cap = pool.acquire("mem-2", "repo-a", limits=QuotaLimits(max_memory_mb=4096))
        self.assertFalse(at_cap["acquired"])
        self.assertEqual(at_cap["reason"], "max_memory_mb")
        self.assertEqual(at_cap["memory_mb"], 4096.0)
        self.assertEqual(at_cap["active"], 2)

        # Above cap -> rejected.
        current_mem[0] = 8192.25
        over_cap = pool.acquire("mem-3", "repo-a", limits=QuotaLimits(max_memory_mb=4096))
        self.assertFalse(over_cap["acquired"])
        self.assertEqual(over_cap["reason"], "max_memory_mb")
        self.assertEqual(over_cap["memory_mb"], 8192.25)
        self.assertEqual(over_cap["active"], 2)
        self.assertEqual(pool.status()["active"], 2)

    def test_combined_cpu_and_memory_limits_and_probe_validation(self):
        with self.assertRaises(ValueError):
            GlobalResourcePool(self.db_path, cpu_probe="not-callable")
        with self.assertRaises(ValueError):
            GlobalResourcePool(self.db_path, memory_probe=123)

        mem_calls = []
        state = {"cpu": 90.0, "mem": 1000.0}
        pool = GlobalResourcePool(
            self.db_path,
            cpu_probe=lambda: state["cpu"],
            memory_probe=lambda: (mem_calls.append(1) or state["mem"]),
        )
        limits = QuotaLimits(cpu_cap_pct=80, max_memory_mb=2048)

        # CPU fails first -> memory probe not even called.
        r1 = pool.acquire("s1", "repo-a", limits=limits)
        self.assertFalse(r1["acquired"])
        self.assertEqual(r1["reason"], "cpu_cap_pct")
        self.assertEqual(mem_calls, [])

        # CPU passes, memory fails -> rejected on max_memory_mb.
        state["cpu"] = 50.0
        state["mem"] = 3000.0
        r2 = pool.acquire("s1", "repo-a", limits=limits)
        self.assertFalse(r2["acquired"])
        self.assertEqual(r2["reason"], "max_memory_mb")
        self.assertEqual(len(mem_calls), 1)

        # Both pass -> acquired.
        state["mem"] = 1024.0
        r3 = pool.acquire("s1", "repo-a", limits=limits)
        self.assertTrue(r3["acquired"])
        self.assertEqual(r3["reason"], "ok")
        self.assertEqual(r3["active"], 1)

    def test_unreadable_or_invalid_probes_degrade_gracefully(self):
        def broken_probe():
            raise OSError("unreadable /proc")

        for bad_val in (None, float("nan"), float("inf"), -5.0, True, "bad"):
            pool = GlobalResourcePool(
                self.db_path,
                cpu_probe=(lambda v=bad_val: v),
                memory_probe=(lambda v=bad_val: v),
            )
            res = pool.acquire(
                f"graceful-{bad_val}",
                "repo-a",
                limits=QuotaLimits(cpu_cap_pct=50, max_memory_mb=512),
            )
            self.assertTrue(res["acquired"], (bad_val, res))
            self.assertTrue(res.get("probe_unavailable"), res)
            self.assertEqual(len(res.get("warnings") or []), 2, res)

        os_err_pool = GlobalResourcePool(
            self.db_path,
            cpu_probe=broken_probe,
            memory_probe=broken_probe,
        )
        res_err = os_err_pool.acquire(
            "graceful-oserror",
            "repo-a",
            limits=QuotaLimits(cpu_cap_pct=10, max_memory_mb=128),
        )
        self.assertTrue(res_err["acquired"])
        self.assertTrue(res_err.get("probe_unavailable"), res_err)
        self.assertEqual(len(res_err.get("warnings") or []), 2, res_err)

    def test_proc_and_cgroup_v2_readers_deterministic(self):
        base = Path(self.tmpdir.name) / "fakefs"
        cg_root = base / "cgroup"
        cg_leaf = cg_root / "kubepods" / "pod1"
        cg_leaf.mkdir(parents=True)
        cg_self = base / "self_cgroup"
        cg_self.write_text("0::/kubepods/pod1\n", encoding="utf-8")

        meminfo = base / "meminfo"
        meminfo.write_text(
            "MemTotal:       16384000 kB\n"
            "MemFree:         2048000 kB\n"
            "MemAvailable:    6144000 kB\n"
            "Buffers:          512000 kB\n"
            "Cached:          3584000 kB\n",
            encoding="utf-8",
        )

        # Capped cgroup v2 memory.max -> uses memory.current (512 MiB) when no memory.stat exists.
        (cg_leaf / "memory.current").write_text(str(512 * 1024 * 1024) + "\n", encoding="utf-8")
        (cg_leaf / "memory.max").write_text(str(2048 * 1024 * 1024) + "\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo), str(cg_self), str(cg_root)),
            512.0,
            places=2,
        )

        # Cgroup v2 memory.stat subtracts reclaimable page cache (inactive_file preferred over file).
        (cg_leaf / "memory.stat").write_text(
            f"file {256 * 1024 * 1024}\ninactive_file {128 * 1024 * 1024}\n",
            encoding="utf-8",
        )
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo), str(cg_self), str(cg_root)),
            384.0,
            places=2,
        )
        (cg_leaf / "memory.stat").write_text(f"file {200 * 1024 * 1024}\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo), str(cg_self), str(cg_root)),
            312.0,
            places=2,
        )
        (cg_leaf / "memory.stat").unlink()

        # Leaf memory.max = max, parent kubepods/memory.max finite -> inherits parent cgroup cap.
        (cg_leaf / "memory.max").write_text("max\n", encoding="utf-8")
        (cg_leaf.parent / "memory.max").write_text(str(1024 * 1024 * 1024) + "\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo), str(cg_self), str(cg_root)),
            512.0,
            places=2,
        )
        (cg_leaf.parent / "memory.max").unlink()

        # Uncapped cgroup v2 (memory.max = max everywhere) -> uses /proc/meminfo (16384000 - 6144000) / 1024 = 10000 MiB.
        (cg_leaf / "memory.max").write_text("max\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo), str(cg_self), str(cg_root)),
            10000.0,
            places=2,
        )

        # /proc/meminfo without MemAvailable falls back to MemFree + Buffers + Cached.
        meminfo_legacy = base / "meminfo_legacy"
        meminfo_legacy.write_text(
            "MemTotal:       10240000 kB\n"
            "MemFree:         2048000 kB\n"
            "Buffers:         1024000 kB\n"
            "Cached:          2048000 kB\n",
            encoding="utf-8",
        )
        self.assertAlmostEqual(
            read_memory_usage_mb(str(meminfo_legacy), str(cg_self), str(cg_root)),
            5000.0,
            places=2,
        )

        # Missing /proc/meminfo + missing cgroup -> graceful None.
        self.assertIsNone(
            read_memory_usage_mb(str(base / "missing"), str(base / "no_cg"), str(cg_root))
        )

        # /proc/stat delta calculation: busy_delta=75, total_delta=100 -> 75.0%.
        proc_stat = base / "stat"
        proc_stat.write_text("cpu  150 0 25 225 0 0 0 0 0 0\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_cpu_usage_pct(proc_stat=str(proc_stat), prev_stat=(100, 300)),
            75.0,
            places=2,
        )

        # Host loadavg is NEVER divided by cgroup cpu.max (no unit mismatch): 1.5 / 8 host CPUs = 18.75%.
        (cg_leaf / "cpu.max").write_text("200000 100000\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_cpu_usage_pct(
                cgroup_self=str(cg_self),
                cgroup_root=str(cg_root),
                loadavg_fn=lambda: (1.5, 1.0, 0.8),
                cpu_count_fn=lambda: 8,
            ),
            18.75,
            places=2,
        )

        # Cgroup v2 cpu.stat usage_usec delta normalized by cpu.max (1.5s CPU used in 1.0s on 2-CPU cgroup = 75.0%).
        (cg_leaf / "cpu.stat").write_text("usage_usec 2500000\nuser_usec 2000000\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_cpu_usage_pct(
                cgroup_self=str(cg_self),
                cgroup_root=str(cg_root),
                cpu_count_fn=lambda: 8,
                prev_cgroup_cpu=(1000000, 10.0),
                now_fn=lambda: 11.0,
            ),
            75.0,
            places=2,
        )

        # Uncapped cpu.max -> normalizes by host cpu_count (8 CPUs: 2.0 / 8 * 100 = 25.0%).
        (cg_leaf / "cpu.max").write_text("max 100000\n", encoding="utf-8")
        self.assertAlmostEqual(
            read_cpu_usage_pct(
                cgroup_self=str(cg_self),
                cgroup_root=str(cg_root),
                loadavg_fn=lambda: (2.0, 1.0, 0.8),
                cpu_count_fn=lambda: 8,
            ),
            25.0,
            places=2,
        )

        # Unavailable loadavg -> graceful None.
        def no_loadavg():
            raise OSError("unsupported")

        self.assertIsNone(read_cpu_usage_pct(loadavg_fn=no_loadavg))


class RecoveryUnlimitedAndSagaTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.ledger = Path(self.tmpdir.name) / "recovery.sqlite3"

    def run_cli(self, *args, code=0, ledger_first=True):
        cmd = [sys.executable, "-B", str(CHECKER)]
        if ledger_first:
            cmd.extend(["--ledger", str(self.ledger), *args])
        else:
            cmd.extend([args[0], "--ledger", str(self.ledger), *args[1:]])
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stderr if code else json.loads(result.stdout)

    def test_limit_zero_and_stagnation_zero_allow_over_ten_attempts(self):
        self.run_cli("init", "--limit", "-1", code=2)
        self.run_cli("init", "--stagnation", "-1", code=2)

        init_out = self.run_cli("init", "--limit", "0", "--stagnation", "0")
        self.assertEqual(init_out, {"limit": 0, "stagnation_limit": 0, "scopes": {}})

        self.run_cli("baseline", "api", "--failure", "test:flaky", "--evidence", "Initial failure")
        for attempt in range(1, 13):
            self.run_cli(
                "begin", "api", "--attempt", str(attempt), "--kind", "edit", "--evidence", f"Try {attempt}"
            )
            out = self.run_cli(
                "finish", "api", "--attempt", str(attempt), "--result", "fail",
                "--failure", "test:flaky", "--evidence", f"Still failing on try {attempt}"
            )
            scope = out["scopes"]["api"]
            self.assertEqual(scope["state"], "ready")
            self.assertIsNone(scope["remaining"])
            self.assertEqual(scope["used"], attempt)
            self.assertEqual(scope["next_attempt"], attempt + 1)

        self.run_cli("begin", "api", "--attempt", "13", "--kind", "edit", "--evidence", "Final fix")
        passed = self.run_cli(
            "finish", "api", "--attempt", "13", "--result", "pass", "--evidence", "Vera PASS"
        )
        self.assertEqual(passed["scopes"]["api"]["state"], "complete")

    def test_federation_record_and_reverse_compensation_plan(self):
        empty = self.run_cli("federation-plan", ledger_first=False)
        self.assertEqual(empty, {"landed": [], "failed": [], "reverted": [], "compensation": []})
        self.assertFalse(self.ledger.exists())

        self.run_cli(
            "federation-record", "--project", "proto", "--ref", "main@aaa111",
            "--status", "landed", ledger_first=False
        )
        self.run_cli(
            "federation-record", "--project", "api", "--ref", "main@bbb222",
            "--status", "landed", ledger_first=True
        )

        # No failure yet -> compensation plan must be empty.
        ok_plan = self.run_cli("federation-plan", ledger_first=False)
        self.assertEqual([x["project"] for x in ok_plan["landed"]], ["proto", "api"])
        self.assertEqual(ok_plan["failed"], [])
        self.assertEqual(ok_plan["compensation"], [])

        # Third repo fails -> deterministic reverse-order compensation: api then proto.
        self.run_cli(
            "federation-record", "--project", "web", "--ref", "main@ccc333",
            "--status", "failed", "--detail", "non-fast-forward", ledger_first=False
        )
        fail_plan = self.run_cli("federation-plan", ledger_first=True)
        self.assertEqual([x["project"] for x in fail_plan["landed"]], ["proto", "api"])
        self.assertEqual([x["project"] for x in fail_plan["failed"]], ["web"])
        self.assertEqual(fail_plan["failed"][0]["detail"], "non-fast-forward")
        self.assertEqual([s["project"] for s in fail_plan["compensation"]], ["api", "proto"])
        self.assertEqual([s["order"] for s in fail_plan["compensation"]], [1, 2])
        self.assertEqual([s["action"] for s in fail_plan["compensation"]], ["revert", "revert"])
        self.assertEqual([s["ref"] for s in fail_plan["compensation"]], ["main@bbb222", "main@aaa111"])

        # Marking api reverted removes it from remaining compensation steps.
        self.run_cli(
            "federation-record", "--project", "api", "--ref", "main@bbb222",
            "--status", "reverted", "--detail", "reverted cleanly", ledger_first=False
        )
        after_revert = self.run_cli("federation-plan", ledger_first=False)
        self.assertEqual([x["project"] for x in after_revert["reverted"]], ["api"])
        self.assertEqual([s["project"] for s in after_revert["compensation"]], ["proto"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
