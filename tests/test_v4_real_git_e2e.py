#!/usr/bin/env python3
"""Real-Git end-to-end tests for skills/verification/scripts/v4-driver.py (ADR 0010)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "verification" / "scripts"
DRIVER_SCRIPT = SCRIPTS_DIR / "v4-driver.py"
WORKSPACE_SCRIPT = SCRIPTS_DIR / "v2-workspace.py"
CONTRACT_SCRIPT = SCRIPTS_DIR / "v2-contract.py"


def _clean_git_env() -> dict[str, str]:
    drop = {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_SHALLOW_FILE",
        "GIT_REPLACE_REF_BASE",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_EXTERNAL_DIFF",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ADVICE="0",
    )
    return env


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} in {repo} failed ({proc.returncode}):\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc.stdout.strip()


def _init_git_repo(path: Path, files: dict[str, str], branch: str = "main") -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.name", "Quintet Test")
    _git(path, "config", "user.email", "quintet-test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial commit")
    return _git(path, "rev-parse", "--verify", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "--verify", "HEAD")


class V4RealGitE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="quintet-v4-realgit-")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.workspaces_path = self.root / "workspaces.json"

        self.repo_a = self.root / "lib-a"
        self.repo_b = self.root / "app-b"
        self.base_a = _init_git_repo(
            self.repo_a,
            {
                "api/schema.json": '{"version": 1}\n',
                "internal/impl.py": "def helper():\n    return 1\n",
            },
        )
        self.base_b = _init_git_repo(
            self.repo_b,
            {
                "app/main.py": "def run():\n    return 'v1'\n",
            },
        )

        # Register both real repos via v2-workspace.py
        self._run_script(
            WORKSPACE_SCRIPT,
            "--registry",
            str(self.workspaces_path),
            "add",
            str(self.repo_a),
            "--id",
            "lib-a",
            "--branch",
            "main",
            "--json",
        )
        self._run_script(
            WORKSPACE_SCRIPT,
            "--registry",
            str(self.workspaces_path),
            "add",
            str(self.repo_b),
            "--id",
            "app-b",
            "--branch",
            "main",
            "--json",
        )

        self.plan_path = self.root / "plan.json"
        self.plan_path.write_text(
            json.dumps(
                {
                    "streams": [
                        {
                            "id": "lib-a",
                            "project": "lib-a",
                            "write": ["api/**", "internal/**"],
                            "contract_exports": ["api/schema.json"],
                        },
                        {
                            "id": "app-b",
                            "project": "app-b",
                            "write": ["app/**"],
                            "contract_depends": ["lib-a"],
                        },
                    ]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_script(
        self, script: Path, *args: str, expect_rc: int = 0
    ) -> tuple[int, dict | None, str]:
        proc = subprocess.run(
            [sys.executable, str(script), *args],
            env=_clean_git_env(),
            capture_output=True,
            text=True,
        )
        if expect_rc is not None:
            self.assertEqual(
                proc.returncode,
                expect_rc,
                f"script {script.name} {' '.join(args)} returned {proc.returncode} != {expect_rc}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
        parsed = None
        if proc.stdout.strip():
            parsed = json.loads(proc.stdout)
        return proc.returncode, parsed, proc.stderr

    def _driver(self, *args: str, expect_rc: int | None = 0) -> tuple[int, dict | None, str]:
        return self._run_script(DRIVER_SCRIPT, *args, expect_rc=expect_rc)

    def _read_events(self) -> list[dict]:
        events_path = self.state_dir / "net-events.jsonl"
        return [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _compute_digest(self, worktree: Path, glob: str) -> str:
        _, out, _ = self._run_script(
            CONTRACT_SCRIPT,
            "digest",
            "--worktree",
            str(worktree),
            "--export",
            glob,
            "--json",
        )
        assert out is not None
        return out["contract_digest"]

    def test_real_git_two_repo_happy_path(self) -> None:
        # 1. init with real workspace validation
        _, init_res, _ = self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.state_dir),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )
        assert init_res is not None
        self.assertTrue(init_res["ok"])
        self.assertIn("lib-a", init_res["workspaces"])
        self.assertIn("app-b", init_res["workspaces"])

        # 2. spawn lib-a with real worktree
        _, spawn_a, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "happy-task",
        )
        assert spawn_a is not None
        wt_a = Path(spawn_a["worktree_path"])
        self.assertTrue(wt_a.is_dir())
        self.assertEqual(spawn_a["base_sha"], self.base_a)
        self.assertEqual(spawn_a["base_branch"], "main")
        self.assertTrue(spawn_a["stream_branch"].startswith("wt/happy-task/"))

        # 3. real commit in lib-a worktree & real verify (v2-gate.py + v2-contract.py)
        commit_a = _commit_files(
            wt_a,
            {
                "api/schema.json": '{"version": 2}\n',
                "internal/impl.py": "def helper():\n    return 2\n",
            },
            "lib-a v2 contract",
        )
        expected_digest_a = self._compute_digest(wt_a, "api/schema.json")
        _, verify_a, _ = self._driver(
            "verify",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--exec",
        )
        assert verify_a is not None
        self.assertEqual(verify_a["verdict"], "PASS")
        self.assertEqual(verify_a["ref"], commit_a)
        self.assertEqual(verify_a["digest"], expected_digest_a)

        # 4. spawn app-b with real worktree
        _, spawn_b, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "app-b",
            "--repo-root",
            str(self.repo_b),
            "--base",
            f"main@{self.base_b}",
            "--task-id",
            "happy-task",
        )
        assert spawn_b is not None
        wt_b = Path(spawn_b["worktree_path"])
        self.assertTrue(wt_b.is_dir())

        # 5. real commit in app-b worktree & real verify
        commit_b = _commit_files(
            wt_b,
            {"app/main.py": "def run():\n    return 'v2'\n"},
            "app-b consume v2",
        )
        _, verify_b, _ = self._driver(
            "verify",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "app-b",
            "--worktree",
            str(wt_b),
            "--base",
            f"main@{self.base_b}",
            "--write",
            "app/**",
        )
        assert verify_b is not None
        self.assertEqual(verify_b["verdict"], "PASS")
        self.assertEqual(verify_b["ref"], commit_b)

        # 6. preflight-all --exec
        _, pre_res, _ = self._driver(
            "preflight-all",
            "--state-dir",
            str(self.state_dir),
            "--exec",
        )
        assert pre_res is not None
        self.assertTrue(pre_res["ok"])
        self.assertEqual(pre_res["phase"], "commit")
        self.assertEqual(pre_res["order"], ["lib-a", "app-b"])

        # 7. land --exec
        _, land_res, _ = self._driver(
            "land",
            "--state-dir",
            str(self.state_dir),
            "--exec",
        )
        assert land_res is not None
        self.assertTrue(land_res["ok"])
        self.assertEqual(land_res["phase"], "landed")
        landed_by_stream = {item["stream"]: item for item in land_res["landed"]}
        self.assertEqual(landed_by_stream["lib-a"]["landed_sha"], commit_a)
        self.assertEqual(landed_by_stream["lib-a"]["base_sha"], self.base_a)
        self.assertEqual(landed_by_stream["app-b"]["landed_sha"], commit_b)
        self.assertEqual(landed_by_stream["app-b"]["base_sha"], self.base_b)

        # 8. Verify real git HEAD in both repos equals landed SHAs
        self.assertEqual(_git(self.repo_a, "rev-parse", "--verify", "HEAD"), commit_a)
        self.assertEqual(_git(self.repo_b, "rev-parse", "--verify", "HEAD"), commit_b)
        self.assertEqual(
            (self.repo_a / "api" / "schema.json").read_text(encoding="utf-8"),
            '{"version": 2}\n',
        )
        self.assertEqual(
            (self.repo_b / "app" / "main.py").read_text(encoding="utf-8"),
            "def run():\n    return 'v2'\n",
        )

    def test_real_git_early_cutoff_vs_invalidation(self) -> None:
        self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.state_dir),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )

        # Spawn and verify lib-a
        _, spawn_a, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "cutoff-task",
        )
        assert spawn_a is not None
        wt_a = Path(spawn_a["worktree_path"])
        _commit_files(wt_a, {"api/schema.json": '{"version": 2}\n'}, "lib-a v2")
        _, verify_a1, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec"
        )
        assert verify_a1 is not None
        digest_v2 = verify_a1["digest"]

        # Spawn and verify app-b so app-b reaches P_ready_to_land
        _, spawn_b, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "app-b",
            "--repo-root",
            str(self.repo_b),
            "--base",
            f"main@{self.base_b}",
            "--task-id",
            "cutoff-task",
        )
        assert spawn_b is not None
        wt_b = Path(spawn_b["worktree_path"])
        _commit_files(wt_b, {"app/main.py": "def run():\n    return 'v2'\n"}, "app-b v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")

        # 1. Commit to NON-exported file in lib-a -> real contract digest unchanged -> T_early_cutoff
        _commit_files(
            wt_a,
            {"internal/impl.py": "def helper():\n    return 999  # internal refactor\n"},
            "lib-a internal refactor",
        )
        _, verify_a2, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec"
        )
        assert verify_a2 is not None
        self.assertEqual(verify_a2["digest"], digest_v2)
        self.assertEqual(
            verify_a2["cutoff"],
            [{"stream": "app-b", "transition": "T_early_cutoff", "invalidate": False}],
        )
        _, status_after_cutoff, _ = self._driver("status", "--state-dir", str(self.state_dir))
        assert status_after_cutoff is not None
        self.assertIn("P_ready_to_land:app-b", status_after_cutoff["tokens"])

        # 2. Commit to EXPORTED contract file in lib-a -> real digest changes -> T_invalidate
        _commit_files(
            wt_a,
            {"api/schema.json": '{"version": 3, "breaking": true}\n'},
            "lib-a breaking schema v3",
        )
        _, verify_a3, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec"
        )
        assert verify_a3 is not None
        self.assertNotEqual(verify_a3["digest"], digest_v2)
        self.assertEqual(
            verify_a3["cutoff"],
            [{"stream": "app-b", "transition": "T_invalidate", "invalidate": True}],
        )
        _, status_after_inv, _ = self._driver("status", "--state-dir", str(self.state_dir))
        assert status_after_inv is not None
        self.assertIn("P_pending:app-b", status_after_inv["tokens"])
        self.assertNotIn("P_ready_to_land:app-b", status_after_inv["tokens"])

    def test_real_git_saga_compensation_rollback(self) -> None:
        self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.state_dir),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )

        # Spawn, commit, verify lib-a
        _, spawn_a, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "saga-task",
        )
        assert spawn_a is not None
        wt_a = Path(spawn_a["worktree_path"])
        commit_a = _commit_files(wt_a, {"api/schema.json": '{"version": 2}\n'}, "lib-a v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec")

        # Spawn, commit, verify app-b
        _, spawn_b, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "app-b",
            "--repo-root",
            str(self.repo_b),
            "--base",
            f"main@{self.base_b}",
            "--task-id",
            "saga-task",
        )
        assert spawn_b is not None
        wt_b = Path(spawn_b["worktree_path"])
        _commit_files(wt_b, {"app/main.py": "def run():\n    return 'v2'\n"}, "app-b v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")

        # Preflight passes
        self._driver("preflight-all", "--state-dir", str(self.state_dir), "--exec")

        # Land with --fail-stream app-b: lib-a lands then rolls back to exact base_a
        rc, land_res, _ = self._driver(
            "land",
            "--state-dir",
            str(self.state_dir),
            "--exec",
            "--fail-stream",
            "app-b",
            expect_rc=1,
        )
        self.assertEqual(rc, 1)
        assert land_res is not None
        self.assertFalse(land_res["ok"])
        self.assertEqual(land_res["phase"], "compensated")
        self.assertEqual(land_res["failed_stream"], "app-b")
        self.assertEqual(land_res["compensated"], ["lib-a"])

        # Verify lib-a was actually landed (in journal) and then rolled back in real Git to base_a
        events = self._read_events()
        land_events = [e for e in events if e["tx"] == "T_land" and e["stream"] == "lib-a"]
        self.assertEqual(len(land_events), 1)
        self.assertEqual(land_events[0]["meta"]["landed_sha"], commit_a)
        self.assertEqual(land_events[0]["meta"]["base_sha"], self.base_a)

        self.assertEqual(_git(self.repo_a, "rev-parse", "--verify", "HEAD"), self.base_a)
        self.assertEqual(_git(self.repo_b, "rev-parse", "--verify", "HEAD"), self.base_b)
        self.assertEqual(
            (self.repo_a / "api" / "schema.json").read_text(encoding="utf-8"),
            '{"version": 1}\n',
        )

        # Verify P_saga_compensate is consumed and no tokens leaked
        _, status_after, _ = self._driver("status", "--state-dir", str(self.state_dir))
        assert status_after is not None
        self.assertNotIn("P_saga_compensate", status_after["tokens"])
        self.assertNotIn("P_saga_commit", status_after["tokens"])
        self.assertIn("P_compensated:lib-a", status_after["tokens"])
        self.assertIn("P_failed:app-b", status_after["tokens"])

    def test_real_git_preflight_dirty_repo_fails_closed(self) -> None:
        self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.state_dir),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )
        _, spawn_a, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "dirty-task",
        )
        assert spawn_a is not None
        _commit_files(Path(spawn_a["worktree_path"]), {"api/schema.json": '{"v": 2}\n'}, "a")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec")

        _, spawn_b, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "app-b",
            "--repo-root",
            str(self.repo_b),
            "--base",
            f"main@{self.base_b}",
            "--task-id",
            "dirty-task",
        )
        assert spawn_b is not None
        _commit_files(Path(spawn_b["worktree_path"]), {"app/main.py": "x = 2\n"}, "b")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")

        # Dirty repo_a with an untracked file
        (self.repo_a / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        events_before = self._read_events()

        rc, pre_res, _ = self._driver(
            "preflight-all", "--state-dir", str(self.state_dir), "--exec", expect_rc=1
        )
        self.assertEqual(rc, 1)
        assert pre_res is not None
        self.assertFalse(pre_res["ok"])
        self.assertTrue(
            any(c["reason"] == "dirty_target_repo" and c["stream"] == "lib-a" for c in pre_res["conflicts"])
        )
        # Zero ledger mutation on failed preflight
        self.assertEqual(len(self._read_events()), len(events_before))

    def test_real_git_verify_ownership_violation_derives_fail(self) -> None:
        self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.state_dir),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )
        _, spawn_a, _ = self._driver(
            "spawn",
            "--state-dir",
            str(self.state_dir),
            "--stream",
            "lib-a",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "fail-task",
        )
        assert spawn_a is not None
        wt_a = Path(spawn_a["worktree_path"])
        # Commit to a path outside owned write globs (api/**, internal/**)
        bad_sha = _commit_files(wt_a, {"outside/secret.txt": "nope\n"}, "out of bounds write")

        _, verify_res, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec"
        )
        assert verify_res is not None
        self.assertEqual(verify_res["verdict"], "FAIL")
        self.assertEqual(verify_res["transition"], "T_recover")
        self.assertEqual(verify_res["ref"], bad_sha)
        self.assertEqual(len(verify_res["event"]["meta"]["error_hash"]), 64)

    def test_real_git_validate_workspaces_rejects_non_git_dir(self) -> None:
        non_git = self.root / "not-a-repo"
        non_git.mkdir()
        bad_ws = self.root / "bad-workspaces.json"
        bad_ws.write_text(
            json.dumps(
                {
                    "lib-a": {"repo_root": str(non_git), "default_branch": "main"},
                    "app-b": {"repo_root": str(self.repo_b), "default_branch": "main"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        rc, _, stderr = self._driver(
            "init",
            "--plan",
            str(self.plan_path),
            "--state-dir",
            str(self.root / "bad-state"),
            "--workspaces",
            str(bad_ws),
            "--validate-workspaces",
            expect_rc=2,
        )
        self.assertEqual(rc, 2)
        self.assertIn("not a git repository", stderr)


if __name__ == "__main__":
    unittest.main()
