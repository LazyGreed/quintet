#!/usr/bin/env python3
"""End-to-end V2 multi-project federation tests (ADR 0009 Wave C2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/verification/scripts"
V2_WORKSPACE = SCRIPTS / "v2-workspace.py"
V2_GATE = SCRIPTS / "v2-gate.py"
CHECK_GRAPH = SCRIPTS / "check-graph.sh"
CHECK_RECOVERY = SCRIPTS / "check-recovery.py"

sys.path.insert(0, str(ROOT / "runtime"))
from quintet_rt import notify, quota, state  # noqa: E402


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _git(repo: Path, *args: str) -> str:
    proc = _run(["git", "-C", str(repo), *args])
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}:\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout.strip()


def _write_file(base: Path, rel: str, content: str) -> Path:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _init_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Quintet Test")
    _git(root, "config", "user.email", "test@quintet.local")
    for rel, content in files.items():
        _write_file(root, rel, content)
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial")
    return _git(root, "rev-parse", "HEAD")


def _add_worktree(repo: Path, task: str, stream: str, branch: str, base_ref: str = "main") -> Path:
    wt = repo / ".wt" / task / stream
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch, str(wt), base_ref)
    return wt


def _commit_files(wt: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        _write_file(wt, rel, content)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", msg)
    return _git(wt, "rev-parse", "HEAD")


def _format_records(records: list[list[tuple[str, str]]]) -> str:
    return "\n\n".join("\n".join(f"{k}: {v}" for k, v in rec) for rec in records) + "\n"


class V2FederationE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="quintet-v2-fed-")
        self.addCleanup(self.tmpdir.cleanup)
        self.base = Path(os.path.realpath(self.tmpdir.name))

    def test_disconnected_three_repos_workspace_quota_and_notify(self) -> None:
        registry = self.base / "workspaces.json"
        repos = {}
        for pid in ("alpha", "beta", "gamma"):
            repo = self.base / "repos" / pid
            _init_repo(repo, {"README.md": f"# {pid}\n"})
            repos[pid] = repo
            proc = _run([
                sys.executable, "-B", str(V2_WORKSPACE),
                "add", str(repo), "--id", pid, "--registry", str(registry), "--json",
            ])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["project"]["project_id"], pid)

        listed = _run([
            sys.executable, "-B", str(V2_WORKSPACE),
            "list", "--registry", str(registry), "--json",
        ])
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertEqual(
            [p["project_id"] for p in json.loads(listed.stdout)["projects"]],
            ["alpha", "beta", "gamma"],
        )

        # GlobalResourcePool: 0 = unlimited allows all slots across all 3 repos.
        pool = quota.GlobalResourcePool(self.base / "global" / "quota.sqlite3")
        unlimited = quota.QuotaLimits(max_workers=0, max_per_project=0, max_per_account=0)
        acquired_ids = []
        for idx, pid in enumerate(("alpha", "beta", "gamma", "alpha", "beta", "gamma")):
            sid = f"u-{idx}"
            res = pool.acquire(sid, pid, harness="codex", account="acct-1", pid=2000 + idx, limits=unlimited)
            self.assertTrue(res["acquired"], res)
            acquired_ids.append(sid)
        self.assertEqual(pool.status()["active"], 6)
        for sid in acquired_ids:
            self.assertTrue(pool.release(sid))

        # Bounded max_workers=2 caps total concurrent slots across repos.
        bounded = quota.QuotaLimits(max_workers=2)
        self.assertTrue(pool.acquire("b-alpha", "alpha", pid=3001, limits=bounded)["acquired"])
        self.assertTrue(pool.acquire("b-beta", "beta", pid=3002, limits=bounded)["acquired"])
        blocked = pool.acquire("b-gamma", "gamma", pid=3003, limits=bounded)
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "max_workers")
        self.assertEqual(pool.status()["active"], 2)

        self.assertTrue(pool.release("b-alpha"))
        self.assertTrue(pool.acquire("b-gamma", "gamma", pid=3003, limits=bounded)["acquired"])
        self.assertEqual(pool.status()["active"], 2)

        # notify.wait_multi_sessions with timeout=0 across 3 distinct stores.
        entries = []
        servers = []
        for pid in ("alpha", "beta", "gamma"):
            store = state.Store(str(self.base / "state" / pid))
            sid = f"sess-{pid}"
            sock_path, _ = notify.sock_path_for(store, sid)
            store.create(sid, {"status": "running", "notify_sock": sock_path}, f"work {pid}")
            srv = notify.Server(notify.bind_listener(sock_path), sock_path)
            self.addCleanup(srv.close)
            entries.append((store, sid))
            servers.append((store, sid, srv))

        def _finish_sessions() -> None:
            for idx, (st, sid, srv) in enumerate(servers):
                time.sleep(0.02 + idx * 0.01)
                st.update(sid, status="completed")
                srv.notify("d")

        worker = threading.Thread(target=_finish_sessions, daemon=True)
        worker.start()
        done, pending = notify.wait_multi_sessions(entries, timeout=0)
        worker.join(timeout=5.0)
        self.assertEqual(pending, [])
        self.assertEqual(set(done), {(st.root, sid) for st, sid in entries})

    def test_connected_three_repo_contract_propagation_and_invalidation(self) -> None:
        proto = self.base / "proto"
        api = self.base / "api"
        web = self.base / "web"

        proto_base = _init_repo(proto, {
            "proto/user.proto": "message User { string id = 1; }\n",
            "proto/README.md": "proto docs v1\n",
            "src/main.py": "print('proto v1')\n",
        })
        api_base = _init_repo(api, {
            "api/openapi.yaml": "openapi: 3.1.0\ninfo:\n  version: '1.0'\n",
            "src/main.py": "print('api v1')\n",
        })
        web_base = _init_repo(web, {
            "web/app.ts": "export const version = 1;\n",
            "src/main.py": "print('web v1')\n",
        })

        wt_schema = _add_worktree(proto, "t1", "schema", "stream-schema")
        wt_server = _add_worktree(api, "t1", "server", "stream-server")
        wt_ui = _add_worktree(web, "t1", "ui", "stream-ui")

        plan_file = self.base / "plan.txt"
        evidence_file = self.base / "evidence.txt"

        # Preflight across 3 repos with identical relative write path src/main.py -> allowed.
        specs = [
            {
                "id": "schema",
                "project": "proto",
                "repo": str(proto),
                "base": f"main@{proto_base}",
                "worktree": str(wt_schema),
                "write": ["proto/**", "src/main.py"],
                "contract_exports": ["proto/*.proto"],
            },
            {
                "id": "server",
                "project": "api",
                "repo": str(api),
                "base": f"main@{api_base}",
                "worktree": str(wt_server),
                "write": ["api/**", "src/main.py"],
                "contract_depends": ["schema"],
                "contract_exports": ["api/openapi.yaml"],
            },
            {
                "id": "ui",
                "project": "web",
                "repo": str(web),
                "base": f"main@{web_base}",
                "worktree": str(wt_ui),
                "write": ["web/**", "src/main.py"],
                "contract_depends": ["server"],
            },
        ]
        preflight_cmd = [sys.executable, "-B", str(V2_GATE), "preflight", "--plan", str(plan_file)]
        for sp in specs:
            preflight_cmd.extend(["--stream", json.dumps(sp)])
        pf = _run(preflight_cmd)
        self.assertEqual(pf.returncode, 0, pf.stdout + pf.stderr)
        pf_json = json.loads(pf.stdout)
        self.assertTrue(pf_json["ok"])
        self.assertEqual(len(pf_json["streams"]), 3)
        self.assertTrue(plan_file.is_file())

        # Step 1: proto (schema) commits contract + src/main.py and verifies with --export.
        schema_head = _commit_files(wt_schema, {
            "proto/user.proto": "message User { string id = 1; string email = 2; }\n",
            "src/main.py": "print('proto v2')\n",
        }, "schema v2")
        vs_schema = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "schema",
            "--worktree", str(wt_schema),
            "--base", f"main@{proto_base}",
            "--plan", str(plan_file),
            "--project", "proto",
            "--export", "proto/*.proto",
        ])
        self.assertEqual(vs_schema.returncode, 0, vs_schema.stdout + vs_schema.stderr)
        proto_digest = json.loads(vs_schema.stdout)["contract_digest"]
        self.assertEqual(len(proto_digest), 64)

        schema_rec = [
            ("id", "schema"),
            ("project", "proto"),
            ("ref", f"stream-schema@{schema_head}"),
            ("worktree", str(wt_schema)),
            ("status", "PASS"),
            ("verdict_ref", f"stream-schema@{schema_head}"),
            ("verdict_base", proto_base),
            ("contract_digest", proto_digest),
        ]
        evidence_file.write_text(_format_records([schema_rec]), encoding="utf-8")

        ready_server = _run([
            "bash", str(CHECK_GRAPH), "ready",
            "--plan", str(plan_file), "--stream", "server", str(evidence_file),
        ])
        self.assertEqual(ready_server.returncode, 0, ready_server.stdout + ready_server.stderr)

        # Step 2: api (server) commits contract + src/main.py and verifies with --export.
        server_head = _commit_files(wt_server, {
            "api/openapi.yaml": "openapi: 3.1.0\ninfo:\n  version: '2.0'\n",
            "src/main.py": "print('api v2')\n",
        }, "server v2")
        vs_server = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "server",
            "--worktree", str(wt_server),
            "--base", f"main@{api_base}",
            "--plan", str(plan_file),
            "--project", "api",
            "--export", "api/openapi.yaml",
        ])
        self.assertEqual(vs_server.returncode, 0, vs_server.stdout + vs_server.stderr)
        api_digest = json.loads(vs_server.stdout)["contract_digest"]
        self.assertEqual(len(api_digest), 64)

        server_rec = [
            ("id", "server"),
            ("project", "api"),
            ("ref", f"stream-server@{server_head}"),
            ("worktree", str(wt_server)),
            ("status", "PASS"),
            ("verdict_ref", f"stream-server@{server_head}"),
            ("verdict_base", api_base),
            ("contract_digest", api_digest),
            ("verified_contracts", f"schema={proto_digest}"),
        ]
        evidence_file.write_text(_format_records([schema_rec, server_rec]), encoding="utf-8")

        ready_ui = _run([
            "bash", str(CHECK_GRAPH), "ready",
            "--plan", str(plan_file), "--stream", "ui", str(evidence_file),
        ])
        self.assertEqual(ready_ui.returncode, 0, ready_ui.stdout + ready_ui.stderr)

        # Step 3: web (ui) commits app + src/main.py and verifies.
        ui_head = _commit_files(wt_ui, {
            "web/app.ts": "export const version = 2;\n",
            "src/main.py": "print('web v2')\n",
        }, "ui v2")
        vs_ui = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "ui",
            "--worktree", str(wt_ui),
            "--base", f"main@{web_base}",
            "--plan", str(plan_file),
            "--project", "web",
        ])
        self.assertEqual(vs_ui.returncode, 0, vs_ui.stdout + vs_ui.stderr)

        ui_rec = [
            ("id", "ui"),
            ("project", "web"),
            ("ref", f"stream-ui@{ui_head}"),
            ("worktree", str(wt_ui)),
            ("status", "PASS"),
            ("verdict_ref", f"stream-ui@{ui_head}"),
            ("verdict_base", web_base),
            ("verified_contracts", f"server={api_digest}"),
        ]
        evidence_file.write_text(_format_records([schema_rec, server_rec, ui_rec]), encoding="utf-8")

        inv_clean = _run(["bash", str(CHECK_GRAPH), "invalidate", "--plan", str(plan_file), str(evidence_file)])
        self.assertEqual(inv_clean.returncode, 0, inv_clean.stdout + inv_clean.stderr)

        # Editing proto/README.md (outside contract_exports) keeps contract_digest unchanged -> exit 0.
        schema_doc_head = _commit_files(wt_schema, {"proto/README.md": "proto docs v2\n"}, "docs only")
        vs_doc = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "schema",
            "--worktree", str(wt_schema),
            "--base", f"main@{proto_base}",
            "--plan", str(plan_file),
            "--project", "proto",
            "--export", "proto/*.proto",
        ])
        self.assertEqual(vs_doc.returncode, 0, vs_doc.stdout + vs_doc.stderr)
        doc_digest = json.loads(vs_doc.stdout)["contract_digest"]
        self.assertEqual(doc_digest, proto_digest)

        schema_rec_doc = [
            ("id", "schema"),
            ("project", "proto"),
            ("ref", f"stream-schema@{schema_doc_head}"),
            ("worktree", str(wt_schema)),
            ("status", "PASS"),
            ("verdict_ref", f"stream-schema@{schema_doc_head}"),
            ("verdict_base", proto_base),
            ("contract_digest", doc_digest),
        ]
        evidence_file.write_text(_format_records([schema_rec_doc, server_rec, ui_rec]), encoding="utf-8")

        inv_no_false = _run(["bash", str(CHECK_GRAPH), "invalidate", "--plan", str(plan_file), str(evidence_file)])
        self.assertEqual(inv_no_false.returncode, 0, inv_no_false.stdout + inv_no_false.stderr)

        # Editing proto/user.proto (inside contract_exports) changes digest -> exit 1, marks api and web stale transitively.
        schema_v3_head = _commit_files(
            wt_schema,
            {"proto/user.proto": "message User { string id = 1; string email = 2; int32 role = 3; }\n"},
            "contract breaking change",
        )
        vs_v3 = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "schema",
            "--worktree", str(wt_schema),
            "--base", f"main@{proto_base}",
            "--plan", str(plan_file),
            "--project", "proto",
            "--export", "proto/*.proto",
        ])
        self.assertEqual(vs_v3.returncode, 0, vs_v3.stdout + vs_v3.stderr)
        v3_digest = json.loads(vs_v3.stdout)["contract_digest"]
        self.assertNotEqual(v3_digest, proto_digest)

        schema_rec_v3 = [
            ("id", "schema"),
            ("project", "proto"),
            ("ref", f"stream-schema@{schema_v3_head}"),
            ("worktree", str(wt_schema)),
            ("status", "PASS"),
            ("verdict_ref", f"stream-schema@{schema_v3_head}"),
            ("verdict_base", proto_base),
            ("contract_digest", v3_digest),
        ]
        evidence_file.write_text(_format_records([schema_rec_v3, server_rec, ui_rec]), encoding="utf-8")

        inv_stale = _run(["bash", str(CHECK_GRAPH), "invalidate", "--plan", str(plan_file), str(evidence_file)])
        self.assertEqual(inv_stale.returncode, 1, inv_stale.stdout + inv_stale.stderr)
        self.assertIn("stale: server -> schema contract_digest changed", inv_stale.stderr)
        self.assertIn("stale: ui -> server has no current PASS", inv_stale.stderr)

    def test_join_federated_preflight_happy_path_and_saga_compensation(self) -> None:
        proto = self.base / "fed-proto"
        api = self.base / "fed-api"
        web = self.base / "fed-web"

        proto_base = _init_repo(proto, {
            ".gitignore": ".wt/\n",
            "proto/user.proto": "message User { string id = 1; }\n",
        })
        api_base = _init_repo(api, {
            ".gitignore": ".wt/\n",
            "api/openapi.yaml": "openapi: 3.1.0\n",
        })
        web_base = _init_repo(web, {
            ".gitignore": ".wt/\n",
            "web/app.ts": "export const v = 1;\n",
        })

        wt_schema = _add_worktree(proto, "t2", "schema", "stream-schema")
        wt_server = _add_worktree(api, "t2", "server", "stream-server")
        wt_ui = _add_worktree(web, "t2", "ui", "stream-ui")

        schema_head = _commit_files(wt_schema, {"proto/user.proto": "message User { string id = 1; string name = 2; }\n"}, "proto v2")
        server_head = _commit_files(wt_server, {"api/openapi.yaml": "openapi: 3.1.0\ninfo:\n  version: '2.0'\n"}, "api v2")
        ui_head = _commit_files(wt_ui, {"web/app.ts": "export const v = 2;\n"}, "web v2")

        # Create integration branches at each stream head (fast-forwardable above main).
        _git(proto, "branch", "int-proto", schema_head)
        _git(api, "branch", "int-api", server_head)
        _git(web, "branch", "int-web", ui_head)

        plan_file = self.base / "fed-plan.txt"
        evidence_file = self.base / "fed-evidence.txt"

        plan_records = [
            [
                ("id", "schema"),
                ("project", "proto"),
                ("repo", str(proto)),
                ("base", f"main@{proto_base}"),
                ("write", "proto/**"),
                ("contract_exports", "proto/*.proto"),
            ],
            [
                ("id", "server"),
                ("project", "api"),
                ("repo", str(api)),
                ("base", f"main@{api_base}"),
                ("write", "api/**"),
                ("contract_depends", "schema"),
                ("contract_exports", "api/openapi.yaml"),
            ],
            [
                ("id", "ui"),
                ("project", "web"),
                ("repo", str(web)),
                ("base", f"main@{web_base}"),
                ("write", "web/**"),
                ("contract_depends", "server"),
            ],
        ]
        plan_file.write_text(_format_records(plan_records), encoding="utf-8")

        proto_digest = json.loads(_run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "schema", "--worktree", str(wt_schema),
            "--base", f"main@{proto_base}", "--plan", str(plan_file),
            "--project", "proto", "--export", "proto/*.proto",
        ]).stdout)["contract_digest"]
        api_digest = json.loads(_run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "server", "--worktree", str(wt_server),
            "--base", f"main@{api_base}", "--plan", str(plan_file),
            "--project", "api", "--export", "api/openapi.yaml",
        ]).stdout)["contract_digest"]

        evidence_records = [
            [
                ("id", "schema"),
                ("project", "proto"),
                ("ref", f"stream-schema@{schema_head}"),
                ("worktree", str(wt_schema)),
                ("status", "PASS"),
                ("verdict_ref", f"stream-schema@{schema_head}"),
                ("verdict_base", proto_base),
                ("contract_digest", proto_digest),
            ],
            [
                ("id", "server"),
                ("project", "api"),
                ("ref", f"stream-server@{server_head}"),
                ("worktree", str(wt_server)),
                ("status", "PASS"),
                ("verdict_ref", f"stream-server@{server_head}"),
                ("verdict_base", api_base),
                ("contract_digest", api_digest),
                ("verified_contract", f"schema={proto_digest}"),
            ],
            [
                ("id", "ui"),
                ("project", "web"),
                ("ref", f"stream-ui@{ui_head}"),
                ("worktree", str(wt_ui)),
                ("status", "PASS"),
                ("verdict_ref", f"stream-ui@{ui_head}"),
                ("verdict_base", web_base),
                ("verified_contract", f"server={api_digest}"),
            ],
            [
                ("project", "proto"),
                ("status", "PASS"),
                ("integration_ref", f"int-proto@{schema_head}"),
                ("verdict_base", proto_base),
                ("input_ref", f"schema=stream-schema@{schema_head}"),
                ("contract_digest", f"schema={proto_digest}"),
            ],
            [
                ("project", "api"),
                ("status", "PASS"),
                ("integration_ref", f"int-api@{server_head}"),
                ("verdict_base", api_base),
                ("input_ref", f"server=stream-server@{server_head}"),
                ("contract_digest", f"server={api_digest}"),
                ("verified_contract", f"schema={proto_digest}"),
            ],
            [
                ("project", "web"),
                ("status", "PASS"),
                ("integration_ref", f"int-web@{ui_head}"),
                ("verdict_base", web_base),
                ("input_ref", f"ui=stream-ui@{ui_head}"),
                ("verified_contract", f"server={api_digest}"),
            ],
        ]
        evidence_file.write_text(_format_records(evidence_records), encoding="utf-8")

        # 1) Pre-flight fail-closed: advance api target branch tip -> exit 1, proto untouched.
        _commit_files(api, {"api/unplanned.txt": "drift\n"}, "concurrent push on api main")
        fail_proc = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(evidence_file), "--json",
        ])
        self.assertEqual(fail_proc.returncode, 1, fail_proc.stdout + fail_proc.stderr)
        self.assertEqual(_git(proto, "rev-parse", "refs/heads/main"), proto_base)
        self.assertEqual(_git(web, "rev-parse", "refs/heads/main"), web_base)

        # Reset api main back to api_base for happy path.
        _git(api, "reset", "--hard", api_base)

        # 2) Happy path: lands proto -> api -> web in topological order and records all 3 in ledger.
        ledger = self.base / "fed-recovery.sqlite3"
        ok_proc = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(evidence_file),
            "--ledger", str(ledger), "--json",
        ])
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
        ok_data = json.loads(ok_proc.stdout)
        self.assertTrue(ok_data["ok"])
        self.assertEqual(ok_data["order"], ["proto", "api", "web"])
        self.assertEqual([x["project"] for x in ok_data["landed"]], ["proto", "api", "web"])
        self.assertEqual(_git(proto, "rev-parse", "refs/heads/main"), schema_head)
        self.assertEqual(_git(api, "rev-parse", "refs/heads/main"), server_head)
        self.assertEqual(_git(web, "rev-parse", "refs/heads/main"), ui_head)

        plan_proc = _run([sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(ledger), "federation-plan"])
        self.assertEqual(plan_proc.returncode, 0, plan_proc.stdout + plan_proc.stderr)
        fed_plan = json.loads(plan_proc.stdout)
        self.assertEqual([x["project"] for x in fed_plan["landed"]], ["proto", "api", "web"])
        self.assertEqual(fed_plan["failed"], [])
        self.assertEqual(fed_plan["compensation"], [])

        # 3) Saga compensation: proto landed, api failed -> deterministic reverse-order compensation for proto.
        saga_ledger = self.base / "saga-recovery.sqlite3"
        rec_proto = _run([
            sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(saga_ledger),
            "federation-record", "--project", "proto", "--ref", f"main@{schema_head}", "--status", "landed",
        ])
        self.assertEqual(rec_proto.returncode, 0, rec_proto.stdout + rec_proto.stderr)
        rec_api = _run([
            sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(saga_ledger),
            "federation-record", "--project", "api", "--ref", f"main@{server_head}",
            "--status", "failed", "--detail", "non-fast-forward",
        ])
        self.assertEqual(rec_api.returncode, 0, rec_api.stdout + rec_api.stderr)

        comp_proc = _run([sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(saga_ledger), "federation-plan"])
        self.assertEqual(comp_proc.returncode, 0, comp_proc.stdout + comp_proc.stderr)
        comp = json.loads(comp_proc.stdout)
        self.assertEqual([x["project"] for x in comp["landed"]], ["proto"])
        self.assertEqual([x["project"] for x in comp["failed"]], ["api"])
        self.assertEqual(len(comp["compensation"]), 1)
        self.assertEqual(comp["compensation"][0]["order"], 1)
        self.assertEqual(comp["compensation"][0]["action"], "revert")
        self.assertEqual(comp["compensation"][0]["project"], "proto")
        self.assertEqual(comp["compensation"][0]["ref"], f"main@{schema_head}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
