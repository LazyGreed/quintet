"""Tests for skills/verification/scripts/v2-contract.py (ADR 0009 Wave B1)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "skills" / "verification" / "scripts" / "v2-contract.py"


def _git(cwd: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (path / "proto").mkdir()
    (path / "proto" / "user.proto").write_text("syntax = \"proto3\";\nmessage User {}\n", encoding="utf-8")
    (path / "proto" / "order.proto").write_text("syntax = \"proto3\";\nmessage Order {}\n", encoding="utf-8")
    (path / "proto" / "v2").mkdir()
    (path / "proto" / "v2" / "extra.proto").write_text("syntax = \"proto3\";\nmessage Extra {}\n", encoding="utf-8")
    (path / "proto" / "README.md").write_text("# Proto docs\n", encoding="utf-8")
    (path / "README.md").write_text("# Root docs\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD")


def _run_cli(*args: str, env_override: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
    )


class V2ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="quintet-v2-contract-test.")
        self.tmp = Path(self._tmp.name)
        self.wt = self.tmp / "repo"
        self.head = _init_repo(self.wt)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_script_is_executable(self) -> None:
        self.assertTrue(os.access(SCRIPT, os.X_OK), f"{SCRIPT} must be executable")

    def test_digest_deterministic_and_exact_formula(self) -> None:
        p1 = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertTrue(p1.stdout.startswith("CONTRACT_DIGEST "))
        digest1 = p1.stdout.strip().split(" ", 1)[1]

        p2 = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto", "--json")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        data = json.loads(p2.stdout)
        self.assertEqual(data["contract_digest"], digest1)
        self.assertEqual(data["exported_files"], ["proto/order.proto", "proto/user.proto"])
        self.assertEqual(data["exports"], ["proto/*.proto"])

        # Independent manual sha256 verification.
        h = hashlib.sha256()
        for rel in ("proto/order.proto", "proto/user.proto"):
            content = (self.wt / rel).read_bytes()
            h.update(rel.encode() + b"\0" + b"100644" + b"\0" + content + b"\0")
        self.assertEqual(digest1, h.hexdigest())

        # Repeated run produces identical digest.
        p3 = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto")
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertEqual(p3.stdout.strip(), f"CONTRACT_DIGEST {digest1}")

    def test_outside_exports_zero_false_invalidation(self) -> None:
        manifest_path = self.tmp / "manifest.json"
        emit = _run_cli(
            "emit-manifest",
            "--worktree", str(self.wt),
            "--stream", "schema",
            "--project", "proto",
            "--ref", f"main@{self.head}",
            "--export", "proto/*.proto",
            "--out", str(manifest_path),
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(manifest.keys()),
            {"project", "stream", "ref", "worktree", "exports", "exported_files", "contract_digest"},
        )
        # Ensure atomic write left no temp files behind.
        leftovers = [p for p in self.tmp.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])

        # Edit files outside exports (including nested subdir not matched by single-segment *).
        (self.wt / "proto" / "README.md").write_text("# Updated docs\n", encoding="utf-8")
        (self.wt / "README.md").write_text("# Updated root\n", encoding="utf-8")
        (self.wt / "proto" / "v2" / "extra.proto").write_text("message ExtraV2 {}\n", encoding="utf-8")
        (self.wt / "untracked.txt").write_text("unrelated\n", encoding="utf-8")
        # Ignored file inside proto/ must also be excluded.
        (self.wt / "proto" / "temp.ignored").write_text("ignored\n", encoding="utf-8")

        ver = _run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt))
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertIn(manifest["contract_digest"], ver.stdout)

    def test_edit_add_rename_delete_mode_inside_exports_causes_drift(self) -> None:
        manifest_path = self.tmp / "manifest.json"
        emit = _run_cli(
            "emit-manifest",
            "--worktree", str(self.wt),
            "--stream", "schema",
            "--project", "proto",
            "--ref", f"main@{self.head}",
            "--export", "proto/*.proto",
            "--out", str(manifest_path),
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        orig_digest = json.loads(manifest_path.read_text(encoding="utf-8"))["contract_digest"]

        def assert_drifted(label: str) -> None:
            v = _run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt))
            self.assertEqual(v.returncode, 1, f"{label}: expected exit 1, got {v.returncode}: {v.stdout} {v.stderr}")
            self.assertIn(orig_digest, v.stdout)
            self.assertIn("actual=", v.stdout)

            vj = _run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt), "--json")
            self.assertEqual(vj.returncode, 1, f"{label} json: {vj.stdout} {vj.stderr}")
            payload = json.loads(vj.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["status"], "DRIFT")
            self.assertEqual(payload["expected_digest"], orig_digest)
            self.assertNotEqual(payload["actual_digest"], orig_digest)

        # 1. Edit file inside exports.
        user_proto = self.wt / "proto" / "user.proto"
        orig_user = user_proto.read_text(encoding="utf-8")
        user_proto.write_text(orig_user + "message V2 {}\n", encoding="utf-8")
        assert_drifted("edit")
        user_proto.write_text(orig_user, encoding="utf-8")
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt)).returncode, 0)

        # 2. Add new untracked non-ignored file inside exports.
        added = self.wt / "proto" / "billing.proto"
        added.write_text("message Billing {}\n", encoding="utf-8")
        assert_drifted("add")
        added.unlink()
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt)).returncode, 0)

        # 3. Rename file inside exports.
        renamed = self.wt / "proto" / "account.proto"
        user_proto.rename(renamed)
        assert_drifted("rename")
        renamed.rename(user_proto)
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt)).returncode, 0)

        # 4. Change executable bit on exported file.
        orig_mode = os.stat(user_proto).st_mode
        os.chmod(user_proto, orig_mode | stat.S_IXUSR)
        assert_drifted("chmod")
        os.chmod(user_proto, orig_mode)
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt)).returncode, 0)

        # 5. Delete one file inside exports, then delete ALL files inside exports.
        user_proto.unlink()
        assert_drifted("delete_one")
        (self.wt / "proto" / "order.proto").unlink()
        assert_drifted("delete_all")

    def test_glob_semantics_doublestar_and_dir_prefix(self) -> None:
        p_all = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/**", "--json")
        self.assertEqual(p_all.returncode, 0, p_all.stderr)
        files = json.loads(p_all.stdout)["exported_files"]
        self.assertEqual(
            files,
            ["proto/README.md", "proto/order.proto", "proto/user.proto", "proto/v2/extra.proto"],
        )

        # Trailing slash matches directory prefix recursively (same as proto/**).
        p_dir = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/", "--json")
        self.assertEqual(p_dir.returncode, 0, p_dir.stderr)
        self.assertEqual(json.loads(p_dir.stdout)["contract_digest"], json.loads(p_all.stdout)["contract_digest"])

        # Overlapping multiple --export flags deduplicate files.
        p_dup = _run_cli(
            "digest",
            "--worktree", str(self.wt),
            "--export", "proto/*.proto",
            "--export", "**/*.proto",
            "--json",
        )
        self.assertEqual(p_dup.returncode, 0, p_dup.stderr)
        self.assertEqual(
            json.loads(p_dup.stdout)["exported_files"],
            ["proto/order.proto", "proto/user.proto", "proto/v2/extra.proto"],
        )

    def test_rejects_malformed_globs_and_empty_match(self) -> None:
        bad_globs = [
            "../secret.txt",
            "proto/../README.md",
            "..",
            "/etc/passwd",
            "/proto/*.proto",
            "proto/bad\n.proto",
            "proto/bad\t.proto",
            "proto/bad\x7f.proto",
            ".",
            "",
        ]
        for glob in bad_globs:
            with self.subTest(glob=glob):
                p = _run_cli("digest", "--worktree", str(self.wt), "--export", glob)
                self.assertEqual(p.returncode, 2, f"expected exit 2 for {glob!r}, got {p.returncode}")

        # Empty match rejected by default, allowed with --allow-empty.
        p_empty = _run_cli("digest", "--worktree", str(self.wt), "--export", "nonexistent/*.proto")
        self.assertEqual(p_empty.returncode, 2)

        p_allow = _run_cli(
            "digest", "--worktree", str(self.wt), "--export", "nonexistent/*.proto", "--allow-empty", "--json"
        )
        self.assertEqual(p_allow.returncode, 0, p_allow.stderr)
        data = json.loads(p_allow.stdout)
        self.assertEqual(data["exported_files"], [])
        self.assertEqual(data["contract_digest"], hashlib.sha256(b"").hexdigest())

    def test_rejects_escaping_symlinks_and_allows_internal_symlink(self) -> None:
        outside = self.tmp / "outside.proto"
        outside.write_text("secret\n", encoding="utf-8")

        # 1. Leaf symlink escaping worktree root.
        esc_link = self.wt / "proto" / "escape.proto"
        esc_link.symlink_to(outside)
        p = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("escapes worktree root", p.stderr)
        esc_link.unlink()

        # 2. Dangling symlink escaping worktree root.
        dangling = self.wt / "proto" / "dangling.proto"
        dangling.symlink_to(self.tmp / "does-not-exist.proto")
        p2 = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto")
        self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
        dangling.unlink()

        # 3. Internal symlink staying within worktree root is accepted and hashed as 120000.
        internal = self.wt / "proto" / "alias.proto"
        internal.symlink_to("user.proto")
        p3 = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/alias.proto", "--json")
        self.assertEqual(p3.returncode, 0, p3.stderr)
        expected = hashlib.sha256(b"proto/alias.proto\0" + b"120000\0" + b"user.proto\0").hexdigest()
        self.assertEqual(json.loads(p3.stdout)["contract_digest"], expected)
        internal.unlink()

    def test_malformed_manifest_and_worktree_errors(self) -> None:
        # Missing manifest.
        p = _run_cli("verify-manifest", "--manifest", str(self.tmp / "missing.json"), "--worktree", str(self.wt))
        self.assertEqual(p.returncode, 2)

        # Invalid JSON.
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(bad), "--worktree", str(self.wt)).returncode, 2)

        # Missing contract_digest.
        bad.write_text(json.dumps({"exports": ["proto/*.proto"]}), encoding="utf-8")
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(bad), "--worktree", str(self.wt)).returncode, 2)

        # Bad glob inside manifest.
        bad.write_text(
            json.dumps({"exports": ["../oops"], "contract_digest": "0" * 64}),
            encoding="utf-8",
        )
        self.assertEqual(_run_cli("verify-manifest", "--manifest", str(bad), "--worktree", str(self.wt)).returncode, 2)

        # Subdirectory instead of worktree root rejected.
        self.assertEqual(
            _run_cli("digest", "--worktree", str(self.wt / "proto"), "--export", "*.proto").returncode,
            2,
        )

        # Malformed --ref rejected.
        self.assertEqual(
            _run_cli(
                "emit-manifest",
                "--worktree", str(self.wt),
                "--stream", "s1",
                "--project", "p1",
                "--ref", "not-a-bound-ref",
                "--export", "proto/*.proto",
                "--out", str(self.tmp / "out.json"),
            ).returncode,
            2,
        )

    def test_clean_git_env_ignores_polluted_git_vars(self) -> None:
        p = _run_cli(
            "digest",
            "--worktree", str(self.wt),
            "--export", "proto/*.proto",
            env_override={"GIT_DIR": "/nonexistent/git/dir", "GIT_WORK_TREE": "/nonexistent"},
        )
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
