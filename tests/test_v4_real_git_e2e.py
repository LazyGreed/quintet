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

    def _emit_manifest(
        self,
        *,
        worktree: Path,
        stream: str,
        project: str,
        ref: str,
        export_glob: str,
        out_path: Path,
    ) -> dict:
        _, out, _ = self._run_script(
            CONTRACT_SCRIPT,
            "emit-manifest",
            "--worktree",
            str(worktree),
            "--stream",
            stream,
            "--project",
            project,
            "--ref",
            ref,
            "--export",
            export_glob,
            "--out",
            str(out_path),
        )
        assert out is not None
        return out

    def _write_join_verdict(self, path: Path, lines: list[str]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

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

        # 6. Emit contract manifest + Vera JOIN verdicts and run preflight-all --exec
        manifest_a = self.root / "lib-a-manifest.json"
        self._emit_manifest(
            worktree=wt_a,
            stream="lib-a",
            project="lib-a",
            ref=f"{spawn_a['stream_branch']}@{commit_a}",
            export_glob="api/schema.json",
            out_path=manifest_a,
        )
        verdict_file = self._write_join_verdict(
            self.root / "join-verdict.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF {spawn_a['stream_branch']}@{commit_a}; "
                f"BASE {self.base_a}; INPUT_REFS lib-a={spawn_a['stream_branch']}@{commit_a}; "
                f"CONTRACT_DIGESTS lib-a={expected_digest_a}",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {spawn_b['stream_branch']}@{commit_b}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={spawn_b['stream_branch']}@{commit_b}; "
                f"CONTRACT_DIGESTS none",
            ],
        )
        _, pre_res, _ = self._driver(
            "preflight-all",
            "--state-dir",
            str(self.state_dir),
            "--join-verdict",
            str(verdict_file),
            "--contract-manifest",
            str(manifest_a),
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
        commit_b = _commit_files(wt_b, {"app/main.py": "def run():\n    return 'v2'\n"}, "app-b v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")

        # Preflight passes with valid Vera JOIN verdicts + contract manifest
        digest_a = self._compute_digest(wt_a, "api/schema.json")
        manifest_a = self.root / "saga-lib-a-manifest.json"
        self._emit_manifest(
            worktree=wt_a,
            stream="lib-a",
            project="lib-a",
            ref=f"{spawn_a['stream_branch']}@{commit_a}",
            export_glob="api/schema.json",
            out_path=manifest_a,
        )
        verdict_file = self._write_join_verdict(
            self.root / "saga-join-verdict.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF {spawn_a['stream_branch']}@{commit_a}; "
                f"BASE {self.base_a}; INPUT_REFS lib-a={spawn_a['stream_branch']}@{commit_a}; "
                f"CONTRACT_DIGESTS lib-a={digest_a}",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {spawn_b['stream_branch']}@{commit_b}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={spawn_b['stream_branch']}@{commit_b}; "
                f"CONTRACT_DIGESTS none",
            ],
        )
        self._driver(
            "preflight-all",
            "--state-dir",
            str(self.state_dir),
            "--join-verdict",
            str(verdict_file),
            "--contract-manifest",
            str(manifest_a),
            "--exec",
        )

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

    def _create_combined_integration_ref(
        self, repo: Path, base_sha: str, branch_name: str, commits: list[str]
    ) -> str:
        tmp_wt = self.root / f"int-wt-{branch_name.replace('/', '-')}"
        _git(repo, "worktree", "add", "-b", branch_name, str(tmp_wt), base_sha)
        try:
            for sha in commits:
                _git(tmp_wt, "merge", "--no-ff", "--no-edit", "-m", f"merge {sha[:8]}", sha)
            int_sha = _git(tmp_wt, "rev-parse", "--verify", "HEAD")
        finally:
            _git(repo, "worktree", "remove", "--force", str(tmp_wt))
            _git(repo, "worktree", "prune")
        return int_sha

    def test_real_git_multi_stream_same_repo_land_primary_on_target_true(self) -> None:
        multi_plan = self.root / "multi-same-repo.json"
        multi_plan.write_text(
            json.dumps(
                {
                    "streams": [
                        {"id": "s1", "project": "lib-a", "write": ["api/**"]},
                        {"id": "s2", "project": "lib-a", "write": ["internal/**"]},
                    ]
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sd = self.root / "state-multi-true"
        self._driver(
            "init",
            "--plan",
            str(multi_plan),
            "--state-dir",
            str(sd),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )

        _, sp1, _ = self._driver(
            "spawn",
            "--state-dir",
            str(sd),
            "--stream",
            "s1",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "multi-true",
        )
        _, sp2, _ = self._driver(
            "spawn",
            "--state-dir",
            str(sd),
            "--stream",
            "s2",
            "--repo-root",
            str(self.repo_a),
            "--base",
            f"main@{self.base_a}",
            "--task-id",
            "multi-true",
        )
        assert sp1 is not None and sp2 is not None
        c1 = _commit_files(Path(sp1["worktree_path"]), {"api/new_a.txt": "from s1\n"}, "s1 commit")
        c2 = _commit_files(Path(sp2["worktree_path"]), {"internal/new_b.txt": "from s2\n"}, "s2 commit")
        self._driver("verify", "--state-dir", str(sd), "--stream", "s1", "--exec")
        self._driver("verify", "--state-dir", str(sd), "--stream", "s2", "--exec")

        int_sha = self._create_combined_integration_ref(
            self.repo_a, self.base_a, "integration/multi-true", [c1, c2]
        )
        vf = self._write_join_verdict(
            self.root / "multi-true-join.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF integration/multi-true@{int_sha}; "
                f"BASE {self.base_a}; INPUT_REFS s1={sp1['stream_branch']}@{c1},s2={sp2['stream_branch']}@{c2}; "
                f"CONTRACT_DIGESTS none"
            ],
        )
        self._driver("preflight-all", "--state-dir", str(sd), "--join-verdict", str(vf), "--exec")

        _, land_res, _ = self._driver("land", "--state-dir", str(sd), "--exec")
        assert land_res is not None
        self.assertTrue(land_res["ok"])
        self.assertEqual(land_res["phase"], "landed")

        # Both streams' commits and files are present on main (zero commit wipe, no ff-only abort)
        head_main = _git(self.repo_a, "rev-parse", "--verify", "refs/heads/main")
        self.assertEqual((self.repo_a / "api" / "new_a.txt").read_text(encoding="utf-8"), "from s1\n")
        self.assertEqual((self.repo_a / "internal" / "new_b.txt").read_text(encoding="utf-8"), "from s2\n")
        _git(self.repo_a, "merge-base", "--is-ancestor", c1, head_main)
        _git(self.repo_a, "merge-base", "--is-ancestor", c2, head_main)
        _git(self.repo_a, "merge-base", "--is-ancestor", self.base_a, head_main)
        # No temporary integration worktree left behind
        wt_list = _git(self.repo_a, "worktree", "list", "--porcelain")
        self.assertNotIn("quintet-v4-integrate-", wt_list)

    def test_real_git_multi_stream_same_repo_primary_on_target_false_and_saga_rollback(self) -> None:
        # Checkout a separate branch on repo_a so primary_on_target=False for 'main'
        _git(self.repo_a, "checkout", "-b", "dev-other")
        dev_head = _git(self.repo_a, "rev-parse", "--verify", "HEAD")

        plan_path = self.root / "multi-false-plan.json"
        plan_path.write_text(
            json.dumps(
                {
                    "streams": [
                        {"id": "s1", "project": "lib-a", "write": ["api/**"]},
                        {"id": "s2", "project": "lib-a", "write": ["internal/**"]},
                        {"id": "app-b", "project": "app-b", "write": ["app/**"], "depends": ["s1", "s2"]},
                    ]
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Sub-case A: Full landing with primary_on_target=False preserves BOTH s1 and s2 commits (no silent clobber)
        sd_ok = self.root / "state-multi-false-ok"
        self._driver(
            "init",
            "--plan",
            str(plan_path),
            "--state-dir",
            str(sd_ok),
            "--workspaces",
            str(self.workspaces_path),
            "--validate-workspaces",
        )
        _, sp1, _ = self._driver(
            "spawn", "--state-dir", str(sd_ok), "--stream", "s1",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "mf-ok",
        )
        _, sp2, _ = self._driver(
            "spawn", "--state-dir", str(sd_ok), "--stream", "s2",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "mf-ok",
        )
        assert sp1 is not None and sp2 is not None
        c1 = _commit_files(Path(sp1["worktree_path"]), {"api/s1_file.txt": "s1-ok\n"}, "s1 ok")
        c2 = _commit_files(Path(sp2["worktree_path"]), {"internal/s2_file.txt": "s2-ok\n"}, "s2 ok")
        self._driver("verify", "--state-dir", str(sd_ok), "--stream", "s1", "--exec")
        self._driver("verify", "--state-dir", str(sd_ok), "--stream", "s2", "--exec")

        _, spb, _ = self._driver(
            "spawn", "--state-dir", str(sd_ok), "--stream", "app-b",
            "--repo-root", str(self.repo_b), "--base", f"main@{self.base_b}", "--task-id", "mf-ok",
        )
        assert spb is not None
        cb = _commit_files(Path(spb["worktree_path"]), {"app/main.py": "def run(): return 'v3'\n"}, "app-b ok")
        self._driver("verify", "--state-dir", str(sd_ok), "--stream", "app-b", "--exec")

        int_sha = self._create_combined_integration_ref(
            self.repo_a, self.base_a, "integration/mf-ok", [c1, c2]
        )
        vf = self._write_join_verdict(
            self.root / "mf-ok-join.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF integration/mf-ok@{int_sha}; "
                f"BASE {self.base_a}; INPUT_REFS s1={sp1['stream_branch']}@{c1},s2={sp2['stream_branch']}@{c2}; "
                f"CONTRACT_DIGESTS none",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {spb['stream_branch']}@{cb}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={spb['stream_branch']}@{cb}; CONTRACT_DIGESTS none",
            ],
        )
        self._driver("preflight-all", "--state-dir", str(sd_ok), "--join-verdict", str(vf), "--exec")
        _, land_ok, _ = self._driver("land", "--state-dir", str(sd_ok), "--exec")
        assert land_ok is not None
        self.assertTrue(land_ok["ok"])

        main_tip = _git(self.repo_a, "rev-parse", "--verify", "refs/heads/main")
        _git(self.repo_a, "merge-base", "--is-ancestor", c1, main_tip)
        _git(self.repo_a, "merge-base", "--is-ancestor", c2, main_tip)
        self.assertEqual(_git(self.repo_a, "show", "refs/heads/main:api/s1_file.txt"), "s1-ok")
        self.assertEqual(_git(self.repo_a, "show", "refs/heads/main:internal/s2_file.txt"), "s2-ok")
        self.assertEqual(_git(self.repo_a, "rev-parse", "--verify", "HEAD"), dev_head)

        # Sub-case B: Reset main back to base_a and test Saga rollback when app-b fails
        _git(self.repo_a, "update-ref", "refs/heads/main", self.base_a)
        _git(self.repo_b, "reset", "--hard", self.base_b)

        sd_rb = self.root / "state-multi-false-rb"
        self._driver(
            "init", "--plan", str(plan_path), "--state-dir", str(sd_rb),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )
        _, rp1, _ = self._driver(
            "spawn", "--state-dir", str(sd_rb), "--stream", "s1",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "mf-rb",
        )
        _, rp2, _ = self._driver(
            "spawn", "--state-dir", str(sd_rb), "--stream", "s2",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "mf-rb",
        )
        assert rp1 is not None and rp2 is not None
        rc1 = _commit_files(Path(rp1["worktree_path"]), {"api/rb1.txt": "rb1\n"}, "rb1")
        rc2 = _commit_files(Path(rp2["worktree_path"]), {"internal/rb2.txt": "rb2\n"}, "rb2")
        self._driver("verify", "--state-dir", str(sd_rb), "--stream", "s1", "--exec")
        self._driver("verify", "--state-dir", str(sd_rb), "--stream", "s2", "--exec")
        _, rpb, _ = self._driver(
            "spawn", "--state-dir", str(sd_rb), "--stream", "app-b",
            "--repo-root", str(self.repo_b), "--base", f"main@{self.base_b}", "--task-id", "mf-rb",
        )
        assert rpb is not None
        rcb = _commit_files(Path(rpb["worktree_path"]), {"app/main.py": "def run(): return 'rb'\n"}, "rb b")
        self._driver("verify", "--state-dir", str(sd_rb), "--stream", "app-b", "--exec")

        int_rb = self._create_combined_integration_ref(
            self.repo_a, self.base_a, "integration/mf-rb", [rc1, rc2]
        )
        vf_rb = self._write_join_verdict(
            self.root / "mf-rb-join.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF integration/mf-rb@{int_rb}; "
                f"BASE {self.base_a}; INPUT_REFS s1={rp1['stream_branch']}@{rc1},s2={rp2['stream_branch']}@{rc2}; "
                f"CONTRACT_DIGESTS none",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {rpb['stream_branch']}@{rcb}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={rpb['stream_branch']}@{rcb}; CONTRACT_DIGESTS none",
            ],
        )
        self._driver("preflight-all", "--state-dir", str(sd_rb), "--join-verdict", str(vf_rb), "--exec")

        rc, rb_res, _ = self._driver(
            "land", "--state-dir", str(sd_rb), "--exec", "--fail-stream", "app-b", expect_rc=1
        )
        self.assertEqual(rc, 1)
        assert rb_res is not None
        self.assertEqual(rb_res["phase"], "compensated")
        # repo_a refs/heads/main rolled back cleanly to original base_a
        self.assertEqual(_git(self.repo_a, "rev-parse", "--verify", "refs/heads/main"), self.base_a)
        self.assertEqual(_git(self.repo_a, "rev-parse", "--verify", "HEAD"), dev_head)
        self.assertEqual(_git(self.repo_b, "rev-parse", "--verify", "HEAD"), self.base_b)

    def test_real_git_preflight_join_verdict_and_manifest_fail_closed(self) -> None:
        self._driver(
            "init", "--plan", str(self.plan_path), "--state-dir", str(self.state_dir),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )
        _, sp_a, _ = self._driver(
            "spawn", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "jv-task",
        )
        assert sp_a is not None
        wt_a = Path(sp_a["worktree_path"])
        c_a = _commit_files(wt_a, {"api/schema.json": '{"version": 2}\n'}, "a v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec")

        _, sp_b, _ = self._driver(
            "spawn", "--state-dir", str(self.state_dir), "--stream", "app-b",
            "--repo-root", str(self.repo_b), "--base", f"main@{self.base_b}", "--task-id", "jv-task",
        )
        assert sp_b is not None
        wt_b = Path(sp_b["worktree_path"])
        c_b = _commit_files(wt_b, {"app/main.py": "def run(): return 'v2'\n"}, "b v2")
        self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")

        dig_a = self._compute_digest(wt_a, "api/schema.json")
        manifest_a = self.root / "jv-manifest-a.json"
        self._emit_manifest(
            worktree=wt_a,
            stream="lib-a",
            project="lib-a",
            ref=f"{sp_a['stream_branch']}@{c_a}",
            export_glob="api/schema.json",
            out_path=manifest_a,
        )

        # 1. Missing JOIN verdict and missing manifest -> fail closed
        _, r1, _ = self._driver("preflight-all", "--state-dir", str(self.state_dir), "--exec", expect_rc=1)
        assert r1 is not None
        reasons1 = {c["reason"] for c in r1["conflicts"]}
        self.assertIn("missing_join_verdict", reasons1)
        self.assertIn("missing_contract_manifest", reasons1)

        # 2. Tampered VERDICT (FAIL) + tampered CONTRACT_DIGESTS -> fail closed
        bad_vf = self._write_join_verdict(
            self.root / "bad-join.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT FAIL; INTEGRATION_REF {sp_a['stream_branch']}@{c_a}; "
                f"BASE {self.base_a}; INPUT_REFS lib-a={sp_a['stream_branch']}@{c_a}; "
                f"CONTRACT_DIGESTS lib-a={'0' * 64}",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {sp_b['stream_branch']}@{c_b}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={sp_b['stream_branch']}@{c_b}; CONTRACT_DIGESTS none",
            ],
        )
        _, r2, _ = self._driver(
            "preflight-all", "--state-dir", str(self.state_dir),
            "--join-verdict", str(bad_vf), "--contract-manifest", str(manifest_a), "--exec",
            expect_rc=1,
        )
        assert r2 is not None
        reasons2 = {c["reason"] for c in r2["conflicts"]}
        self.assertIn("join_verdict_not_pass", reasons2)
        self.assertIn("join_verdict_contract_digest_mismatch", reasons2)

        # 3. Valid JOIN verdict but tampered contract manifest -> fail closed
        good_vf = self._write_join_verdict(
            self.root / "good-join.txt",
            [
                f"JOIN; PROJECT lib-a; VERDICT PASS; INTEGRATION_REF {sp_a['stream_branch']}@{c_a}; "
                f"BASE {self.base_a}; INPUT_REFS lib-a={sp_a['stream_branch']}@{c_a}; "
                f"CONTRACT_DIGESTS lib-a={dig_a}",
                f"JOIN; PROJECT app-b; VERDICT PASS; INTEGRATION_REF {sp_b['stream_branch']}@{c_b}; "
                f"BASE {self.base_b}; INPUT_REFS app-b={sp_b['stream_branch']}@{c_b}; CONTRACT_DIGESTS none",
            ],
        )
        tampered_manifest = self.root / "tampered-manifest.json"
        mdata = json.loads(manifest_a.read_text(encoding="utf-8"))
        mdata["contract_digest"] = "f" * 64
        tampered_manifest.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")
        _, r3, _ = self._driver(
            "preflight-all", "--state-dir", str(self.state_dir),
            "--join-verdict", str(good_vf), "--contract-manifest", str(tampered_manifest), "--exec",
            expect_rc=1,
        )
        assert r3 is not None
        self.assertTrue(any(c["reason"] == "contract_manifest_mismatch" for c in r3["conflicts"]))

        # 4. Valid JOIN verdict + valid contract manifest -> PASS
        _, r4, _ = self._driver(
            "preflight-all", "--state-dir", str(self.state_dir),
            "--join-verdict", str(good_vf), "--contract-manifest", str(manifest_a), "--exec",
            expect_rc=0,
        )
        assert r4 is not None
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["phase"], "commit")

    def test_real_git_spawn_race_and_failure_orphan_cleanup(self) -> None:
        self._driver(
            "init", "--plan", str(self.plan_path), "--state-dir", str(self.state_dir),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )

        # 1. Two concurrent spawn processes racing for lib-a -> exactly 1 wins, 1 loses, no orphan
        cmd = [
            sys.executable, str(DRIVER_SCRIPT), "spawn",
            "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}",
            "--task-id", "race-task",
        ]
        p1 = subprocess.Popen(cmd, env=_clean_git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=_clean_git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=20)
        out2, err2 = p2.communicate(timeout=20)
        rcs = sorted([p1.returncode, p2.returncode])
        self.assertEqual(rcs, [0, 1], f"expected [0, 1], got {rcs}: ({out1}{err1}) vs ({out2}{err2})")

        # 2. Forced ledger failure after worktree creation cleans up newly created worktree + branch
        import argparse
        import importlib.util

        sd2 = self.root / "state-spawn-cleanup"
        self._driver(
            "init", "--plan", str(self.plan_path), "--state-dir", str(sd2),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )
        spec = importlib.util.spec_from_file_location("v4_driver_test_spawn", DRIVER_SCRIPT)
        assert spec is not None and spec.loader is not None
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)

        orig_append_lines = drv.v4_ledger._append_jsonl_lines

        def _boom_append(path: Path, records: list) -> None:
            raise OSError("simulated append failure after worktree creation")

        drv.v4_ledger._append_jsonl_lines = _boom_append
        try:
            args = argparse.Namespace(
                state_dir=str(sd2),
                stream="lib-a",
                pid=None,
                repo_root=str(self.repo_a),
                base=f"main@{self.base_a}",
                task_id="cleanup-task",
            )
            with self.assertRaises(OSError):
                drv._cmd_spawn(args)
        finally:
            drv.v4_ledger._append_jsonl_lines = orig_append_lines

        expected_wt = self.repo_a / ".wt" / "cleanup-task" / "lib-a"
        self.assertFalse(expected_wt.exists(), f"orphaned worktree left on disk: {expected_wt}")
        branches = _git(self.repo_a, "branch", "--list", "wt/cleanup-task/*")
        self.assertEqual(branches, "", f"orphaned branch left in git: {branches}")

    def test_real_git_two_stage_verify_mechanical_gates_before_vera(self) -> None:
        self._driver(
            "init", "--plan", str(self.plan_path), "--state-dir", str(self.state_dir),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )
        _, sp_a, _ = self._driver(
            "spawn", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "twostage",
        )
        assert sp_a is not None
        wt_a = Path(sp_a["worktree_path"])
        c_a = _commit_files(wt_a, {"api/schema.json": '{"version": 2}\n'}, "valid schema edit")

        # 1. --mechanical-only PASS with lint + test + mech commands does NOT mutate ledger
        _, m_pass, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--mechanical-only",
            "--lint-cmd", "test -f api/schema.json",
            "--test-cmd", "python3 -c 'import json; assert json.load(open(\"api/schema.json\"))[\"version\"] == 2'",
            "--mech-cmd", "true",
            expect_rc=0,
        )
        assert m_pass is not None
        self.assertTrue(m_pass["ok"])
        self.assertTrue(m_pass["mechanical_only"])
        self.assertEqual(m_pass["stage"], "mechanical")
        self.assertEqual(m_pass["verdict"], "PASS")
        self.assertIsNone(m_pass["failure_class"])
        _, st_after_mech = self._driver("status", "--state-dir", str(self.state_dir))[:2]
        assert st_after_mech is not None
        self.assertIn("P_active:lib-a", st_after_mech["tokens"])

        # 2. --mechanical-only FAIL on failing test command -> rc=1, failure_class=test_fail, ledger untouched
        _, m_fail, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--mechanical-only", "--test-cmd", "echo boom >&2 && exit 1",
            expect_rc=1,
        )
        assert m_fail is not None
        self.assertFalse(m_fail["ok"])
        self.assertEqual(m_fail["failure_class"], "test_fail")
        self.assertIn("failing test", m_fail["recovery_hint"].lower())
        _, st_after_mech_fail = self._driver("status", "--state-dir", str(self.state_dir))[:2]
        assert st_after_mech_fail is not None
        self.assertIn("P_active:lib-a", st_after_mech_fail["tokens"])

        # 3. Stage 1 contract manifest drift fails fast BEFORE Vera verdict
        manifest_a = self.root / "bad-manifest-a.json"
        self._emit_manifest(
            worktree=wt_a,
            stream="lib-a",
            project="lib-a",
            ref=f"{sp_a['stream_branch']}@{c_a}",
            export_glob="api/schema.json",
            out_path=manifest_a,
        )
        mdata = json.loads(manifest_a.read_text(encoding="utf-8"))
        mdata["contract_digest"] = "0" * 64
        manifest_a.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")

        missing_verdict = self.root / "nonexistent-vera-verdict.txt"
        _, r_drift, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--exec", "--contract-manifest", str(manifest_a),
            "--verdict-file", str(missing_verdict),
            expect_rc=0,
        )
        assert r_drift is not None
        self.assertEqual(r_drift["verdict"], "FAIL")
        self.assertEqual(r_drift["stage"], "mechanical")
        self.assertTrue(r_drift["vera_skipped"])
        self.assertEqual(r_drift["failure_class"], "contract_drift")
        self.assertIn("contract", r_drift["recovery_hint"].lower())

        # 4. Recover -> Stage 1 test_fail fails fast BEFORE Vera verdict
        self._driver("recover", "--state-dir", str(self.state_dir), "--stream", "lib-a")
        _, r_test, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--exec", "--test-cmd", "exit 1",
            "--verdict-file", str(missing_verdict),
            expect_rc=0,
        )
        assert r_test is not None
        self.assertEqual(r_test["verdict"], "FAIL")
        self.assertEqual(r_test["stage"], "mechanical")
        self.assertTrue(r_test["vera_skipped"])
        self.assertEqual(r_test["failure_class"], "test_fail")

        # 5. Recover -> Stage 1 PASS + Stage 2 Vera --verdict FAIL -> stage=vera, vera_skipped=False
        self._driver("recover", "--state-dir", str(self.state_dir), "--stream", "lib-a")
        _, r_vera, _ = self._driver(
            "verify", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--exec", "--verdict", "FAIL", "--failure-class", "unknown",
            "--failure-message", "Vera requested docstring fix",
            expect_rc=0,
        )
        assert r_vera is not None
        self.assertEqual(r_vera["verdict"], "FAIL")
        self.assertEqual(r_vera["stage"], "vera")
        self.assertFalse(r_vera["vera_skipped"])
        self.assertEqual(r_vera["failure_class"], "unknown")
        self.assertEqual(r_vera["last_failure"], "Vera requested docstring fix")

    def test_real_git_brief_compiler_with_upstream_diffs_and_retry_fingerprint(self) -> None:
        self._driver(
            "init", "--plan", str(self.plan_path), "--state-dir", str(self.state_dir),
            "--workspaces", str(self.workspaces_path), "--validate-workspaces",
        )
        _, sp_a, _ = self._driver(
            "spawn", "--state-dir", str(self.state_dir), "--stream", "lib-a",
            "--repo-root", str(self.repo_a), "--base", f"main@{self.base_a}", "--task-id", "brief-git",
        )
        assert sp_a is not None
        wt_a = Path(sp_a["worktree_path"])
        _commit_files(wt_a, {"api/schema.json": '{"version": 3}\n'}, "schema v3")
        _, ver_a, _ = self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "lib-a", "--exec")
        assert ver_a is not None

        # 1. Brief for downstream app-b includes CONTRACT_BINDINGS + live UPSTREAM_DIFFS
        _, b_json, _ = self._driver(
            "brief", "--run-dir", str(self.state_dir), "--stream", "app-b", "--format", "json"
        )
        assert b_json is not None
        self.assertEqual(b_json["transition"], "T_spawn")
        self.assertEqual(b_json["project"], "app-b")
        self.assertEqual(b_json["target_branch"], "main")
        self.assertEqual(b_json["write_ownership"], ["app/**"])
        self.assertEqual(len(b_json["contract_bindings"]), 1)
        self.assertEqual(b_json["contract_bindings"][0]["upstream"], "lib-a")
        self.assertEqual(b_json["contract_bindings"][0]["expected_digest"], ver_a["digest"])
        self.assertEqual(len(b_json["upstream_diffs"]), 1)
        self.assertIn("api/schema.json", b_json["upstream_diffs"][0]["changed_files"])
        self.assertIn("api/schema.json", b_json["upstream_diffs"][0]["diff_stat"])

        md_proc = subprocess.run(
            [sys.executable, str(DRIVER_SCRIPT), "brief", "--run-dir", str(self.state_dir), "--stream", "app-b"],
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(md_proc.returncode, 0, md_proc.stderr)
        self.assertIn("STREAM app-b  TRANSITION T_spawn", md_proc.stdout)
        self.assertIn("CONTRACT_BINDINGS:", md_proc.stdout)
        self.assertIn("## UPSTREAM_DIFFS", md_proc.stdout)
        self.assertIn("api/schema.json", md_proc.stdout)

        # 2. Spawn app-b, introduce ownership violation -> verify fails with ownership -> brief infers T_retry
        _, sp_b, _ = self._driver(
            "spawn", "--state-dir", str(self.state_dir), "--stream", "app-b",
            "--repo-root", str(self.repo_b), "--base", f"main@{self.base_b}", "--task-id", "brief-git",
        )
        assert sp_b is not None
        wt_b = Path(sp_b["worktree_path"])
        _commit_files(wt_b, {"outside.txt": "bad edit\n"}, "out of scope")
        _, fail_b, _ = self._driver("verify", "--state-dir", str(self.state_dir), "--stream", "app-b", "--exec")
        assert fail_b is not None
        self.assertEqual(fail_b["verdict"], "FAIL")
        self.assertEqual(fail_b["failure_class"], "ownership")
        self.assertTrue(fail_b["vera_skipped"])

        _, retry_brief, _ = self._driver(
            "brief", "--run-dir", str(self.state_dir), "--stream", "app-b", "--format", "json"
        )
        assert retry_brief is not None
        self.assertEqual(retry_brief["transition"], "T_retry")
        self.assertIsNotNone(retry_brief["last_failure"])
        self.assertEqual(retry_brief["last_failure"]["failure_class"], "ownership")
        self.assertEqual(retry_brief["last_failure"]["error_hash"], fail_b["error_hash"])
        self.assertIn("WRITE OWNERSHIP", retry_brief["last_failure"]["recovery_hint"])


if __name__ == "__main__":
    unittest.main()
