"""Unit tests for skills/verification/scripts/v4-board.py (ADR 0011)."""

from __future__ import annotations

import ast
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_SCRIPT = REPO_ROOT / "skills" / "verification" / "scripts" / "v4-board.py"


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


if __name__ == "__main__":
    unittest.main()
