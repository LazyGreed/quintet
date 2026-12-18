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

        # Independent manual sha256 verification (default semantic normalization for .proto).
        h_sem = hashlib.sha256()
        for rel, norm in (
            ("proto/order.proto", b'syntax="proto3";message Order{}'),
            ("proto/user.proto", b'syntax="proto3";message User{}'),
        ):
            h_sem.update(rel.encode() + b"\0" + b"100644" + b"\0" + norm + b"\0")
        self.assertEqual(digest1, h_sem.hexdigest())

        # --raw-bytes hashes exact raw bytes verbatim.
        p_raw = _run_cli("digest", "--worktree", str(self.wt), "--export", "proto/*.proto", "--raw-bytes")
        self.assertEqual(p_raw.returncode, 0, p_raw.stderr)
        raw_digest = p_raw.stdout.strip().split(" ", 1)[1]
        h_raw = hashlib.sha256()
        for rel in ("proto/order.proto", "proto/user.proto"):
            content = (self.wt / rel).read_bytes()
            h_raw.update(rel.encode() + b"\0" + b"100644" + b"\0" + content + b"\0")
        self.assertEqual(raw_digest, h_raw.hexdigest())
        self.assertNotEqual(digest1, raw_digest)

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

    def _digest(self, export_glob: str, *extra: str) -> str:
        p = _run_cli("digest", "--worktree", str(self.wt), "--export", export_glob, *extra)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip().split(" ", 1)[1]

    def test_semantic_python_comments_whitespace_and_code_changes(self) -> None:
        api_dir = self.wt / "api"
        api_dir.mkdir()
        py_file = api_dir / "schema.py"
        py_file.write_text(
            "from typing import List\n\n"
            "URL = 'https://example.com/#frag'\n"
            "def get_users(limit: int = 10) -> List[str]:\n"
            "    return [URL]\n",
            encoding="utf-8",
        )
        base = self._digest("api/*.py")
        base_raw = self._digest("api/*.py", "--raw-bytes")

        # Comments, blank lines, CRLF, indentation/formatting, quote style -> SAME semantic digest.
        py_file.write_bytes(
            b"# Leading header comment\r\n"
            b"from typing import List  # inline comment\r\n"
            b"\r\n\r\n"
            b'URL = "https://example.com/#frag"\r\n'
            b"def get_users(\r\n"
            b"    limit: int = 10,\r\n"
            b") -> List[str]:\r\n"
            b"        # body comment\r\n"
            b"        return [URL]\r\n"
        )
        self.assertEqual(self._digest("api/*.py"), base)
        self.assertNotEqual(self._digest("api/*.py", "--raw-bytes"), base_raw)

        # Changing string literal (including '#'-containing text) -> DIFFERENT digest.
        py_file.write_text(
            "from typing import List\n\n"
            "URL = 'https://example.com/#other'\n"
            "def get_users(limit: int = 10) -> List[str]:\n"
            "    return [URL]\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("api/*.py"), base)

        # Changing type annotation -> DIFFERENT digest.
        py_file.write_text(
            "from typing import List\n\n"
            "URL = 'https://example.com/#frag'\n"
            "def get_users(limit: str = 10) -> List[str]:\n"
            "    return [URL]\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("api/*.py"), base)

    def test_semantic_proto_comments_whitespace_and_string_literals(self) -> None:
        user_proto = self.wt / "proto" / "user.proto"
        user_proto.write_text(
            'syntax = "proto3";\n'
            'message User {\n'
            '  string id = 1;\n'
            '  string url = 2 [default = "https://example.com/a//b/*c*/\\"q\\""];\n'
            "  string note = 3 [default = 'escaped\\' // keep\\\\'];\n"
            '}\n',
            encoding="utf-8",
        )
        manifest_path = self.tmp / "proto-manifest.json"
        emit = _run_cli(
            "emit-manifest",
            "--worktree", str(self.wt),
            "--stream", "schema",
            "--project", "proto",
            "--ref", f"main@{self.head}",
            "--export", "proto/user.proto",
            "--out", str(manifest_path),
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        base = json.loads(manifest_path.read_text(encoding="utf-8"))["contract_digest"]

        # Reformat with // comments, /* */ block comments, and extra whitespace -> SAME digest & PASS.
        user_proto.write_text(
            '// File header comment\n'
            'syntax="proto3";\n\n'
            '/* Multi-line\n'
            '   block comment */\n'
            'message   User{string id=1;/*inline*/\n'
            '  string   url = 2 [ default = "https://example.com/a//b/*c*/\\"q\\"" ] ; // trailing\n'
            "  string note=3[default='escaped\\' // keep\\\\'];\n"
            '}\n',
            encoding="utf-8",
        )
        self.assertEqual(self._digest("proto/user.proto"), base)
        ver = _run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt))
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)

        # Changing text after // INSIDE a string literal -> DIFFERENT digest (not treated as comment!).
        user_proto.write_text(
            'syntax = "proto3";\n'
            'message User {\n'
            '  string id = 1;\n'
            '  string url = 2 [default = "https://example.com/a//CHANGED/*c*/\\"q\\""];\n'
            "  string note = 3 [default = 'escaped\\' // keep\\\\'];\n"
            '}\n',
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("proto/user.proto"), base)

        # Changing a field number -> DIFFERENT digest.
        user_proto.write_text(
            'syntax = "proto3";\n'
            'message User {\n'
            '  string id = 9;\n'
            '  string url = 2 [default = "https://example.com/a//b/*c*/\\"q\\""];\n'
            "  string note = 3 [default = 'escaped\\' // keep\\\\'];\n"
            '}\n',
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("proto/user.proto"), base)

    def test_semantic_dts_comments_whitespace_and_template_literals(self) -> None:
        types_dir = self.wt / "types"
        types_dir.mkdir()
        dts = types_dir / "api.d.ts"
        dts.write_text(
            "export interface User {\n"
            "  readonly id: string;\n"
            "  endpoint: `https://api.example.com/${string}`;\n"
            "  tag: 'alpha // beta';\n"
            '  esc: `raw \\` // keep`;\n'
            "}\n",
            encoding="utf-8",
        )
        base = self._digest("types/*.d.ts")

        # JSDoc, line comments, spacing, line breaks -> SAME semantic digest.
        dts.write_text(
            "/**\n * Public User contract.\n */\n"
            "export interface User{\n"
            "  // identifier\n"
            "  readonly   id : string ; /* trailing */\n"
            "  endpoint:`https://api.example.com/${string}`;\n"
            "  tag : 'alpha // beta' ;\n"
            '  esc:`raw \\` // keep`;\n'
            "}\n",
            encoding="utf-8",
        )
        self.assertEqual(self._digest("types/*.d.ts"), base)

        # Changing // inside backtick template literal -> DIFFERENT digest.
        dts.write_text(
            "export interface User {\n"
            "  readonly id: string;\n"
            "  endpoint: `https://api.example.com/${string}`;\n"
            "  tag: 'alpha // beta';\n"
            '  esc: `raw \\` // CHANGED`;\n'
            "}\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("types/*.d.ts"), base)

        # Changing type signature (removing readonly) -> DIFFERENT digest.
        dts.write_text(
            "export interface User {\n"
            "  id: string;\n"
            "  endpoint: `https://api.example.com/${string}`;\n"
            "  tag: 'alpha // beta';\n"
            '  esc: `raw \\` // keep`;\n'
            "}\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("types/*.d.ts"), base)

    def test_semantic_fallback_on_invalid_syntax_unterminated_and_other_extensions(self) -> None:
        misc = self.wt / "misc"
        misc.mkdir()

        # 1. Invalid Python syntax falls back cleanly to raw bytes.
        bad_py = misc / "broken.py"
        raw_bad_py = b"def broken(:\n    # comment\n    pass\n"
        bad_py.write_bytes(raw_bad_py)
        expected_bad_py = hashlib.sha256(b"misc/broken.py\0" + b"100644\0" + raw_bad_py + b"\0").hexdigest()
        self.assertEqual(self._digest("misc/broken.py"), expected_bad_py)

        # 2. Invalid UTF-8 bytes in .py and .proto fall back cleanly to raw bytes.
        bin_py = misc / "invalid_utf8.py"
        raw_bin = b"\xff\xfe\x00\x01binary"
        bin_py.write_bytes(raw_bin)
        expected_bin_py = hashlib.sha256(b"misc/invalid_utf8.py\0" + b"100644\0" + raw_bin + b"\0").hexdigest()
        self.assertEqual(self._digest("misc/invalid_utf8.py"), expected_bin_py)

        # 3. Unterminated string and unterminated block comment in .proto / .d.ts fall back to raw bytes.
        unterm_proto = misc / "unterm.proto"
        raw_unterm_proto = b'message Broken { /* unterminated comment\n'
        unterm_proto.write_bytes(raw_unterm_proto)
        expected_unterm_proto = hashlib.sha256(
            b"misc/unterm.proto\0" + b"100644\0" + raw_unterm_proto + b"\0"
        ).hexdigest()
        self.assertEqual(self._digest("misc/unterm.proto"), expected_unterm_proto)

        unterm_dts = misc / "unterm.d.ts"
        raw_unterm_dts = b"export type X = 'unterminated\n"
        unterm_dts.write_bytes(raw_unterm_dts)
        expected_unterm_dts = hashlib.sha256(
            b"misc/unterm.d.ts\0" + b"100644\0" + raw_unterm_dts + b"\0"
        ).hexdigest()
        self.assertEqual(self._digest("misc/unterm.d.ts"), expected_unterm_dts)

        # 4. Non-semantic extensions (.txt, .ts, .bin) hash raw bytes as before.
        plain_ts = misc / "impl.ts"
        plain_ts.write_text("export const x = 1;\n", encoding="utf-8")
        ts_base = self._digest("misc/impl.ts")
        plain_ts.write_text("// comment\nexport const x = 1;\n", encoding="utf-8")
        self.assertNotEqual(self._digest("misc/impl.ts"), ts_base)

        raw_blob = misc / "data.bin"
        blob_bytes = b"\x00\x01\x02\x03//not a comment"
        raw_blob.write_bytes(blob_bytes)
        expected_blob = hashlib.sha256(b"misc/data.bin\0" + b"100644\0" + blob_bytes + b"\0").hexdigest()
        self.assertEqual(self._digest("misc/data.bin"), expected_blob)

    def test_manifest_raw_bytes_mode_roundtrip(self) -> None:
        manifest_path = self.tmp / "raw-manifest.json"
        emit = _run_cli(
            "emit-manifest",
            "--worktree", str(self.wt),
            "--stream", "schema",
            "--project", "proto",
            "--ref", f"main@{self.head}",
            "--export", "proto/user.proto",
            "--raw-bytes",
            "--out", str(manifest_path),
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("hash_mode"), "raw")

        # Comment-only edit in raw-bytes manifest MUST cause DRIFT even without passing --raw-bytes to verify.
        user_proto = self.wt / "proto" / "user.proto"
        user_proto.write_text("// comment\n" + user_proto.read_text(encoding="utf-8"), encoding="utf-8")
        ver = _run_cli("verify-manifest", "--manifest", str(manifest_path), "--worktree", str(self.wt))
        self.assertEqual(ver.returncode, 1, ver.stdout + ver.stderr)


    def test_semantic_dts_preserves_triple_slash_directives(self) -> None:
        dts_dir = self.wt / "types"
        dts_dir.mkdir(parents=True, exist_ok=True)
        dts = dts_dir / "env.d.ts"
        dts.write_text(
            '/// <reference types="node" />\n'
            '/// <amd-module name="env" />\n'
            "// ordinary comment\n"
            "export interface Env { name: string; }\n",
            encoding="utf-8",
        )
        base_digest = self._digest("types/env.d.ts")

        # Editing ordinary comment must NOT change digest.
        dts.write_text(
            '/// <reference types="node" />\n'
            '/// <amd-module name="env" />\n'
            "// completely different ordinary comment\n"
            "export interface Env {\n  name: string;\n}\n",
            encoding="utf-8",
        )
        self.assertEqual(self._digest("types/env.d.ts"), base_digest)

        # Changing a triple-slash reference directive MUST change digest.
        dts.write_text(
            '/// <reference types="vite/client" />\n'
            '/// <amd-module name="env" />\n'
            "export interface Env { name: string; }\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("types/env.d.ts"), base_digest)

        # Removing the amd-module directive MUST also change digest.
        dts.write_text(
            '/// <reference types="node" />\n'
            "export interface Env { name: string; }\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("types/env.d.ts"), base_digest)

    def test_semantic_python_preserves_type_comments(self) -> None:
        py_dir = self.wt / "py"
        py_dir.mkdir(parents=True, exist_ok=True)
        pyf = py_dir / "typed.py"
        pyf.write_text(
            "# regular header comment\n"
            "def f(x):\n"
            "    # type: (int) -> int\n"
            "    return x + 1  # type: ignore[operator]\n",
            encoding="utf-8",
        )
        base_digest = self._digest("py/typed.py")

        # Adding blank lines and changing regular comments must NOT cause drift.
        pyf.write_text(
            "# different header comment\n\n\n"
            "def f(x):\n"
            "    # type: (int) -> int\n"
            "    # another normal comment\n"
            "    return x + 1  # type: ignore[operator]\n",
            encoding="utf-8",
        )
        self.assertEqual(self._digest("py/typed.py"), base_digest)

        # Changing # type: ignore MUST change digest.
        pyf.write_text(
            "def f(x):\n"
            "    # type: (int) -> int\n"
            "    return x + 1\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("py/typed.py"), base_digest)

        # Changing # type: signature comment MUST change digest.
        pyf.write_text(
            "def f(x):\n"
            "    # type: (str) -> str\n"
            "    return x + 1  # type: ignore[operator]\n",
            encoding="utf-8",
        )
        self.assertNotEqual(self._digest("py/typed.py"), base_digest)

    def test_semantic_punctuation_separation_prevents_token_merging(self) -> None:
        dts_dir = self.wt / "types"
        dts_dir.mkdir(parents=True, exist_ok=True)
        dts = dts_dir / "ops.d.ts"

        # Non-mergeable formatting around braces/semicolons stays identical.
        dts.write_text("export type A = { x: number; };\n", encoding="utf-8")
        d_brace_1 = self._digest("types/ops.d.ts")
        dts.write_text("export type A = {\n  x: number;\n};\n", encoding="utf-8")
        self.assertEqual(self._digest("types/ops.d.ts"), d_brace_1)

        # Separated `-` and `-` must NOT collapse into `--`.
        dts.write_text("export type T = a -\n- b;\n", encoding="utf-8")
        d_sep_minus = self._digest("types/ops.d.ts")
        dts.write_text("export type T = a -- b;\n", encoding="utf-8")
        d_merged_minus = self._digest("types/ops.d.ts")
        self.assertNotEqual(d_sep_minus, d_merged_minus)

        # Separated `+` and `+` must NOT collapse into `++`.
        dts.write_text("export type T = a +\n+ b;\n", encoding="utf-8")
        d_sep_plus = self._digest("types/ops.d.ts")
        dts.write_text("export type T = a ++ b;\n", encoding="utf-8")
        d_merged_plus = self._digest("types/ops.d.ts")
        self.assertNotEqual(d_sep_plus, d_merged_plus)

if __name__ == "__main__":
    unittest.main()
