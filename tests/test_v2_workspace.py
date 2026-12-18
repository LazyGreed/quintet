#!/usr/bin/env python3
"""Unit and CLI tests for skills/verification/scripts/v2-workspace.py (ADR 0009 Wave A1)."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "skills" / "verification" / "scripts" / "v2-workspace.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("v2_workspace", str(SCRIPT_PATH))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


v2w = _load_module()


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path, branch: str = "main") -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    (path / "README.md").write_text(f"# {path.name}\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial commit")
    return _git(path, "rev-parse", "HEAD")


def _run_cli(
    *args: str,
    env_extra: dict = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("QUINTET_WORKSPACES_FILE", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        env=env,
        capture_output=True,
        text=True,
    )


class TestV2WorkspaceRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="quintet-v2-ws-test.")
        self.tmp = Path(self._tmp.name)
        self.registry = self.tmp / "config" / "workspaces.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_three_disconnected_repos_full_lifecycle(self) -> None:
        repo_a = self.tmp / "repo-alpha"
        repo_b = self.tmp / "repo-beta"
        repo_c = self.tmp / "repo-gamma"
        sha_a = _init_repo(repo_a, branch="main")
        sha_b = _init_repo(repo_b, branch="develop")
        sha_c = _init_repo(repo_c, branch="trunk")

        # Symlink to repo_c to verify realpath canonicalization.
        link_c = self.tmp / "link-gamma"
        link_c.symlink_to(repo_c, target_is_directory=True)

        # Add 3 disconnected repos via --registry and QUINTET_WORKSPACES_FILE.
        r1 = _run_cli("add", str(repo_a), "--id", "alpha", "--json", "--registry", str(self.registry))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        p1 = json.loads(r1.stdout)["project"]
        self.assertEqual(p1["project_id"], "alpha")
        self.assertEqual(p1["repo_root"], os.path.realpath(repo_a))
        self.assertEqual(p1["common_dir"], os.path.realpath(repo_a / ".git"))
        self.assertEqual(p1["default_branch"], "main")

        r2 = _run_cli(
            "add", str(repo_b), "--branch", "release", "--json",
            env_extra={"QUINTET_WORKSPACES_FILE": str(self.registry)},
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        p2 = json.loads(r2.stdout)["project"]
        self.assertEqual(p2["project_id"], "repo-beta")
        self.assertEqual(p2["default_branch"], "release")

        r3 = _run_cli("--registry", str(self.registry), "add", str(link_c), "--id", "gamma", "--json")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        p3 = json.loads(r3.stdout)["project"]
        self.assertEqual(p3["repo_root"], os.path.realpath(repo_c))
        self.assertEqual(p3["default_branch"], "trunk")

        # List all 3 sorted by project_id.
        rl = _run_cli("list", "--json", "--registry", str(self.registry))
        self.assertEqual(rl.returncode, 0, rl.stderr)
        listed = json.loads(rl.stdout)["projects"]
        self.assertEqual([p["project_id"] for p in listed], ["alpha", "gamma", "repo-beta"])

        # Resolve by id, repo_root, nested subdir, symlink, and linked worktree.
        sub_a = repo_a / "src" / "pkg"
        sub_a.mkdir(parents=True)
        for query, expected_id in [
            ("alpha", "alpha"),
            (str(repo_b), "repo-beta"),
            (str(sub_a), "alpha"),
            (str(link_c), "gamma"),
        ]:
            rr = _run_cli("resolve", query, "--json", "--registry", str(self.registry))
            self.assertEqual(rr.returncode, 0, rr.stderr)
            self.assertEqual(json.loads(rr.stdout)["project"]["project_id"], expected_id)

        # Create active .wt/ worktrees in repo_a and dirty repo_b.
        wt1 = repo_a / ".wt" / "task-1" / "stream-a"
        wt2 = repo_a / ".wt" / "task-1" / "stream-b"
        _git(repo_a, "worktree", "add", "-b", "wt/task-1/stream-a", str(wt1), "HEAD")
        _git(repo_a, "worktree", "add", "-b", "wt/task-1/stream-b", str(wt2), "HEAD")
        (repo_b / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        # Resolve from inside .wt/ linked worktree.
        r_wt = _run_cli("resolve", str(wt1), "--json", "--registry", str(self.registry))
        self.assertEqual(r_wt.returncode, 0, r_wt.stderr)
        self.assertEqual(json.loads(r_wt.stdout)["project"]["project_id"], "alpha")

        # Status reports branch, head, clean, active_worktrees.
        # Note: repo_a has untracked .wt/ unless excluded; exclude /.wt/ like Quintet does.
        info_dir = repo_a / ".git" / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        (info_dir / "exclude").write_text("/.wt/\n", encoding="utf-8")
        rs = _run_cli("status", "--json", "--registry", str(self.registry))
        self.assertEqual(rs.returncode, 0, rs.stderr)
        by_id = {item["project_id"]: item for item in json.loads(rs.stdout)["projects"]}

        self.assertEqual(by_id["alpha"]["branch"], "main")
        self.assertEqual(by_id["alpha"]["head"], sha_a)
        self.assertTrue(by_id["alpha"]["clean"])
        self.assertEqual(by_id["alpha"]["active_worktrees"], 2)

        self.assertEqual(by_id["repo-beta"]["branch"], "develop")
        self.assertEqual(by_id["repo-beta"]["head"], sha_b)
        self.assertFalse(by_id["repo-beta"]["clean"])
        self.assertEqual(by_id["repo-beta"]["active_worktrees"], 0)

        self.assertEqual(by_id["gamma"]["branch"], "trunk")
        self.assertEqual(by_id["gamma"]["head"], sha_c)
        self.assertTrue(by_id["gamma"]["clean"])
        self.assertEqual(by_id["gamma"]["active_worktrees"], 0)

        # Remove one repo and verify persistence.
        rrm = _run_cli("remove", "repo-beta", "--json", "--registry", str(self.registry))
        self.assertEqual(rrm.returncode, 0, rrm.stderr)
        self.assertEqual(json.loads(rrm.stdout)["removed"]["project_id"], "repo-beta")

        rl2 = _run_cli("list", "--json", "--registry", str(self.registry))
        self.assertEqual(
            [p["project_id"] for p in json.loads(rl2.stdout)["projects"]],
            ["alpha", "gamma"],
        )

        # Removing unknown id fails closed.
        rrm_missing = _run_cli("remove", "repo-beta", "--json", "--registry", str(self.registry))
        self.assertNotEqual(rrm_missing.returncode, 0)
        self.assertFalse(json.loads(rrm_missing.stderr)["ok"])

    def test_duplicate_common_dir_and_project_id_rejected(self) -> None:
        repo = self.tmp / "primary"
        _init_repo(repo)
        wt = self.tmp / "external-wt"
        _git(repo, "worktree", "add", "-b", "feat/x", str(wt), "HEAD")

        r1 = _run_cli("add", str(repo), "--id", "primary", "--json", "--registry", str(self.registry))
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Duplicate project_id rejected.
        repo2 = self.tmp / "other"
        _init_repo(repo2)
        r_dup_id = _run_cli("add", str(repo2), "--id", "primary", "--json", "--registry", str(self.registry))
        self.assertNotEqual(r_dup_id.returncode, 0)
        self.assertIn("duplicate project_id", json.loads(r_dup_id.stderr)["error"])

        # Duplicate common_dir via linked worktree under a different project_id rejected.
        r_dup_common = _run_cli("add", str(wt), "--id", "linked-alias", "--json", "--registry", str(self.registry))
        self.assertNotEqual(r_dup_common.returncode, 0)
        self.assertIn("duplicate common_dir", json.loads(r_dup_common.stderr)["error"])

    def test_nested_git_roots_rejected_both_directions(self) -> None:
        outer = self.tmp / "outer"
        inner = outer / "sub" / "inner"
        _init_repo(outer)
        _init_repo(inner)

        # Register outer first, then try inner -> rejected.
        reg1 = self.tmp / "reg1.json"
        self.assertEqual(_run_cli("add", str(outer), "--id", "outer", "--registry", str(reg1)).returncode, 0)
        res_inner = _run_cli("add", str(inner), "--id", "inner", "--json", "--registry", str(reg1))
        self.assertNotEqual(res_inner.returncode, 0)
        self.assertIn("nested or overlapping", json.loads(res_inner.stderr)["error"])

        # Register inner first, then try outer -> rejected.
        reg2 = self.tmp / "reg2.json"
        self.assertEqual(_run_cli("add", str(inner), "--id", "inner", "--registry", str(reg2)).returncode, 0)
        res_outer = _run_cli("add", str(outer), "--id", "outer", "--json", "--registry", str(reg2))
        self.assertNotEqual(res_outer.returncode, 0)
        self.assertIn("nested or overlapping", json.loads(res_outer.stderr)["error"])

    def test_non_git_and_bare_repo_rejected(self) -> None:
        plain_dir = self.tmp / "not-a-repo"
        plain_dir.mkdir()
        r_plain = _run_cli("add", str(plain_dir), "--id", "plain", "--json", "--registry", str(self.registry))
        self.assertNotEqual(r_plain.returncode, 0)
        self.assertIn("not a git working tree", json.loads(r_plain.stderr)["error"])

        missing = self.tmp / "does-not-exist"
        r_missing = _run_cli("add", str(missing), "--id", "missing", "--json", "--registry", str(self.registry))
        self.assertNotEqual(r_missing.returncode, 0)

        bare = self.tmp / "bare.git"
        bare.mkdir()
        _git(bare, "init", "--bare")
        r_bare = _run_cli("add", str(bare), "--id", "bare", "--json", "--registry", str(self.registry))
        self.assertNotEqual(r_bare.returncode, 0)
        self.assertIn("not a git working tree", json.loads(r_bare.stderr)["error"])

    def test_control_chars_and_invalid_project_ids_rejected(self) -> None:
        repo = self.tmp / "valid-repo"
        _init_repo(repo)
        reg = v2w.WorkspaceRegistry.load(self.registry)

        for bad_id in ["bad\nid", "bad\rid", "bad\x00id", "bad\x1bid", "bad\x7fid", "bad id", "a/b", ".", "..", ""]:
            with self.assertRaises(v2w.WorkspaceError, msg=f"should reject {bad_id!r}"):
                reg.add(str(repo), project_id=bad_id)

        for bad_path in [f"{repo}\n", f"{repo}\x00", f"{repo}\x1b"]:
            with self.assertRaises(v2w.WorkspaceError, msg=f"should reject path {bad_path!r}"):
                reg.add(bad_path, project_id="ok")

        with self.assertRaises(v2w.WorkspaceError):
            reg.add(str(repo), project_id="ok", default_branch="main\n")

        with self.assertRaises(v2w.WorkspaceError):
            reg.resolve("alpha\x07")

        with self.assertRaises(v2w.WorkspaceError):
            v2w.resolve_registry_path("/tmp/bad\npath.json")

    def test_clean_git_env_ignores_poisoned_git_vars(self) -> None:
        repo = self.tmp / "isolated-repo"
        _init_repo(repo)
        poison = {
            "GIT_DIR": "/nonexistent/poison/.git",
            "GIT_WORK_TREE": "/nonexistent/poison",
            "GIT_INDEX_FILE": "/nonexistent/poison/index",
        }
        res = _run_cli("add", str(repo), "--id", "iso", "--json", "--registry", str(self.registry), env_extra=poison)
        self.assertEqual(res.returncode, 0, res.stderr)
        st = _run_cli("status", "--json", "--registry", str(self.registry), env_extra=poison)
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertTrue(json.loads(st.stdout)["projects"][0]["clean"])

    def test_atomic_persistence_permissions_and_failure_rollback(self) -> None:
        repo1 = self.tmp / "r1"
        repo2 = self.tmp / "r2"
        _init_repo(repo1)
        _init_repo(repo2)

        reg = v2w.WorkspaceRegistry.load(self.registry)
        reg.add(str(repo1), project_id="r1")

        # Verify 0o600 permissions and no lingering temp files.
        mode = stat.S_IMODE(os.stat(self.registry).st_mode)
        self.assertEqual(mode, 0o600)
        leftovers = [p.name for p in self.registry.parent.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])
        original_bytes = self.registry.read_bytes()

        # Simulate failure during os.replace: existing file remains untouched and temp file cleaned up.
        with mock.patch.object(v2w.os, "replace", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                reg.add(str(repo2), project_id="r2")

        self.assertEqual(self.registry.read_bytes(), original_bytes)
        leftovers_after = [p.name for p in self.registry.parent.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers_after, [])

        # Corrupted JSON fails closed on load.
        bad_reg = self.tmp / "corrupt.json"
        bad_reg.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(v2w.WorkspaceError):
            v2w.WorkspaceRegistry.load(bad_reg)

    def test_script_is_executable(self) -> None:
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), f"{SCRIPT_PATH} must be executable")


    def test_no_unused_git_env_drop_and_concurrent_flock_and_symlink(self) -> None:
        # Unused _GIT_ENV_DROP constant must not exist.
        self.assertFalse(hasattr(v2w, "_GIT_ENV_DROP"))

        # Concurrent add calls via subprocesses must not lose entries thanks to flock.
        repos = [self.tmp / f"conc-{i}" for i in range(6)]
        for r in repos:
            _init_repo(r)
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", str(SCRIPT_PATH), "--registry", str(self.registry),
                 "add", str(repo), "--id", f"c{i}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for i, repo in enumerate(repos)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, out + err)

        reg = v2w.WorkspaceRegistry.load(self.registry)
        self.assertEqual({e.project_id for e in reg.list()}, {f"c{i}" for i in range(6)})

        # Symlinked script execution resolves _quintet_common.py via realpath(__file__).
        sym_dir = self.tmp / "symbin"
        sym_dir.mkdir(exist_ok=True)
        sym_script = sym_dir / "v2-workspace.py"
        sym_script.symlink_to(SCRIPT_PATH)
        res = subprocess.run(
            [sys.executable, "-B", str(sym_script), "--registry", str(self.registry), "list", "--json"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(len(json.loads(res.stdout)["projects"]), 6)

if __name__ == "__main__":
    unittest.main()
