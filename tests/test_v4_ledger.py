#!/usr/bin/env python3
"""Unit tests for skills/verification/scripts/v4-ledger.py."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
import shutil
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


def _locate_ledger_script() -> Path:
    repo_candidate = Path(__file__).resolve().parent.parent / "skills" / "verification" / "scripts" / "v4-ledger.py"
    if repo_candidate.is_file():
        return repo_candidate
    local_candidate = Path(__file__).resolve().parent / "v4-ledger.py"
    if local_candidate.is_file():
        return local_candidate
    raise FileNotFoundError(f"v4-ledger.py not found at {repo_candidate} or {local_candidate}")


SCRIPT_PATH = _locate_ledger_script()

_SPEC = importlib.util.spec_from_file_location("v4_ledger", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
v4_ledger = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(v4_ledger)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestV4Ledger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.net_path = self.root / "net.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_net(self, spec: dict) -> Path:
        self.net_path.write_text(json.dumps(spec), encoding="utf-8")
        return self.net_path

    def test_status_uninitialized_does_not_create_files(self) -> None:
        missing_dir = self.root / "never_created"
        proc = _run_cli("status", "--state-dir", str(missing_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"initialized": False})
        self.assertFalse(missing_dir.exists())

    def test_init_creates_0600_files_and_fail_closed_reinit(self) -> None:
        self._write_net(
            {
                "project": "backend",
                "tokens": ["P_pending:api", "P_permit:global", "P_lock:backend:src/a.py"],
                "streams": ["api"],
            }
        )
        proc = _run_cli("init", "--state-dir", str(self.state_dir), "--net", str(self.net_path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        init_evt = json.loads(proc.stdout)
        self.assertEqual(init_evt["seq"], 1)
        self.assertEqual(init_evt["tx"], "T_init")

        events_path = self.state_dir / "net-events.jsonl"
        marking_path = self.state_dir / "net-marking.json"
        self.assertTrue(events_path.is_file())
        self.assertTrue(marking_path.is_file())
        self.assertEqual(stat.S_IMODE(events_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(marking_path.stat().st_mode), 0o600)

        # Fail-closed without --force
        proc_dup = _run_cli("init", "--state-dir", str(self.state_dir), "--net", str(self.net_path))
        self.assertEqual(proc_dup.returncode, 1)
        self.assertIn("already initialized", proc_dup.stderr)

        # Allowed with --force
        proc_force = _run_cli(
            "init", "--state-dir", str(self.state_dir), "--net", str(self.net_path), "--force"
        )
        self.assertEqual(proc_force.returncode, 0, proc_force.stderr)

    def test_valid_append_token_conservation_and_metadata(self) -> None:
        self._write_net(
            {
                "tokens": ["P_pending:api", "P_permit:global", "P_lock:backend:src/a.py"],
                "streams": ["api"],
            }
        )
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        evt = ledger.append(
            tx="T_claim",
            stream="api",
            project="backend",
            consumed=["P_pending:api", "P_permit:global", "P_lock:backend:src/a.py"],
            produced=["P_active:api"],
            meta={"attempt": 1, "pid": os.getpid(), "base_sha": "abc1234"},
        )
        self.assertEqual(evt["seq"], 2)
        marking = ledger.status()
        self.assertEqual(marking["seq"], 2)
        self.assertEqual(marking["tokens"], ["P_active:api"])
        self.assertEqual(marking["streams"]["api"]["attempt"], 1)
        self.assertEqual(marking["streams"]["api"]["base_sha"], "abc1234")

        evt3 = ledger.append(
            tx="T_commit",
            stream="api",
            project="backend",
            consumed=["P_active:api"],
            produced=["P_saga_commit:api", "P_permit:global", "P_lock:backend:src/a.py"],
            meta={"verdict": "pass", "landed_sha": "def5678", "pid": None},
        )
        self.assertEqual(evt3["seq"], 3)
        marking = ledger.status()
        self.assertEqual(
            marking["tokens"],
            sorted(["P_saga_commit:api", "P_permit:global", "P_lock:backend:src/a.py"]),
        )
        self.assertEqual(marking["streams"]["api"]["verdict"], "pass")
        self.assertEqual(marking["streams"]["api"]["landed_sha"], "def5678")
        self.assertEqual(marking["streams"]["api"]["held_tokens"], [])

    def test_fail_closed_double_consume_and_missing_token(self) -> None:
        self._write_net({"tokens": ["P_pending:api", "P_permit:global"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        # Missing token rejected via CLI with exit 1
        proc_missing = _run_cli(
            "append",
            "--state-dir",
            str(self.state_dir),
            "--tx",
            "T_claim",
            "--stream",
            "api",
            "--consumed",
            "P_pending:api,P_lock:backend:missing.py",
            "--produced",
            "P_active:api",
        )
        self.assertEqual(proc_missing.returncode, 1)
        self.assertIn("missing token", proc_missing.stderr)
        self.assertEqual(ledger.status()["seq"], 1)

        # Double-consume of single token in same transition rejected
        proc_double = _run_cli(
            "append",
            "--state-dir",
            str(self.state_dir),
            "--tx",
            "T_claim",
            "--stream",
            "api",
            "--consumed",
            "P_permit:global,P_permit:global",
            "--produced",
            "P_active:api",
        )
        self.assertEqual(proc_double.returncode, 1)
        self.assertEqual(ledger.status()["seq"], 1)

        # Consume once succeeds, second consume fails
        ledger.append(
            tx="T_claim",
            stream="api",
            consumed=["P_pending:api", "P_permit:global"],
            produced=["P_active:api"],
        )
        with self.assertRaises(v4_ledger.TokenConservationError):
            ledger.append(
                tx="T_claim_again",
                stream="api",
                consumed=["P_permit:global"],
                produced=["P_active:api"],
            )
        self.assertEqual(ledger.status()["seq"], 2)

    def test_unlimited_capacity_bypass_no_block_no_leak(self) -> None:
        self._write_net(
            {
                "tokens": ["P_pending:s1", "P_pending:s2"],
                "capacities": {"P_permit:global": 0},
            }
        )
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        marking = ledger.status()
        self.assertEqual(marking["unlimited_places"], ["P_permit:global"])
        self.assertNotIn("P_permit:global", marking["tokens"])

        # Multiple streams consume unlimited permit without blocking
        ledger.append(
            tx="T_start",
            stream="s1",
            consumed=["P_pending:s1", "P_permit:global"],
            produced=["P_active:s1"],
        )
        ledger.append(
            tx="T_start",
            stream="s2",
            consumed=["P_pending:s2", "P_permit:global"],
            produced=["P_active:s2"],
        )
        # Releasing unlimited permit does not leak into tokens list
        ledger.append(
            tx="T_done",
            stream="s1",
            consumed=["P_active:s1"],
            produced=["P_saga_commit:s1", "P_permit:global"],
        )
        marking = ledger.status()
        self.assertNotIn("P_permit:global", marking["tokens"])
        self.assertEqual(marking["tokens"], sorted(["P_active:s2", "P_saga_commit:s1"]))

        # Negative and boolean capacities rejected per ADR 0010
        bad_net = self.root / "bad_net.json"
        bad_net.write_text(json.dumps({"capacities": {"P_permit:global": -1}}), encoding="utf-8")
        with self.assertRaises(v4_ledger.LedgerError):
            v4_ledger.NetLedger(self.root / "bad_state1").init(bad_net)

        bad_net.write_text(json.dumps({"capacities": {"P_permit:global": True}}), encoding="utf-8")
        with self.assertRaises(v4_ledger.LedgerError):
            v4_ledger.NetLedger(self.root / "bad_state2").init(bad_net)

    def test_deterministic_replay_recovers_deleted_and_corrupted_marking(self) -> None:
        self._write_net(
            {
                "tokens": ["P_pending:api", "P_permit:global", "P_contract:proto->api"],
                "streams": ["api"],
            }
        )
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        ledger.append(
            tx="T_start",
            stream="api",
            consumed=["P_pending:api", "P_permit:global", "P_contract:proto->api"],
            produced=["P_active:api"],
            meta={"attempt": 1, "digests": {"spec": "sha256:aaa"}},
        )
        expected = ledger.status()

        # Case 1: Delete net-marking.json
        marking_path = self.state_dir / "net-marking.json"
        marking_path.unlink()
        self.assertEqual(ledger.status(), {"initialized": False})

        rebuilt = ledger.replay()
        self.assertEqual(rebuilt, expected)
        self.assertEqual(stat.S_IMODE(marking_path.stat().st_mode), 0o600)

        # Case 2: Corrupt net-marking.json
        marking_path.write_text("{corrupted json", encoding="utf-8")
        proc = _run_cli("replay", "--state-dir", str(self.state_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), expected)

        # Case 3: Tampered journal fails integrity verification
        events_path = self.state_dir / "net-events.jsonl"
        tampered = events_path.read_text(encoding="utf-8").replace("T_start", "T_tampered")
        events_path.write_text(tampered, encoding="utf-8")
        proc_bad = _run_cli("replay", "--state-dir", str(self.state_dir))
        self.assertEqual(proc_bad.returncode, 1)
        self.assertIn("hash mismatch", proc_bad.stderr)

    def test_replay_reclaim_dead_pids(self) -> None:
        self._write_net(
            {
                "tokens": [
                    "P_pending:api",
                    "P_pending:web",
                    "P_permit:global",
                    "P_permit:global",
                    "P_lock:backend:src/a.py",
                    "P_lock:frontend:src/b.ts",
                ],
                "streams": ["api", "web"],
            }
        )
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        # Spawn and wait for a short-lived subprocess to obtain a guaranteed-dead PID
        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = exited.pid
        exited.wait(timeout=5)

        ledger.append(
            tx="T_start",
            stream="api",
            consumed=["P_pending:api", "P_permit:global", "P_lock:backend:src/a.py"],
            produced=["P_active:api"],
            meta={"attempt": 1, "pid": dead_pid},
        )
        ledger.append(
            tx="T_start",
            stream="web",
            consumed=["P_pending:web", "P_permit:global", "P_lock:frontend:src/b.ts"],
            produced=["P_active:web"],
            meta={"attempt": 1, "pid": os.getpid()},
        )

        proc = _run_cli("replay", "--state-dir", str(self.state_dir), "--reclaim-dead-pids")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rebuilt = json.loads(proc.stdout)

        self.assertEqual(rebuilt["seq"], 4)
        self.assertEqual(
            rebuilt["tokens"],
            sorted(["P_recovering:api", "P_active:web", "P_permit:global", "P_lock:backend:src/a.py"]),
        )
        self.assertIsNone(rebuilt["streams"]["api"]["pid"])
        self.assertEqual(rebuilt["streams"]["api"]["reclaimed_pid"], dead_pid)
        self.assertEqual(rebuilt["streams"]["api"]["held_tokens"], [])
        # Live PID stream untouched
        self.assertEqual(rebuilt["streams"]["web"]["pid"], os.getpid())
        self.assertEqual(
            rebuilt["streams"]["web"]["held_tokens"],
            sorted(["P_permit:global", "P_lock:frontend:src/b.ts"]),
        )

        # Journal contains T_reclaim event at seq=4 and replays cleanly again
        lines = (self.state_dir / "net-events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(json.loads(lines[3])["tx"], "T_reclaim")
        self.assertEqual(ledger.replay(reclaim_dead_pids=True), rebuilt)

    def test_concurrent_multiprocess_flock_appends_no_lost_events(self) -> None:
        worker_count = 6
        per_worker = 5
        total_appends = worker_count * per_worker

        init_tokens = [f"P_pending:w{w}_{i}" for w in range(worker_count) for i in range(per_worker)]
        self._write_net({"tokens": init_tokens, "unlimited_places": ["P_permit:global"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        worker_code = """
