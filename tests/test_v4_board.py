"""Unit tests for skills/verification/scripts/v4-board.py (ADR 0011)."""

from __future__ import annotations

import ast
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_SCRIPT = REPO_ROOT / "skills" / "verification" / "scripts" / "v4-board.py"


def _load_board_module():
    spec = importlib.util.spec_from_file_location("v4_board_mod", BOARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_board(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(BOARD_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestV4Board(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name) / "run"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_post_search_edit_delete_zero_stale(self) -> None:
        r = run_board("init", "--run-dir", str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)

        r1 = run_board(
            "post", "--run-dir", str(self.run_dir),
            "--stream", "api", "--type", "claim",
            "--title", "Implement auth handler",
            "--body", "Working on src/auth.py",
            "--paths", "src/auth.py,tests/test_auth.py",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        n1 = json.loads(r1.stdout)["note"]["note_id"]

        r2 = run_board(
            "post", "--run-dir", str(self.run_dir),
            "--stream", "api", "--type", "interface",
            "--title", "Error payload schema",
            "--body", "Errors use code + message fields",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        re = run_board(
            "edit", "--run-dir", str(self.run_dir),
            "--note-id", n1, "--actor", "ui",
            "--title", "Implement OAuth handler",
            "--status", "resolved",
        )
        self.assertEqual(re.returncode, 0, re.stderr)
        edited = json.loads(re.stdout)["note"]
        self.assertEqual(edited["version"], 2)
        self.assertEqual(edited["updated_by"], "ui")
        self.assertEqual(edited["status"], "resolved")

        s_old = json.loads(run_board("search", "--run-dir", str(self.run_dir), "--query", "Implement auth").stdout)
        self.assertEqual(s_old["count"], 0)
        s_new = json.loads(run_board("search", "--run-dir", str(self.run_dir), "--query", "OAuth").stdout)
        self.assertEqual(s_new["count"], 1)

        rd = run_board("delete", "--run-dir", str(self.run_dir), "--note-id", n1, "--actor", "api", "--reason", "done")
        self.assertEqual(rd.returncode, 0, rd.stderr)
        s_after = json.loads(run_board("search", "--run-dir", str(self.run_dir), "--query", "OAuth").stdout)
        self.assertEqual(s_after["count"], 0)
        s_inc = json.loads(run_board("search", "--run-dir", str(self.run_dir), "--query", "OAuth", "--include-deleted").stdout)
        self.assertEqual(s_inc["count"], 1)

    def test_prune_stream_removes_claims_preserves_findings_and_interfaces(self) -> None:
        run_board("init", "--run-dir", str(self.run_dir))
        run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "claim", "--title", "Claim A")
        run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "Finding B")
        run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "interface", "--title", "Interface C")
        run_board("post", "--run-dir", str(self.run_dir), "--stream", "s2", "--type", "claim", "--title", "Other stream claim")

        rp = run_board("prune-stream", "--run-dir", str(self.run_dir), "--stream", "s1", "--actor", "coordinator")
        self.assertEqual(rp.returncode, 0, rp.stderr)
        self.assertEqual(json.loads(rp.stdout)["pruned_count"], 1)

        s_all = json.loads(run_board("search", "--run-dir", str(self.run_dir)).stdout)
        titles = {n["title"] for n in s_all["notes"]}
        self.assertEqual(titles, {"Finding B", "Interface C", "Other stream claim"})

    def test_replay_deterministic_and_torn_tail_recovery(self) -> None:
        run_board("init", "--run-dir", str(self.run_dir))
        run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "Root cause")
        live_before = (self.run_dir / "board-live.json").read_text(encoding="utf-8")

        with open(self.run_dir / "board-events.jsonl", "ab") as fh:
            fh.write(b'{"seq":99,"op":"post","trunc')
        (self.run_dir / "board-live.json").unlink()

        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 0, rr.stderr)
        out = json.loads(rr.stdout)
        self.assertGreater(out["truncated_tail_bytes"], 0)
        self.assertEqual(out["active_notes"], 1)
        self.assertEqual(live_before, (self.run_dir / "board-live.json").read_text(encoding="utf-8"))

    def test_concurrent_posts_flock_safe(self) -> None:
        run_board("init", "--run-dir", str(self.run_dir))

        def worker(i: int) -> int:
            return run_board(
                "post", "--run-dir", str(self.run_dir),
                "--stream", f"s{i}", "--type", "claim",
                "--title", f"Concurrent claim {i}",
            ).returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            rcs = list(ex.map(worker, range(12)))
        self.assertTrue(all(rc == 0 for rc in rcs), rcs)
        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 0, rr.stderr)
        self.assertEqual(json.loads(rr.stdout)["active_notes"], 12)

    def test_permissions_0600_and_py38_ast(self) -> None:
        run_board("init", "--run-dir", str(self.run_dir))
        for fname in ("board-events.jsonl", "board-live.json"):
            self.assertEqual(os.stat(self.run_dir / fname).st_mode & 0o777, 0o600)
        for path in (BOARD_SCRIPT, Path(__file__)):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 8))

    def test_stale_live_snapshot_crash_window_recovery_no_fork(self) -> None:
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir)).returncode, 0)
        r1 = run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "First")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        stale_live = (self.run_dir / "board-live.json").read_text(encoding="utf-8")

        r2 = run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "Second")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        # Simulate crash between fsync(board-events.jsonl) and os.replace(board-live.json)
        (self.run_dir / "board-live.json").write_text(stale_live, encoding="utf-8")

        s = json.loads(run_board("search", "--run-dir", str(self.run_dir)).stdout)
        self.assertEqual(s["count"], 2)
        self.assertEqual({n["title"] for n in s["notes"]}, {"First", "Second"})

        # Next post must continue seq/prev_hash cleanly with no fork
        r3 = run_board("post", "--run-dir", str(self.run_dir), "--stream", "s2", "--type", "claim", "--title", "Third")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(json.loads(r3.stdout)["seq"], 4)

        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 0, rr.stderr)
        replayed = json.loads(rr.stdout)
        self.assertEqual(replayed["seq"], 4)
        self.assertEqual(replayed["active_notes"], 3)
        self.assertEqual(replayed["truncated_tail_bytes"], 0)

    def test_append_rollback_on_atomic_write_json_failure(self) -> None:
        mod = _load_board_module()
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir)).returncode, 0)
        events_path = self.run_dir / "board-events.jsonl"
        live_path = self.run_dir / "board-live.json"
        events_before = events_path.read_bytes()
        live_before = live_path.read_bytes()

        state = mod._load_live_locked(self.run_dir)
        with mock.patch.object(mod, "atomic_write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                mod._append_event_locked(
                    self.run_dir,
                    {
                        "op": "post",
                        "note_id": "note-0001",
                        "note_seq": 1,
                        "type": "claim",
                        "stream": "s1",
                        "actor": "s1",
                        "title": "Should roll back",
                        "body": "",
                        "paths": [],
                        "status": "open",
                    },
                    state,
                )

        self.assertEqual(events_path.read_bytes(), events_before)
        self.assertEqual(live_path.read_bytes(), live_before)

    def test_empty_journal_and_non_init_first_event_rejected(self) -> None:
        mod = _load_board_module()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        events_path = self.run_dir / "board-events.jsonl"
        events_path.write_bytes(b"")

        rs = run_board("search", "--run-dir", str(self.run_dir))
        self.assertEqual(rs.returncode, 1)
        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 1)

        events_path.write_bytes(b"\n  \n")
        self.assertEqual(run_board("replay", "--run-dir", str(self.run_dir)).returncode, 1)

        bad_first = {
            "seq": 1,
            "op": "post",
            "note_id": "note-0001",
            "note_seq": 1,
            "type": "claim",
            "stream": "s1",
            "actor": "s1",
            "title": "Not init",
            "body": "",
            "paths": [],
            "status": "open",
            "ts": "2026-01-01T00:00:00Z",
            "prev_hash": "genesis",
        }
        bad_first["hash"] = mod._compute_event_hash(bad_first)
        events_path.write_text(mod._canonical_json(bad_first) + "\n", encoding="utf-8")
        rr_bad = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr_bad.returncode, 1)
        self.assertIn("first event must be init", rr_bad.stderr)

    def test_invalid_live_snapshot_fields_trigger_replay(self) -> None:
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir)).returncode, 0)
        r1 = run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "Real")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        live_path = self.run_dir / "board-live.json"
        valid = json.loads(live_path.read_text(encoding="utf-8"))

        corrupt_variants = [
            {k: v for k, v in valid.items() if k != "last_hash"},
            {k: v for k, v in valid.items() if k != "next_note_seq"},
            dict(valid, seq=True),
            dict(valid, next_note_seq=True),
            dict(valid, notes=[]),
            dict(valid, last_hash=123),
        ]
        for bad in corrupt_variants:
            bad_with_empty_notes = dict(bad, notes={}) if isinstance(bad.get("notes"), dict) else bad
            live_path.write_text(json.dumps(bad_with_empty_notes), encoding="utf-8")
            s = json.loads(run_board("search", "--run-dir", str(self.run_dir)).stdout)
            self.assertEqual(s["count"], 1, f"failed to replay for variant {bad!r}")
            rebuilt = json.loads(live_path.read_text(encoding="utf-8"))
            self.assertEqual(rebuilt["seq"], valid["seq"])
            self.assertEqual(rebuilt["last_hash"], valid["last_hash"])
            self.assertEqual(rebuilt["next_note_seq"], valid["next_note_seq"])

    def test_bool_seq_in_journal_rejected(self) -> None:
        mod = _load_board_module()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        ev = {
            "seq": True,
            "op": "init",
            "actor": "coordinator",
            "ts": "2026-01-01T00:00:00Z",
            "prev_hash": "genesis",
        }
        ev["hash"] = mod._compute_event_hash(ev)
        (self.run_dir / "board-events.jsonl").write_text(mod._canonical_json(ev) + "\n", encoding="utf-8")

        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 1)
        self.assertIn("integrity check failed", rr.stderr)

    def test_torn_tail_before_trailing_blank_line_and_no_newline(self) -> None:
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir)).returncode, 0)
        self.assertEqual(
            run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "finding", "--title", "Good").returncode,
            0,
        )
        events_path = self.run_dir / "board-events.jsonl"
        clean_bytes = events_path.read_bytes()

        # Torn tail without trailing newline
        events_path.write_bytes(clean_bytes + b'{"seq":3,"op":"post","cut')
        rr1 = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr1.returncode, 0, rr1.stderr)
        self.assertGreater(json.loads(rr1.stdout)["truncated_tail_bytes"], 0)
        self.assertEqual(events_path.read_bytes(), clean_bytes)

        # Torn tail followed by trailing blank lines
        events_path.write_bytes(clean_bytes + b'{"seq":3,"op":"post","cut\n\n  \n')
        rr2 = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr2.returncode, 0, rr2.stderr)
        self.assertGreater(json.loads(rr2.stdout)["truncated_tail_bytes"], 0)
        self.assertEqual(events_path.read_bytes(), clean_bytes)

    def test_replay_refuses_to_truncate_valid_json_forked_event(self) -> None:
        mod = _load_board_module()
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir)).returncode, 0)
        events_path = self.run_dir / "board-events.jsonl"
        first_line = events_path.read_text(encoding="utf-8")
        first_ev = json.loads(first_line)

        forked = {
            "seq": 1,
            "op": "post",
            "note_id": "note-0001",
            "note_seq": 1,
            "type": "claim",
            "stream": "s1",
            "actor": "s1",
            "title": "Forked",
            "body": "",
            "paths": [],
            "status": "open",
            "ts": "2026-01-01T00:00:00Z",
            "prev_hash": first_ev["hash"],
        }
        forked["hash"] = mod._compute_event_hash(forked)
        before_bytes = (first_line + mod._canonical_json(forked) + "\n").encode("utf-8")
        events_path.write_bytes(before_bytes)

        rr = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr.returncode, 1)
        self.assertEqual(events_path.read_bytes(), before_bytes)

        # Non-object valid JSON at tail must also fail without truncating
        non_obj_bytes = first_line.encode("utf-8") + b"[1,2,3]\n"
        events_path.write_bytes(non_obj_bytes)
        rr2 = run_board("replay", "--run-dir", str(self.run_dir))
        self.assertEqual(rr2.returncode, 1)
        self.assertEqual(events_path.read_bytes(), non_obj_bytes)

    def test_init_actor_and_reason_control_char_validation(self) -> None:
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir), "--actor", "   ").returncode, 2)
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir), "--actor", "bad\nactor").returncode, 2)
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir), "--actor", "bad\x07actor").returncode, 2)
        self.assertEqual(run_board("init", "--run-dir", str(self.run_dir), "--actor", "coordinator").returncode, 0)

        r1 = run_board("post", "--run-dir", str(self.run_dir), "--stream", "s1", "--type", "claim", "--title", "Claim")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        nid = json.loads(r1.stdout)["note"]["note_id"]

        rd = run_board(
            "delete", "--run-dir", str(self.run_dir),
            "--note-id", nid, "--actor", "coordinator", "--reason", "bad\nreason",
        )
        self.assertEqual(rd.returncode, 2)
        rp = run_board(
            "prune-stream", "--run-dir", str(self.run_dir),
            "--stream", "s1", "--actor", "coordinator", "--reason", "bad\x07reason",
        )
        self.assertEqual(rp.returncode, 2)


if __name__ == "__main__":
    unittest.main()
