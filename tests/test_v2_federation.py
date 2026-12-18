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
                ("verified_contracts", f"schema={proto_digest}"),
            ],
            [
                ("id", "ui"),
                ("project", "web"),
                ("ref", f"stream-ui@{ui_head}"),
                ("worktree", str(wt_ui)),
                ("status", "PASS"),
                ("verdict_ref", f"stream-ui@{ui_head}"),
                ("verdict_base", web_base),
                ("verified_contracts", f"server={api_digest}"),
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
                ("verified_contracts", f"schema={proto_digest}"),
            ],
            [
                ("project", "web"),
                ("status", "PASS"),
                ("integration_ref", f"int-web@{ui_head}"),
                ("verdict_base", web_base),
                ("input_ref", f"ui=stream-ui@{ui_head}"),
                ("verified_contracts", f"server={api_digest}"),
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
            "federation-record", "--project", "proto", "--ref", f"main@{schema_head}",
            "--status", "landed", "--base-sha", proto_base,
        ])
        self.assertEqual(rec_proto.returncode, 0, rec_proto.stdout + rec_proto.stderr)
        rec_api = _run([
            sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(saga_ledger),
            "federation-record", "--project", "api", "--ref", f"main@{server_head}",
            "--status", "failed", "--detail", "non-fast-forward", "--base-sha", api_base,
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
        self.assertEqual(comp["compensation"][0]["base"], proto_base)

    def test_v2_gate_regression_fixes(self) -> None:
        import importlib.util
        import sqlite3

        spec = importlib.util.spec_from_file_location("v2_gate_mod", V2_GATE)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 1. Dotted stream IDs match STREAM_VERDICT_RE.
        line = (
            "STREAM api.v2; VERDICT PASS; "
            "REF stream/api@1234567abcdef; BASE fedcba9876543; VERIFIED_AGAINST none"
        )
        m = mod.STREAM_VERDICT_RE.search(line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "api.v2")

        # 2. _comp_overlap / globs_overlap handle wildcard segments precisely.
        self.assertFalse(mod.globs_overlap("src/*.ts", "src/*.py"))
        self.assertFalse(mod.globs_overlap("a*b", "a*c"))
        self.assertTrue(mod.globs_overlap("src/foo.*", "src/*.py"))
        self.assertTrue(mod.globs_overlap("a*b", "ab*"))
        self.assertFalse(mod.globs_overlap("src/[ab].py", "src/[cd].py"))
        # Brackets are literal (not fnmatch character classes) to match check-graph.sh / check-ownership.sh.
        self.assertFalse(mod.globs_overlap("src/[a-c].py", "src/[c-e].py"))
        self.assertFalse(mod.globs_overlap("src/[ab].py", "src/a.py"))
        self.assertTrue(mod.globs_overlap("src/[id]/*.tsx", "src/[id]/page.tsx"))

        # 3. _parse_federated_evidence reads plural verified_contracts and falls back to singular.
        ev_file = self.base / "ev-contracts.txt"
        d1 = "1" * 64
        d2 = "2" * 64
        ev_file.write_text(
            _format_records([
                [
                    ("id", "down"),
                    ("project", "api"),
                    ("verified_contracts", f"up={d1}"),
                ],
                [
                    ("id", "legacy"),
                    ("project", "web"),
                    ("verified_contract", f"up={d2}"),
                ],
            ]),
            encoding="utf-8",
        )
        s_ev, _ = mod._parse_federated_evidence(ev_file, {"api": {}, "web": {}}, {
            "down": {"project": "api"},
            "legacy": {"project": "web"},
        })
        self.assertEqual(s_ev["down"]["verified_contracts"], [f"up={d1}"])
        self.assertEqual(s_ev["legacy"]["verified_contracts"], [f"up={d2}"])

        # 4. record-verdict --combined does not emit contract_digest onto combined record.
        comb_ev = self.base / "comb-ev.txt"
        rc_proc = _run([
            sys.executable, "-B", str(V2_GATE), "record-verdict",
            "--evidence", str(comb_ev),
            "--combined",
            "--project", "api",
            "--contract-digest", d1,
            "--verdict-text", (
                "JOIN; VERDICT PASS; INTEGRATION_REF int-api@1234567; "
                "BASE 89abcdef0123; INPUT_REFS s1=branch-1@1234567"
            ),
        ])
        self.assertEqual(rc_proc.returncode, 0, rc_proc.stdout + rc_proc.stderr)
        self.assertNotIn("contract_digest", comb_ev.read_text(encoding="utf-8"))
        self.assertNotIn("contract_digest", json.loads(rc_proc.stdout))

        # 5. check-recovery.py migrates legacy DB without base_sha cleanly.
        legacy_db = self.base / "legacy-fed.sqlite3"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("""CREATE TABLE federation_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                ref TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            conn.execute(
                "INSERT INTO federation_events (project, ref, status, detail) VALUES (?, ?, ?, ?)",
                ("proto", "main@1111111", "landed", "old"),
            )
            conn.commit()
        old_plan = _run([sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(legacy_db), "federation-plan"])
        self.assertEqual(old_plan.returncode, 0, old_plan.stdout + old_plan.stderr)
        rec_new = _run([
            sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(legacy_db),
            "federation-record", "--project", "api", "--ref", "main@2222222",
            "--status", "failed", "--base-sha", "0" * 40,
        ])
        self.assertEqual(rec_new.returncode, 0, rec_new.stdout + rec_new.stderr)
        migrated = json.loads(
            _run([sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(legacy_db), "federation-plan"]).stdout
        )
        self.assertEqual(migrated["compensation"][0]["base"], None)

    def test_stale_contract_bypass_rejected(self) -> None:
        proto = self.base / "sc-proto"
        api = self.base / "sc-api"
        proto_base = _init_repo(proto, {".gitignore": ".wt/\n", "proto/user.proto": "message U { string id = 1; }\n"})
        api_base = _init_repo(api, {".gitignore": ".wt/\n", "api/svc.py": "x = 1\n"})
        wt_up = _add_worktree(proto, "sc", "up", "stream-up")
        wt_down = _add_worktree(api, "sc", "down", "stream-down")
        up_head = _commit_files(wt_up, {"proto/user.proto": "message U { string id = 1; int32 v = 2; }\n"}, "up v2")
        down_head = _commit_files(wt_down, {"api/svc.py": "x = 2\n"}, "down v2")
        _git(proto, "branch", "int-proto", up_head)
        _git(api, "branch", "int-api", down_head)

        plan_file = self.base / "sc-plan.txt"
        ev_file = self.base / "sc-ev.txt"
        plan_file.write_text(_format_records([
            [
                ("id", "up"), ("project", "proto"), ("repo", str(proto)),
                ("base", f"main@{proto_base}"), ("write", "proto/**"),
                ("contract_exports", "proto/*.proto"),
            ],
            [
                ("id", "down"), ("project", "api"), ("repo", str(api)),
                ("base", f"main@{api_base}"), ("write", "api/**"),
                ("contract_depends", "up"),
            ],
        ]), encoding="utf-8")
        up_digest = json.loads(_run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--stream", "up", "--worktree", str(wt_up),
            "--base", f"main@{proto_base}", "--plan", str(plan_file),
            "--project", "proto", "--export", "proto/*.proto",
        ]).stdout)["contract_digest"]

        # Omit verified_contracts on downstream -> both check-graph.sh and join-federated MUST fail.
        ev_file.write_text(_format_records([
            [
                ("id", "up"), ("project", "proto"), ("ref", f"stream-up@{up_head}"),
                ("worktree", str(wt_up)), ("status", "PASS"),
                ("verdict_ref", f"stream-up@{up_head}"), ("verdict_base", proto_base),
                ("contract_digest", up_digest),
            ],
            [
                ("id", "down"), ("project", "api"), ("ref", f"stream-down@{down_head}"),
                ("worktree", str(wt_down)), ("status", "PASS"),
                ("verdict_ref", f"stream-down@{down_head}"), ("verdict_base", api_base),
            ],
            [
                ("project", "proto"), ("status", "PASS"),
                ("integration_ref", f"int-proto@{up_head}"),
                ("verdict_base", proto_base), ("input_ref", f"up=stream-up@{up_head}"),
            ],
            [
                ("project", "api"), ("status", "PASS"),
                ("integration_ref", f"int-api@{down_head}"),
                ("verdict_base", api_base), ("input_ref", f"down=stream-down@{down_head}"),
            ],
        ]), encoding="utf-8")

        cg = _run(["bash", str(CHECK_GRAPH), "invalidate", "--plan", str(plan_file), str(ev_file)])
        self.assertEqual(cg.returncode, 1, cg.stdout + cg.stderr)
        self.assertIn("missing verified_contracts", cg.stderr)

        jf = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(ev_file), "--json",
        ])
        self.assertEqual(jf.returncode, 1, jf.stdout + jf.stderr)
        self.assertIn("missing verified_contracts", jf.stderr)

        # Duplicate combined evidence for SAME project -> check-graph.sh exits 2.
        dup_ev = self.base / "sc-dup.txt"
        dup_ev.write_text(_format_records([
            [
                ("project", "proto"), ("status", "PASS"),
                ("integration_ref", f"int-proto@{up_head}"),
                ("verdict_base", proto_base), ("input_ref", f"up=stream-up@{up_head}"),
            ],
            [
                ("project", "proto"), ("status", "PASS"),
                ("integration_ref", f"int-proto@{up_head}"),
                ("verdict_base", proto_base), ("input_ref", f"up=stream-up@{up_head}"),
            ],
        ]), encoding="utf-8")
        cg_dup = _run(["bash", str(CHECK_GRAPH), "invalidate", "--plan", str(plan_file), str(dup_ev)])
        self.assertEqual(cg_dup.returncode, 2, cg_dup.stdout + cg_dup.stderr)
        self.assertIn("duplicate combined evidence for project proto", cg_dup.stderr)

    def test_join_federated_ref_and_worktree_safety(self) -> None:
        repo = self.base / "jf-safe"
        base_sha = _init_repo(repo, {".gitignore": ".wt/\n", "a.txt": "1\n"})
        wt = _add_worktree(repo, "jf", "s1", "stream-s1")
        head_sha = _commit_files(wt, {"a.txt": "2\n"}, "v2")
        plan_file = self.base / "jf-plan.txt"
        plan_file.write_text(_format_records([
            [
                ("id", "s1"), ("project", "solo"), ("repo", str(repo)),
                ("base", f"main@{base_sha}"), ("write", "a.txt"),
            ],
        ]), encoding="utf-8")

        # 1) Missing integration branch ref -> fail closed.
        ev_missing = self.base / "jf-missing.txt"
        ev_missing.write_text(_format_records([
            [
                ("project", "solo"), ("status", "PASS"),
                ("integration_ref", f"does-not-exist@{head_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{head_sha}"),
            ],
        ]), encoding="utf-8")
        p_miss = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(ev_missing), "--json",
        ])
        self.assertEqual(p_miss.returncode, 1, p_miss.stdout + p_miss.stderr)
        self.assertIn("does not exist", p_miss.stderr)

        # 2) integration_ref branch == target branch -> fail closed.
        ev_same = self.base / "jf-same.txt"
        ev_same.write_text(_format_records([
            [
                ("project", "solo"), ("status", "PASS"),
                ("integration_ref", f"main@{base_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{head_sha}"),
            ],
        ]), encoding="utf-8")
        p_same = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(ev_same), "--json",
        ])
        self.assertEqual(p_same.returncode, 1, p_same.stdout + p_same.stderr)
        self.assertIn("must differ from target branch", p_same.stderr)

        # 3) target_branch checked out in another linked worktree -> fail closed.
        _git(repo, "branch", "int-solo", head_sha)
        _git(repo, "checkout", "--detach", base_sha)
        _git(repo, "worktree", "add", str(repo / ".wt" / "jf" / "target"), "main")
        ev_linked = self.base / "jf-linked.txt"
        ev_linked.write_text(_format_records([
            [
                ("project", "solo"), ("status", "PASS"),
                ("integration_ref", f"int-solo@{head_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{head_sha}"),
            ],
        ]), encoding="utf-8")
        p_linked = _run([
            sys.executable, "-B", str(V2_GATE), "join-federated",
            "--plan", str(plan_file), "--evidence", str(ev_linked), "--json",
        ])
        self.assertEqual(p_linked.returncode, 1, p_linked.stdout + p_linked.stderr)
        self.assertIn("checked out in linked worktree", p_linked.stderr)


    def test_invalidate_stream_and_live_contract_digest_fallback(self) -> None:
        """P0: verify tempfile import works in _invalidate_stream and _live_contract_digest fallback."""
        repo = self.base / "inv-repo"
        base_sha = _init_repo(repo, {
            "proto/api.proto": 'syntax = "proto3";\nmessage Ping { string id = 1; }\n',
            "src/app.py": "x = 1\n",
        })
        wt = self.base / "wt-inv-s1"
        _git(repo, "worktree", "add", "-b", "stream-s1", str(wt), "main")
        s1_sha = _commit_files(wt, {
            "proto/api.proto": 'syntax = "proto3";\nmessage Ping { string id = 1; int32 v = 2; }\n',
        }, "bump proto")
        wt2 = self.base / "wt-inv-s2"
        _git(repo, "worktree", "add", "-b", "stream-s2", str(wt2), "main")
        s2_sha = _commit_files(wt2, {"src/app.py": "x = 2\n"}, "s2 edit")

        # 1) verify-stream --invalidate exercises _invalidate_stream (tempfile.NamedTemporaryFile).
        plan_file = self.base / "inv-plan.txt"
        plan_file.write_text(_format_records([
            [("id", "s1"), ("write", "proto/**")],
            [("id", "s2"), ("write", "src/**"), ("depends", "s1")],
        ]), encoding="utf-8")
        ev_file = self.base / "inv-ev.txt"
        ev_file.write_text(_format_records([
            [("id", "s1"), ("status", "PASS"), ("ref", f"stream-s1@{s1_sha}"), ("verdict_ref", f"stream-s1@{s1_sha}"), ("verdict_base", base_sha), ("worktree", str(wt))],
            [("id", "s2"), ("status", "PASS"), ("ref", f"stream-s2@{s2_sha}"), ("verdict_ref", f"stream-s2@{s2_sha}"), ("verdict_base", base_sha), ("worktree", str(wt2)), ("verified_against", f"s1=stream-s1@{base_sha}")],
        ]), encoding="utf-8")
        p_inv = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--worktree", str(wt),
            "--stream", "s1",
            "--project", "inv",
            "--base", f"main@{base_sha}",
            "--write", "proto/**",
            "--plan", str(plan_file),
            "--evidence", str(ev_file),
            "--invalidate",
        ])
        self.assertEqual(p_inv.returncode, 0, p_inv.stdout + p_inv.stderr)
        out_inv = json.loads(p_inv.stdout)
        self.assertTrue(out_inv["ok"])
        self.assertEqual(out_inv.get("invalidate"), "GRAPH INVALIDATE PASS")

        # 2) _live_contract_digest fallback (no stream worktree and no integration_worktree -> detached temp worktree).
        import importlib.util
        spec = importlib.util.spec_from_file_location("v2_gate_mod_fb", str(V2_GATE))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        digest_fb = mod._live_contract_digest(
            "s1",
            "inv",
            ["proto/api.proto"],
            {"inv": {"repo": str(repo)}},
            {"s1": {"ref": f"stream-s1@{s1_sha}"}},
            {"inv": {"integration_ref": f"stream-s1@{s1_sha}"}},
        )
        self.assertEqual(len(digest_fb), 64)
        digest_direct = mod._compute_contract_digest(wt, ["proto/api.proto"])
        self.assertEqual(digest_fb, digest_direct)

    def test_join_federated_phase1_enforcement(self) -> None:
        """P0: join-federated must enforce Phase 1 stream verification & ownership before fast-forward."""
        repo = self.base / "p1-repo"
        base_sha = _init_repo(repo, {"src/a.py": "a = 1\n", "src/secret.py": "s = 1\n"})
        wt_s1 = self.base / "wt-p1-s1"
        _git(repo, "worktree", "add", "-b", "stream-s1", str(wt_s1), "main")
        s1_sha = _commit_files(wt_s1, {"src/a.py": "a = 2\n"}, "legit s1")

        # Integration branch with s1 merged cleanly.
        _git(repo, "branch", "int-p1", s1_sha)

        plan_file = self.base / "p1-plan.txt"
        plan_file.write_text(_format_records([
            [("project", "p1"), ("repo", str(repo)), ("base", f"main@{base_sha}"), ("target_branch", "main")],
            [("id", "s1"), ("project", "p1"), ("write", "src/a.py")],
        ]), encoding="utf-8")

        def run_join(ev_records: list[list[tuple[str, str]]]) -> subprocess.CompletedProcess[str]:
            ev_path = self.base / f"p1-ev-{time.time_ns()}.txt"
            ev_path.write_text(_format_records(ev_records), encoding="utf-8")
            return _run([
                sys.executable, "-B", str(V2_GATE), "join-federated",
                "--plan", str(plan_file), "--evidence", str(ev_path), "--json",
            ])

        # (a) Forged JOIN PASS with missing stream evidence -> REJECTED.
        p_missing = run_join([
            [
                ("project", "p1"), ("status", "PASS"),
                ("integration_ref", f"int-p1@{s1_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{s1_sha}"),
            ],
        ])
        self.assertEqual(p_missing.returncode, 1, p_missing.stdout + p_missing.stderr)
        self.assertIn("missing stream evidence", p_missing.stderr)
        self.assertEqual(_git(repo, "rev-parse", "main"), base_sha)

        # (b) Stream status FAIL -> REJECTED.
        p_fail = run_join([
            [
                ("id", "s1"), ("project", "p1"), ("status", "FAIL"),
                ("ref", f"stream-s1@{s1_sha}"), ("verdict_ref", f"stream-s1@{s1_sha}"),
                ("verdict_base", base_sha), ("worktree", str(wt_s1)),
            ],
            [
                ("project", "p1"), ("status", "PASS"),
                ("integration_ref", f"int-p1@{s1_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{s1_sha}"),
            ],
        ])
        self.assertEqual(p_fail.returncode, 1, p_fail.stdout + p_fail.stderr)
        self.assertIn("requires PASS", p_fail.stderr)
        self.assertEqual(_git(repo, "rev-parse", "main"), base_sha)

        # (c) Stream modifies unowned file src/secret.py -> REJECTED.
        wt_bad = self.base / "wt-p1-bad"
        _git(repo, "worktree", "add", "-b", "stream-s1-bad", str(wt_bad), "main")
        bad_sha = _commit_files(wt_bad, {"src/a.py": "a = 3\n", "src/secret.py": "hacked\n"}, "unowned edit")
        _git(repo, "branch", "int-bad", bad_sha)
        p_unowned_stream = run_join([
            [
                ("id", "s1"), ("project", "p1"), ("status", "PASS"),
                ("ref", f"stream-s1-bad@{bad_sha}"), ("verdict_ref", f"stream-s1-bad@{bad_sha}"),
                ("verdict_base", base_sha), ("worktree", str(wt_bad)),
            ],
            [
                ("project", "p1"), ("status", "PASS"),
                ("integration_ref", f"int-bad@{bad_sha}"),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1-bad@{bad_sha}"),
            ],
        ])
        self.assertEqual(p_unowned_stream.returncode, 1, p_unowned_stream.stdout + p_unowned_stream.stderr)
        self.assertIn("ownership check failed", p_unowned_stream.stderr)
        self.assertEqual(_git(repo, "rev-parse", "main"), base_sha)

        # (d) Integration commit introduces unowned file not in s1 -> REJECTED.
        wt_int = self.base / "wt-p1-int-extra"
        _git(repo, "worktree", "add", "-b", "int-extra", str(wt_int), s1_sha)
        int_extra_sha = _commit_files(wt_int, {"src/secret.py": "sneaky\n"}, "sneaky int edit")
        p_unowned_int = run_join([
            [
                ("id", "s1"), ("project", "p1"), ("status", "PASS"),
                ("ref", f"stream-s1@{s1_sha}"), ("verdict_ref", f"stream-s1@{s1_sha}"),
                ("verdict_base", base_sha), ("worktree", str(wt_s1)),
            ],
            [
                ("project", "p1"), ("status", "PASS"),
                ("integration_ref", f"int-extra@{int_extra_sha}"),
                ("integration_worktree", str(wt_int)),
                ("verdict_base", base_sha), ("input_ref", f"s1=stream-s1@{s1_sha}"),
            ],
        ])
        self.assertEqual(p_unowned_int.returncode, 1, p_unowned_int.stdout + p_unowned_int.stderr)
        self.assertIn("touches paths outside planned ownership", p_unowned_int.stderr)
        self.assertEqual(_git(repo, "rev-parse", "main"), base_sha)

    def test_raw_bytes_forwarding_and_check_graph_schema(self) -> None:
        """P1: --raw-bytes / hash_mode: raw forwarding and check-graph.sh schema acceptance."""
        repo = self.base / "raw-repo"
        base_sha = _init_repo(repo, {
            "proto/msg.proto": 'syntax = "proto3";\nmessage M { string a = 1; }\n',
            "src/use.py": "x = 1\n",
        })
        wt_up = self.base / "wt-raw-up"
        _git(repo, "worktree", "add", "-b", "stream-up", str(wt_up), "main")
        _commit_files(wt_up, {
            "proto/msg.proto": 'syntax = "proto3";\nmessage M { string a = 1; string b = 2; }\n',
        }, "up v1")

        # Compute raw digest at up v1 via v2-gate verify-stream --raw-bytes.
        v_raw = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--worktree", str(wt_up), "--stream", "up", "--project", "raw",
            "--base", base_sha, "--write", "proto/**", "--export", "proto/msg.proto",
            "--raw-bytes",
        ])
        self.assertEqual(v_raw.returncode, 0, v_raw.stdout + v_raw.stderr)
        raw_digest_1 = json.loads(v_raw.stdout)["contract_digest"]

        # Comment-only edit on proto/msg.proto.
        up_sha_2 = _commit_files(wt_up, {
            "proto/msg.proto": '// raw comment\nsyntax = "proto3";\nmessage M { string a = 1; string b = 2; }\n',
        }, "up comment only")

        wt_down = self.base / "wt-raw-down"
        _git(repo, "worktree", "add", "-b", "stream-down", str(wt_down), "main")
        down_sha = _commit_files(wt_down, {"src/use.py": "x = 2\n"}, "down impl")

        wt_int = self.base / "wt-raw-int"
        _git(repo, "worktree", "add", "-b", "int-raw", str(wt_int), up_sha_2)
        _git(wt_int, "merge", "--no-edit", down_sha)
        int_sha = _git(wt_int, "rev-parse", "HEAD")

        # check-graph.sh join with hash_mode: raw + combined contract_digest / verified_contracts / integration_worktree.
        plan_cg = self.base / "cg-raw-plan.txt"
        plan_cg.write_text(_format_records([
            [("id", "up"), ("write", "proto/**"), ("contract_exports", "proto/msg.proto"), ("hash_mode", "raw")],
            [("id", "down"), ("write", "src/**"), ("contract_depends", "up")],
        ]), encoding="utf-8")

        # Stale raw_digest_1 vs comment-edited up_sha_2 MUST fail DRIFT in raw mode!
        ev_stale = self.base / "cg-raw-stale.txt"
        ev_stale.write_text(_format_records([
            [
                ("id", "up"), ("status", "PASS"), ("ref", f"stream-up@{up_sha_2}"),
                ("verdict_ref", f"stream-up@{up_sha_2}"), ("verdict_base", base_sha),
                ("worktree", str(wt_up)), ("contract_digest", raw_digest_1),
            ],
            [
                ("id", "down"), ("status", "PASS"), ("ref", f"stream-down@{down_sha}"),
                ("verdict_ref", f"stream-down@{down_sha}"), ("verdict_base", base_sha),
                ("worktree", str(wt_down)), ("verified_contracts", f"up={raw_digest_1}"),
            ],
            [
                ("status", "PASS"), ("integration_ref", f"int-raw@{int_sha}"),
                ("integration_worktree", str(wt_int)), ("verdict_base", base_sha),
                ("input_ref", f"up=stream-up@{up_sha_2}"), ("input_ref", f"down=stream-down@{down_sha}"),
                ("contract_digest", f"up={raw_digest_1}"), ("verified_contracts", f"up={raw_digest_1}"),
            ],
        ]), encoding="utf-8")
        p_stale = _run([
            "bash", str(CHECK_GRAPH), "join",
            "--plan", str(plan_cg),
            "--base-ref", f"main@{base_sha}",
            "--integration-ref", f"int-raw@{int_sha}",
            "--integration-worktree", str(wt_int),
            "--repo", str(repo),
            str(ev_stale),
        ])
        self.assertNotEqual(p_stale.returncode, 0, p_stale.stdout + p_stale.stderr)
        self.assertIn("contract_digest", (p_stale.stdout + p_stale.stderr).lower())

        # Fresh raw digest at up_sha_2 MUST PASS check-graph.sh join (including combined schema fields).
        v_raw_2 = _run([
            sys.executable, "-B", str(V2_GATE), "verify-stream",
            "--worktree", str(wt_up), "--stream", "up", "--project", "raw",
            "--base", base_sha, "--write", "proto/**", "--export", "proto/msg.proto",
            "--raw-bytes",
        ])
        self.assertEqual(v_raw_2.returncode, 0, v_raw_2.stdout + v_raw_2.stderr)
        raw_digest_2 = json.loads(v_raw_2.stdout)["contract_digest"]
        self.assertNotEqual(raw_digest_1, raw_digest_2)

        ev_fresh = self.base / "cg-raw-fresh.txt"
        ev_fresh.write_text(_format_records([
            [
                ("id", "up"), ("status", "PASS"), ("ref", f"stream-up@{up_sha_2}"),
                ("verdict_ref", f"stream-up@{up_sha_2}"), ("verdict_base", base_sha),
                ("worktree", str(wt_up)), ("contract_digest", raw_digest_2),
            ],
            [
                ("id", "down"), ("status", "PASS"), ("ref", f"stream-down@{down_sha}"),
                ("verdict_ref", f"stream-down@{down_sha}"), ("verdict_base", base_sha),
                ("worktree", str(wt_down)), ("verified_contracts", f"up={raw_digest_2}"),
            ],
            [
                ("status", "PASS"), ("integration_ref", f"int-raw@{int_sha}"),
                ("integration_worktree", str(wt_int)), ("verdict_base", base_sha),
                ("input_ref", f"up=stream-up@{up_sha_2}"), ("input_ref", f"down=stream-down@{down_sha}"),
                ("contract_digest", f"up={raw_digest_2}"), ("verified_contracts", f"up={raw_digest_2}"),
            ],
        ]), encoding="utf-8")
        p_fresh = _run([
            "bash", str(CHECK_GRAPH), "join",
            "--plan", str(plan_cg),
            "--base-ref", f"main@{base_sha}",
            "--integration-ref", f"int-raw@{int_sha}",
            "--integration-worktree", str(wt_int),
            "--repo", str(repo),
            str(ev_fresh),
        ])
        self.assertEqual(p_fresh.returncode, 0, p_fresh.stdout + p_fresh.stderr)

    def test_glob_security_and_symlinked_script_resolution(self) -> None:
        """P1/P2: reject path traversal / absolute globs and resolve symlinked scripts via realpath."""
        repo = self.base / "sec-repo"
        _init_repo(repo, {"src/a.py": "a = 1\n"})
        wt = self.base / "wt-sec-s1"
        _git(repo, "worktree", "add", "-b", "stream-s1", str(wt), "main")
        for bad_glob in ("../outside/*", "src/../../etc/*", "/etc/passwd"):
            p_pre = _run([
                sys.executable, "-B", str(V2_GATE), "preflight",
                "--stream", f"s1:{wt}:{bad_glob}",
            ])
            self.assertNotEqual(p_pre.returncode, 0, f"expected failure for {bad_glob}")
            msg = (p_pre.stdout + p_pre.stderr).lower()
            self.assertTrue("must not" in msg or "must be relative" in msg, msg)

        # Symlinked v2-gate.py and v2-contract.py must still resolve _quintet_common.py.
        sym_dir = self.base / "symbin"
        sym_dir.mkdir(exist_ok=True)
        sym_gate = sym_dir / "v2-gate.py"
        sym_gate.symlink_to(V2_GATE)
        sym_contract = sym_dir / "v2-contract.py"
        sym_contract.symlink_to(SCRIPTS / "v2-contract.py")

        p_sym_gate = _run([
            sys.executable, "-B", str(sym_gate), "preflight",
            "--stream", f"s1:{wt}:src/a.py",
        ])
        self.assertEqual(p_sym_gate.returncode, 0, p_sym_gate.stdout + p_sym_gate.stderr)

        p_sym_contract = _run([
            sys.executable, "-B", str(sym_contract), "digest",
            "--worktree", str(repo), "--export", "src/a.py",
        ])
        self.assertEqual(p_sym_contract.returncode, 0, p_sym_contract.stdout + p_sym_contract.stderr)
        self.assertEqual(len(p_sym_contract.stdout.strip().split()[-1]), 64)


if __name__ == "__main__":
    unittest.main(verbosity=2)