import subprocess, sys
script, state_dir, worker_id, count = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
for i in range(count):
    tok_in = f"P_pending:w{worker_id}_{i}"
    tok_out = f"P_done:w{worker_id}_{i}"
    p = subprocess.run(
        [
            sys.executable, "-B", script, "append",
            "--state-dir", state_dir,
            "--tx", "T_step",
            "--stream", f"w{worker_id}",
            "--consumed", f"{tok_in},P_permit:global",
            "--produced", tok_out,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        sys.stderr.write(p.stderr)
        sys.exit(p.returncode)
"""
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, str(SCRIPT_PATH), str(self.state_dir), str(w), str(per_worker)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for w in range(worker_count)
        ]
        for proc in procs:
            _, stderr = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, stderr)

        # Verify zero lost events and valid monotonic seq/hash chain
        rebuilt = ledger.replay()
        self.assertEqual(rebuilt["seq"], 1 + total_appends)
        expected_tokens = sorted(
            f"P_done:w{w}_{i}" for w in range(worker_count) for i in range(per_worker)
        )
        self.assertEqual(rebuilt["tokens"], expected_tokens)


    def test_crash_window_recovery_on_stale_snapshot(self) -> None:
        self._write_net({"tokens": ["P_pending:s1", "P_permit:global"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        stale_marking = json.loads((self.state_dir / "net-marking.json").read_text(encoding="utf-8"))

        # Append event seq=2, then revert snapshot back to seq=1 to simulate crash between append and replace
        evt2 = ledger.append(
            tx="T_spawn",
            stream="s1",
            consumed=["P_pending:s1", "P_permit:global"],
            produced=["P_active:s1"],
        )
        (self.state_dir / "net-marking.json").write_text(json.dumps(stale_marking), encoding="utf-8")

        evt3 = ledger.append(
            tx="T_verify",
            stream="s1",
            consumed=["P_active:s1"],
            produced=["P_verifying:s1"],
        )
        self.assertEqual(evt2["seq"], 2)
        self.assertEqual(evt3["seq"], 3)
        self.assertEqual(evt3["prev_hash"], evt2["hash"])
        rebuilt = ledger.replay()
        self.assertEqual(rebuilt["seq"], 3)
        self.assertIn("P_verifying:s1", rebuilt["tokens"])

    def test_reclaim_dead_pid_in_verifying(self) -> None:
        self._write_net({"tokens": ["P_pending:s1", "P_lock:core:a.py", "P_permit:global"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        dead_pid = 999999
        ledger.append(
            tx="T_spawn",
            stream="s1",
            consumed=["P_pending:s1", "P_lock:core:a.py", "P_permit:global"],
            produced=["P_active:s1"],
            meta={"pid": dead_pid},
        )
        ledger.append(
            tx="T_verify",
            stream="s1",
            consumed=["P_active:s1"],
            produced=["P_verifying:s1"],
        )
        rebuilt = ledger.replay(reclaim_dead_pids=True)
        self.assertIn("P_recovering:s1", rebuilt["tokens"])
        self.assertNotIn("P_verifying:s1", rebuilt["tokens"])
        self.assertIn("P_lock:core:a.py", rebuilt["tokens"])
        self.assertIn("P_permit:global", rebuilt["tokens"])

    def test_append_batch_atomic_rollback_on_conservation_failure(self) -> None:
        self._write_net({"tokens": ["P_pending:s1", "P_permit:global"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        before_events = (self.state_dir / "net-events.jsonl").read_text(encoding="utf-8")
        before_status = ledger.status()

        with self.assertRaises(v4_ledger.TokenConservationError):
            ledger.append_batch(
                [
                    {
                        "tx": "T_spawn",
                        "stream": "s1",
                        "consumed": ["P_pending:s1", "P_permit:global"],
                        "produced": ["P_active:s1"],
                    },
                    {
                        "tx": "T_bad",
                        "stream": "s1",
                        "consumed": ["P_nonexistent"],
                        "produced": ["P_verifying:s1"],
                    },
                ]
            )

        self.assertEqual((self.state_dir / "net-events.jsonl").read_text(encoding="utf-8"), before_events)
        self.assertEqual(ledger.status()["seq"], before_status["seq"])
        self.assertIn("P_pending:s1", ledger.status()["tokens"])

    def test_initial_marking_zero_not_unlimited(self) -> None:
        self._write_net({"initial_marking": {"P_pending:s1": 1, "P_permit:gpu": 0}})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        marking = ledger.status()
        self.assertNotIn("P_permit:gpu", marking["unlimited_places"])
        self.assertNotIn("P_permit:gpu", marking["tokens"])
        with self.assertRaises(v4_ledger.TokenConservationError):
            ledger.append(
                tx="T_spawn",
                stream="s1",
                consumed=["P_pending:s1", "P_permit:gpu"],
                produced=["P_active:s1"],
            )

    def test_run_locked_transaction_atomic_commit_and_on_persist_rollback(self) -> None:
        self._write_net({"tokens": ["P_pending:s1", "P_permit:global"], "streams": ["s1"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        before_events = (self.state_dir / "net-events.jsonl").read_text(encoding="utf-8")
        before_status = ledger.status()

        # 1. If on_persist fails, journal is truncated back and marking is untouched
        def _txn_fail(ctx: v4_ledger.TransactionContext) -> str:
            ctx.emit(
                tx="T_spawn",
                stream="s1",
                consumed=["P_pending:s1", "P_permit:global"],
                produced=["P_active:s1"],
            )
            return "will-fail"

        def _persist_boom(_m: dict, _evts: list, _res: str) -> None:
            raise OSError("simulated persist failure")

        with self.assertRaises(OSError):
            ledger.run_locked_transaction(_txn_fail, on_persist=_persist_boom)

        self.assertEqual((self.state_dir / "net-events.jsonl").read_text(encoding="utf-8"), before_events)
        self.assertEqual(ledger.status(), before_status)
        self.assertEqual(ledger.replay(), before_status)

        # 2. Successful multi-event locked transaction commits atomically
        def _txn_ok(ctx: v4_ledger.TransactionContext) -> str:
            ctx.emit(
                tx="T_spawn",
                stream="s1",
                consumed=["P_pending:s1", "P_permit:global"],
                produced=["P_active:s1"],
            )
            ctx.emit(
                tx="T_verify",
                stream="s1",
                consumed=["P_active:s1"],
                produced=["P_verifying:s1"],
            )
            return "done"

        emitted, res = ledger.run_locked_transaction(_txn_ok)
        self.assertEqual(res, "done")
        self.assertEqual([e["tx"] for e in emitted], ["T_spawn", "T_verify"])
        self.assertEqual(ledger.status()["seq"], 3)
        self.assertIn("P_verifying:s1", ledger.status()["tokens"])
        self.assertEqual(ledger.replay(), ledger.status())

    def test_typed_failure_classes_validation_and_recovery_hints(self) -> None:
        self.assertEqual(
            v4_ledger.VALID_FAILURE_CLASSES,
            ("ownership", "test_fail", "contract_drift", "merge_conflict", "flake", "unknown"),
        )
        self._write_net({"tokens": ["P_active:s1"], "streams": ["s1"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)

        # Invalid failure_class fails closed without mutating journal/marking
        before_events = (self.state_dir / "net-events.jsonl").read_text(encoding="utf-8")
        with self.assertRaises(v4_ledger.LedgerError) as ctx:
            ledger.append(
                tx="T_fail",
                stream="s1",
                consumed=["P_active:s1"],
                produced=["P_recovering:s1"],
                meta={"failure_class": "bogus_class", "error_hash": "eh1"},
            )
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual((self.state_dir / "net-events.jsonl").read_text(encoding="utf-8"), before_events)

        # Valid failure_class populates failure_class, error_hash, and recovery_hint across replay
        ledger.append(
            tx="T_fail",
            stream="s1",
            consumed=["P_active:s1"],
            produced=["P_recovering:s1"],
            meta={"failure_class": "ownership", "error_hash": "eh_own", "last_failure": "edited outside scope"},
        )
        status = ledger.status()
        s1 = status["streams"]["s1"]
        self.assertEqual(s1["failure_class"], "ownership")
        self.assertEqual(s1["error_hash"], "eh_own")
        self.assertEqual(s1["recovery_hint"], v4_ledger.recovery_hint_for("ownership"))
        self.assertEqual(s1["last_failure"], "edited outside scope")
        self.assertEqual(ledger.replay(), status)

        # Clearing failure_class=None clears recovery_hint too
        ledger.append(
            tx="T_accept",
            stream="s1",
            consumed=["P_recovering:s1"],
            produced=["P_ready_to_land:s1"],
            meta={"failure_class": None, "error_hash": None, "last_failure": None},
        )
        cleared = ledger.status()["streams"]["s1"]
        self.assertIsNone(cleared["failure_class"])
        self.assertIsNone(cleared["recovery_hint"])
        self.assertIsNone(cleared["error_hash"])


    def test_append_jsonl_lines_short_writes_and_mid_write_ftruncate_rollback(self) -> None:
        state_dir = Path(tempfile.mkdtemp(prefix="v4-ledger-short-"))
        self.addCleanup(lambda: shutil.rmtree(state_dir, ignore_errors=True))
        ledger = v4_ledger.NetLedger(state_dir)
        ledger.init(self._write_net({"tokens": ["P_pending:s1"], "streams": {"s1": {"project": "p1"}}}))

        # 1. Verify _append_jsonl_lines handles short os.write calls
        test_file = state_dir / "short_write.jsonl"
        orig_os_write = os.write
        write_calls = []

        def _short_write(fd: int, data: bytes) -> int:
            chunk = bytes(data[:5])
            write_calls.append(len(chunk))
            return orig_os_write(fd, chunk)

        payload_records = [{"seq": 1, "msg": "hello world short write test"}]
        with mock.patch.object(os, "write", side_effect=_short_write):
            v4_ledger._append_jsonl_lines(test_file, payload_records)
        self.assertGreater(len(write_calls), 1)
        self.assertEqual(json.loads(test_file.read_text(encoding="utf-8").strip())["seq"], 1)

        # 2. Verify append_batch and run_locked_transaction ftruncate journal on mid-write failure
        orig_size = ledger.events_path.stat().st_size

        def _partial_fail_append(path: Path, records: list[dict]) -> None:
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND, 0o600)
            try:
                orig_os_write(fd, b'{"corrupt_partial": ')
            finally:
                os.close(fd)
            raise OSError("simulated disk full mid-write")

        with mock.patch.object(v4_ledger, "_append_jsonl_lines", side_effect=_partial_fail_append):
            with self.assertRaises(OSError):
                ledger.append_batch(
                    [
                        {
                            "tx": "T_spawn",
                            "stream": "s1",
                            "project": "p1",
                            "consumed": ["P_pending:s1"],
                            "produced": ["P_active:s1"],
                            "meta": {},
                        }
                    ]
                )
        self.assertEqual(ledger.events_path.stat().st_size, orig_size)
        self.assertEqual(ledger.replay()["seq"], 1)

        with mock.patch.object(v4_ledger, "_append_jsonl_lines", side_effect=_partial_fail_append):
            with self.assertRaises(OSError):
                def _txn(ctx):
                    ctx.emit(
                        tx="T_spawn",
                        stream="s1",
                        project="p1",
                        consumed=["P_pending:s1"],
                        produced=["P_active:s1"],
                        meta={},
                    )
                    return {}
                ledger.run_locked_transaction(_txn)
        self.assertEqual(ledger.events_path.stat().st_size, orig_size)
        self.assertEqual(ledger.replay()["seq"], 1)

        # 3. Verify re-entrant _locked() + locked status()
        with ledger._locked():
            st = ledger.status()
            self.assertEqual(st["seq"], 1)

    def test_corrupted_marking_snapshot_fields_fall_back_to_replay(self) -> None:
        self._write_net({"tokens": ["P_pending:s1", "P_permit:global"], "streams": ["s1"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        ledger.append(
            tx="T_spawn",
            stream="s1",
            consumed=["P_pending:s1", "P_permit:global"],
            produced=["P_active:s1"],
        )
        expected = ledger.status()
        marking_path = self.state_dir / "net-marking.json"

        bad_snapshots = [
            {"initialized": True},
            {"initialized": True, "seq": "not-an-int", "last_hash": expected["last_hash"]},
            {"initialized": True, "seq": True, "last_hash": expected["last_hash"]},
            {"initialized": True, "seq": expected["seq"]},
            {"initialized": True, "seq": expected["seq"], "last_hash": 123},
        ]
        for idx, bad in enumerate(bad_snapshots):
            with self.subTest(case=idx, bad=bad):
                marking_path.write_text(json.dumps(bad), encoding="utf-8")
                with ledger._locked():
                    synced = ledger._sync_marking_unlocked()
                self.assertEqual(synced, expected)

        # Ensure append still works cleanly after falling back from a corrupted snapshot
        marking_path.write_text(json.dumps({"initialized": True, "seq": True}), encoding="utf-8")
        evt3 = ledger.append(
            tx="T_verify",
            stream="s1",
            consumed=["P_active:s1"],
            produced=["P_verifying:s1"],
        )
        self.assertEqual(evt3["seq"], 3)
        self.assertEqual(ledger.status()["seq"], 3)

    def test_boolean_seq_rejected_on_replay(self) -> None:
        self._write_net({"tokens": ["P_pending:s1"], "streams": ["s1"]})
        ledger = v4_ledger.NetLedger(self.state_dir)
        ledger.init(self.net_path)
        events_path = self.state_dir / "net-events.jsonl"
        evt = json.loads(events_path.read_text(encoding="utf-8").splitlines()[0])
        evt["seq"] = True
        evt["hash"] = v4_ledger._compute_event_hash(evt)
        events_path.write_text(v4_ledger._canonical_json(evt) + "\n", encoding="utf-8")

        with self.assertRaises(v4_ledger.LedgerIntegrityError) as ctx:
            ledger.replay()
        self.assertIn("seq mismatch", str(ctx.exception))

    def test_py38_ast_parse(self) -> None:
        src = SCRIPT_PATH.read_text(encoding="utf-8")
        ast.parse(src, filename=str(SCRIPT_PATH), feature_version=(3, 8))



class TestV4LedgerSmatWaiting(unittest.TestCase):
    def _init_waiting_ledger(
        self,
        root: Path,
        streams: dict[str, dict],
    ) -> v4_ledger.NetLedger:
        state_dir = root / "state"
        net_path = root / "net.json"
        initial_marking: dict[str, int] = {"P_permit:global": max(2, len(streams))}
        net_streams: dict[str, dict] = {}
        for sid in streams:
            initial_marking[f"P_pending:{sid}"] = 1
            initial_marking[f"P_lock:app:{sid}.py"] = 1
            net_streams[sid] = {
                "id": sid,
                "project": "app",
                "write": [f"{sid}.py"],
                "locks": [["app", f"{sid}.py"]],
            }
        net_path.write_text(
            json.dumps(
                {
                    "streams": net_streams,
                    "limits": {"max_workers": max(2, len(streams))},
                    "initial_marking": initial_marking,
                }
            ),
            encoding="utf-8",
        )
        ledger = v4_ledger.NetLedger(state_dir)
        ledger.init(net_path)
        for sid, meta in streams.items():
            ledger.append(
                tx="T_spawn",
                stream=sid,
                project="app",
                consumed=[f"P_pending:{sid}", "P_permit:global", f"P_lock:app:{sid}.py"],
                produced=[f"P_active:{sid}"],
                meta={"pid": os.getpid(), "context_mode": "fresh"},
            )
            ledger.append(
                tx="T_wait",
                stream=sid,
                project="app",
                consumed=[f"P_active:{sid}"],
                produced=[f"P_waiting:{sid}", "P_permit:global"],
                meta=meta,
            )
        return ledger

    def test_t_wait_t_wake_and_expired_wait_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._init_waiting_ledger(
                Path(tmp),
                {
                    "s1": {
                        "wait_reason": "awaiting_contract",
                        "wake_on": "P_contract:u:s1",
                        "wait_until": "2020-01-01T00:00:00Z",
                    }
                },
            )
            st = ledger.status()
            self.assertIn("P_waiting:s1", st["tokens"])
            self.assertEqual(st["streams"]["s1"]["wait_reason"], "awaiting_contract")
            replayed = ledger.replay(reclaim_dead_pids=True)
            self.assertIn("P_recovering:s1", replayed["tokens"])
            self.assertIn("P_lock:app:s1.py", replayed["tokens"])
            self.assertIsNone(replayed["streams"]["s1"]["wait_until"])

    def test_naive_iso_does_not_crash_or_block_subsequent_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._init_waiting_ledger(
                Path(tmp),
                {
                    "a_naive": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00"},
                    "b_expired": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00Z"},
                },
            )
            replayed = ledger.replay(reclaim_dead_pids=True)
            self.assertIn("P_waiting:a_naive", replayed["tokens"])
            self.assertIn("P_recovering:b_expired", replayed["tokens"])
            self.assertIn("P_lock:app:b_expired.py", replayed["tokens"])

    def test_lowercase_z_and_non_utc_offset_wait_until(self) -> None:
        ist = timezone(timedelta(hours=5, minutes=30))
        now_utc = datetime.now(timezone.utc)
        # Past in UTC, but future-looking wall clock in +05:30 if offset were dropped.
        expired_ist = (now_utc - timedelta(hours=1)).astimezone(ist).isoformat()
        future_ist = (now_utc + timedelta(hours=1)).astimezone(ist).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._init_waiting_ledger(
                Path(tmp),
                {
                    "s_lower_z": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00z"},
                    "s_ist_expired": {"wait_reason": "r", "wait_until": expired_ist},
                    "s_ist_future": {"wait_reason": "r", "wait_until": future_ist},
                },
            )
            replayed = ledger.replay(reclaim_dead_pids=True)
            self.assertIn("P_recovering:s_lower_z", replayed["tokens"])
            self.assertIn("P_recovering:s_ist_expired", replayed["tokens"])
            self.assertIn("P_waiting:s_ist_future", replayed["tokens"])
            self.assertNotIn("P_recovering:s_ist_future", replayed["tokens"])

    def test_non_string_and_malformed_wait_until_skipped_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._init_waiting_ledger(
                Path(tmp),
                {
                    "s1_int": {"wait_reason": "r", "wait_until": 123},
                    "s2_bool": {"wait_reason": "r", "wait_until": True},
                    "s3_list": {"wait_reason": "r", "wait_until": ["2020-01-01T00:00:00Z"]},
                    "s4_bad": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00ZZ"},
                    "s5_expired": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00Z"},
                },
            )
            replayed = ledger.replay(reclaim_dead_pids=True)
            for sid in ("s1_int", "s2_bool", "s3_list", "s4_bad"):
                self.assertIn(f"P_waiting:{sid}", replayed["tokens"])
            self.assertIn("P_recovering:s5_expired", replayed["tokens"])

    def test_atomic_batch_reclaim_rollback_on_append_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._init_waiting_ledger(
                Path(tmp),
                {
                    "s1": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00Z"},
                    "s2": {"wait_reason": "r", "wait_until": "2020-01-01T00:00:00Z"},
                },
            )
            before_events = ledger.events_path.read_text(encoding="utf-8")
            before_marking = ledger.marking_path.read_text(encoding="utf-8")
            orig_os_write = os.write

            def _partial_fail_append(path: Path, records: list[dict]) -> None:
                self.assertEqual(len(records), 2)
                fd = os.open(str(path), os.O_WRONLY | os.O_APPEND, 0o600)
                try:
                    orig_os_write(fd, b'{"partial_reclaim": ')
                finally:
                    os.close(fd)
                raise OSError("simulated disk full during reclaim")

            with mock.patch.object(v4_ledger, "_append_jsonl_lines", side_effect=_partial_fail_append):
                with self.assertRaises(OSError):
                    ledger.replay(reclaim_dead_pids=True)

            self.assertEqual(ledger.events_path.read_text(encoding="utf-8"), before_events)
            self.assertEqual(ledger.marking_path.read_text(encoding="utf-8"), before_marking)
            # Clean replay still succeeds and reclaims both streams atomically once healthy
            replayed = ledger.replay(reclaim_dead_pids=True)
            self.assertIn("P_recovering:s1", replayed["tokens"])
            self.assertIn("P_recovering:s2", replayed["tokens"])
            self.assertEqual(replayed["seq"], 7)


if __name__ == "__main__":
    unittest.main()
