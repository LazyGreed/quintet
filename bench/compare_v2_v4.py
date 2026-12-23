#!/usr/bin/env python3
"""Matched frozen-repo comparative benchmark: Quintet V2 vs V4 (stdlib only, Python 3.8+).

Builds a deterministic multi-repo Git fixture once per run, clones/copies it
identically for both the V2 and V4 arms of each scenario, and executes real
V2 (`v2-gate.py`, `check-graph.sh`, `v2-contract.py`, `check-recovery.py`,
`worktree-placement.py`) and V4 (`v4-driver.py` backed by `v4-net.py` and
`v4-ledger.py`, plus `v2-contract.py` for real digests) orchestration scripts.

LLM token telemetry is explicitly marked `N/A (offline harness)` and never fabricated.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "verification" / "scripts"

V2_GATE = SCRIPTS_DIR / "v2-gate.py"
V2_CONTRACT = SCRIPTS_DIR / "v2-contract.py"
V2_WORKSPACE = SCRIPTS_DIR / "v2-workspace.py"
CHECK_GRAPH = SCRIPTS_DIR / "check-graph.sh"
CHECK_RECOVERY = SCRIPTS_DIR / "check-recovery.py"
WORKTREE_PLACEMENT = SCRIPTS_DIR / "worktree-placement.py"

V4_DRIVER = SCRIPTS_DIR / "v4-driver.py"
V4_NET = SCRIPTS_DIR / "v4-net.py"
V4_LEDGER = SCRIPTS_DIR / "v4-ledger.py"

LLM_TOKEN_TELEMETRY = "N/A (offline harness)"

SCENARIOS = (
    "S1_single_stream",
    "S2_parallel_4",
    "S3_contract_cutoff",
    "S4_failure_recovery",
    "S5_dynamic_extend",
    "S6_saga_rollback",
)

SCENARIO_DESCRIPTIONS = {
    "S1_single_stream": "1 stream fast-path vs V4 net init/spawn/verify/land",
    "S2_parallel_4": "4 disjoint parallel streams",
    "S3_contract_cutoff": "2-repo contract chain with internal non-exported edit",
    "S4_failure_recovery": "6 streams (2 fail & recover on retry, 4 pass)",
    "S5_dynamic_extend": "2 initial streams + 2 dynamically added follow-up streams",
    "S6_saga_rollback": "2-repo mid-land failure with reverse-order Saga compensation",
}

FIXED_GIT_DATE = "2026-01-01T00:00:00Z"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_AUTHOR_NAME="Quintet Bench",
        GIT_AUTHOR_EMAIL="bench@example.invalid",
        GIT_AUTHOR_DATE=FIXED_GIT_DATE,
        GIT_COMMITTER_NAME="Quintet Bench",
        GIT_COMMITTER_EMAIL="bench@example.invalid",
        GIT_COMMITTER_DATE=FIXED_GIT_DATE,
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env or _clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"command {cmd!r} failed (rc={proc.returncode}): {detail}")
    return proc


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["git", "-C", str(repo), *args], cwd=repo, check=check)


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _observe_ref(wt: Path) -> str:
    branch = _git(wt, "symbolic-ref", "--short", "HEAD").stdout.strip()
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    return f"{branch}@{head}"


def verify_required_scripts() -> None:
    required = (
        V2_GATE,
        V2_CONTRACT,
        V2_WORKSPACE,
        CHECK_GRAPH,
        CHECK_RECOVERY,
        WORKTREE_PLACEMENT,
        V4_DRIVER,
        V4_NET,
        V4_LEDGER,
    )
    missing = [str(p) for p in required if not p.is_file()]
    if missing:
        raise RuntimeError(f"missing required Quintet scripts: {', '.join(missing)}")


def build_frozen_fixture(fixture_root: Path) -> dict[str, str]:
    """Create a deterministic multi-repo Git fixture (`repo_core`, `repo_app`).

    Returns pinned base SHAs for both repos. Each arm receives an identical copy
    of this frozen directory tree before running a scenario.
    """
    core = fixture_root / "repo_core"
    app = fixture_root / "repo_app"
    core.mkdir(parents=True, exist_ok=True)
    app.mkdir(parents=True, exist_ok=True)

    # repo_core: upstream contract repo + 6 independent modules + 2 extension modules
    _git(core, "init", "-q", "-b", "main")
    _put(core, ".gitignore", "__pycache__/\n.wt/\n.quintet/\n")
    _put(core, "proto/api.proto", 'syntax = "proto3";\nmessage Ping { int32 v = 1; }\n')
    _put(core, "internal/helper.py", "def internal_tag():\n    return 'v0'\n")
    for idx in range(1, 7):
        _put(core, f"src/mod{idx}.py", f"def val_{idx}(n):\n    return n\n")
    for idx in range(1, 3):
        _put(core, f"src/ext{idx}.py", f"def ext_{idx}(n):\n    return n\n")
    core_sha = _commit(core, "frozen repo_core baseline")

    # repo_app: downstream consumer repo
    _git(app, "init", "-q", "-b", "main")
    _put(app, ".gitignore", "__pycache__/\n.wt/\n.quintet/\n")
    _put(app, "app/client.py", "def handle(v):\n    return v\n")
    _put(app, "app/service.py", "def status():\n    return 'init'\n")
    app_sha = _commit(app, "frozen repo_app baseline")

    return {"repo_core": core_sha, "repo_app": app_sha}


def clone_frozen_fixture(fixture_root: Path, dest_root: Path) -> tuple[Path, Path]:
    """Copy the frozen multi-repo fixture identically into an isolated arm directory."""
    dest_root.mkdir(parents=True, exist_ok=True)
    core = dest_root / "repo_core"
    app = dest_root / "repo_app"
    shutil.copytree(fixture_root / "repo_core", core)
    shutil.copytree(fixture_root / "repo_app", app)
    return core, app


class ArmContext:
    """Tracks coordinator/orchestrator CLI invocations and metrics for one scenario arm."""

    def __init__(self, arm: str, scenario: str, work_root: Path) -> None:
        self.arm = arm
        self.scenario = scenario
        self.work_root = work_root
        self.cmd_count = 0
        self.retries = 0
        self.early_cutoffs = 0
        self.invalidations = 0
        self.rollback_ok = True
        self.passed = False

    def coord_cmd(
        self,
        argv: list[str],
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        self.cmd_count += 1
        return _run(argv, cwd=cwd or self.work_root, check=check)

    def create_stream_wt(self, repo: Path, wt_root: Path, task: str, sid: str, base_sha: str) -> Path:
        proc = self.coord_cmd(
            [
                sys.executable,
                "-B",
                str(WORKTREE_PLACEMENT),
                "--repo",
                str(repo),
                "create",
                "stream",
                "--root",
                str(wt_root),
                "--task",
                task,
                "--stream",
                sid,
                "--commit",
                base_sha,
            ],
            cwd=repo,
        )
        info = json.loads(proc.stdout)
        return Path(info["worktree"])

    def create_integration_wt(self, repo: Path, wt_root: Path, task: str, base_sha: str) -> Path:
        proc = self.coord_cmd(
            [
                sys.executable,
                "-B",
                str(WORKTREE_PLACEMENT),
                "--repo",
                str(repo),
                "create",
                "integration",
                "--root",
                str(wt_root),
                "--task",
                task,
                "--commit",
                base_sha,
            ],
            cwd=repo,
        )
        info = json.loads(proc.stdout)
        return Path(info["worktree"])


# ---------------------------------------------------------------------------
# V2 Arm Helpers
# ---------------------------------------------------------------------------


def _v2_verify_and_record(
    ctx: ArmContext,
    sid: str,
    wt: Path,
    base_ref: str,
    base_sha: str,
    write_paths: list[str],
    ev_file: Path | None,
    upstream: dict[str, str] | None = None,
) -> tuple[str, Path | None]:
    cmd = [
        sys.executable,
        "-B",
        str(V2_GATE),
        "verify-stream",
        "--stream",
        sid,
        "--base",
        base_ref,
        "--worktree",
        str(wt),
    ]
    for p in write_paths:
        cmd.extend(["--write", p])
    res = json.loads(ctx.coord_cmd(cmd, cwd=wt).stdout)
    ref = res["ref"]
    bindings = [f"{k}={v}" for k, v in sorted((upstream or {}).items())]
    verdict_text = (
        f"STREAM {sid}; VERDICT PASS; REF {ref}; BASE {base_sha}; "
        f"VERIFIED_AGAINST {','.join(bindings) or 'none'}"
    )
    if ev_file is None:
        vfile = ctx.work_root / f"vera-{sid}.txt"
        vfile.write_text(verdict_text + "\n", encoding="utf-8")
        return ref, vfile

    ctx.coord_cmd(
        [
            sys.executable,
            "-B",
            str(V2_GATE),
            "record-verdict",
            "--evidence",
            str(ev_file),
            "--stream",
            sid,
            "--worktree",
            str(wt),
            "--ref",
            ref,
            "--verdict-text",
            verdict_text,
        ],
        cwd=wt,
    )
    return ref, None


def _v2_graph(
    ctx: ArmContext,
    subcmd: str,
    plan_file: Path,
    ev_file: Path,
    base_ref: str,
    repo: Path,
    *extra: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return ctx.coord_cmd(
        [
            "bash",
            str(CHECK_GRAPH),
            subcmd,
            "--plan",
            str(plan_file),
            "--base-ref",
            base_ref,
            "--repo",
            str(repo),
            *extra,
            str(ev_file),
        ],
        cwd=repo,
        check=check,
    )


def _format_kv_records(records: list[list[tuple[str, str]]]) -> str:
    return "\n\n".join("\n".join(f"{k}: {v}" for k, v in rec) for rec in records) + "\n"


def _v2_join(
    ctx: ArmContext,
    repo: Path,
    wt_root: Path,
    task: str,
    plan_file: Path,
    ev_file: Path,
    base_sha: str,
    base_ref: str,
    refs: dict[str, str],
) -> str:
    _v2_graph(ctx, "invalidate", plan_file, ev_file, base_ref, repo)
    int_wt = ctx.create_integration_wt(repo, wt_root, task, base_sha)
    heads = [ref.rsplit("@", 1)[1] for ref in refs.values()]
    _git(int_wt, "merge", "--no-ff", "-m", f"join {task}", *heads)
    int_ref = _observe_ref(int_wt)
    int_sha = int_ref.rsplit("@", 1)[1]
    bindings = [f"{k}={v}" for k, v in sorted(refs.items())]
    verdict_text = (
        f"JOIN; VERDICT PASS; INTEGRATION_REF {int_ref}; BASE {base_sha}; "
        f"INPUT_REFS {','.join(bindings)}"
    )
    ctx.coord_cmd(
        [
            sys.executable,
            "-B",
            str(V2_GATE),
            "record-verdict",
            "--evidence",
            str(ev_file),
            "--combined",
            "--verdict-text",
            verdict_text,
        ],
        cwd=repo,
    )
    _v2_graph(
        ctx,
        "join",
        plan_file,
        ev_file,
        base_ref,
        repo,
        "--integration-ref",
        int_ref,
        "--integration-worktree",
        str(int_wt),
    )
    # Land the verified integration commit onto target_branch (parity with V4 land --exec).
    _git(repo, "merge", "--ff-only", int_sha)
    return int_ref


def run_v2_scenario(scenario: str, fixture_root: Path, base_shas: dict[str, str], work_root: Path) -> dict[str, Any]:
    core, app = clone_frozen_fixture(fixture_root, work_root / "repos")
    wt_core = work_root / "wt_core"
    wt_app = work_root / "wt_app"
    core_sha = base_shas["repo_core"]
    app_sha = base_shas["repo_app"]
    core_base_ref = f"main@{core_sha}"
    app_base_ref = f"main@{app_sha}"

    ctx = ArmContext("v2", scenario, work_root)
    t0 = time.perf_counter_ns()

    if scenario == "S1_single_stream":
        wt = ctx.create_stream_wt(core, wt_core, "s1", "s1", core_sha)
        _put(wt, "src/mod1.py", "def val_1(n):\n    return n + 1\n")
        _commit(wt, "s1 update mod1")
        ref, vfile = _v2_verify_and_record(ctx, "s1", wt, core_base_ref, core_sha, ["src/mod1.py"], None)
        assert vfile is not None
        landing = json.loads(
            ctx.coord_cmd(
                [
                    sys.executable,
                    "-B",
                    str(V2_GATE),
                    "verify-stream",
                    "--stream",
                    "s1",
                    "--base",
                    core_base_ref,
                    "--worktree",
                    str(wt),
                    "--write",
                    "src/mod1.py",
                    "--landing",
                    "--expected-ref",
                    ref,
                    "--verdict-file",
                    str(vfile),
                ],
                cwd=wt,
            ).stdout
        )
        head = landing["ref"].rsplit("@", 1)[1]
        _git(core, "merge", "--ff-only", head)
        ctx.passed = landing.get("landing") is True and _git(core, "rev-parse", "HEAD").stdout.strip() == head

    elif scenario == "S2_parallel_4":
        plan_file = work_root / "plan"
        ev_file = work_root / "evidence"
        ev_file.write_text("", encoding="utf-8")
        plan_blocks = []
        wts: dict[str, Path] = {}
        preflight_args = [sys.executable, "-B", str(V2_GATE), "preflight", "--base", core_sha]
        for idx in range(1, 5):
            sid = f"s{idx}"
            rel = f"src/mod{idx}.py"
            wt = ctx.create_stream_wt(core, wt_core, "s2", sid, core_sha)
            wts[sid] = wt
            plan_blocks.append(f"id: {sid}\nwrite: {rel}\n")
            preflight_args.extend(["--stream", f"{sid}:{wt}:{rel}"])
        plan_file.write_text("\n".join(plan_blocks), encoding="utf-8")
        preflight_args.extend(["--plan", str(plan_file)])
        ctx.coord_cmd(preflight_args, cwd=core)
        _v2_graph(ctx, "ready", plan_file, ev_file, core_base_ref, core)

        refs: dict[str, str] = {}
        for idx in range(1, 5):
            sid = f"s{idx}"
            rel = f"src/mod{idx}.py"
            _put(wts[sid], rel, f"def val_{idx}(n):\n    return n + {idx}\n")
            _commit(wts[sid], f"{sid} update")
            refs[sid], _ = _v2_verify_and_record(ctx, sid, wts[sid], core_base_ref, core_sha, [rel], ev_file)

        int_ref = _v2_join(ctx, core, wt_core, "s2", plan_file, ev_file, core_sha, core_base_ref, refs)
        int_sha = int_ref.rsplit("@", 1)[1]
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        heads = [ref.rsplit("@", 1)[1] for ref in refs.values()]
        ctx.passed = (
            bool(int_ref)
            and core_head == int_sha
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S3_contract_cutoff":
        # Upstream repo_core exports proto/*.proto; downstream repo_app consumes it.
        wt_proto = ctx.create_stream_wt(core, wt_core, "s3", "proto", core_sha)
        wt_client = ctx.create_stream_wt(app, wt_app, "s3", "app", app_sha)

        _put(wt_proto, "proto/api.proto", 'syntax = "proto3";\nmessage Ping { int32 v = 1; string tag = 2; }\n')
        _put(wt_proto, "internal/helper.py", "def internal_tag():\n    return 'v1'\n")
        _commit(wt_proto, "proto v1")
        proto_ref1, _ = _v2_verify_and_record(
            ctx,
            "proto",
            wt_proto,
            core_base_ref,
            core_sha,
            ["proto/api.proto", "internal/helper.py"],
            None,
        )
        manifest = work_root / "proto-contract.json"
        ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_CONTRACT),
                "emit-manifest",
                "--worktree",
                str(wt_proto),
                "--stream",
                "proto",
                "--project",
                "repo_core",
                "--ref",
                proto_ref1,
                "--export",
                "proto/*.proto",
                "--out",
                str(manifest),
            ],
            cwd=wt_proto,
        )

        _put(wt_client, "app/client.py", "def handle(v):\n    return f'tag:{v}'\n")
        app_head = _commit(wt_client, "app consumes proto v1")
        app_ref, _ = _v2_verify_and_record(
            ctx,
            "app",
            wt_client,
            app_base_ref,
            app_sha,
            ["app/client.py"],
            None,
        )

        # Upstream edits ONLY internal non-exported file internal/helper.py
        _put(wt_proto, "internal/helper.py", "def internal_tag():\n    return 'v2-internal'\n")
        proto_head2 = _commit(wt_proto, "proto internal-only refactor")
        proto_ref2, _ = _v2_verify_and_record(
            ctx,
            "proto",
            wt_proto,
            core_base_ref,
            core_sha,
            ["proto/api.proto", "internal/helper.py"],
            None,
        )

        # Verify contract manifest: unchanged exported files => early cutoff, zero invalidations.
        ver = ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_CONTRACT),
                "verify-manifest",
                "--manifest",
                str(manifest),
                "--worktree",
                str(wt_proto),
                "--json",
            ],
            cwd=wt_proto,
            check=False,
        )
        payload = json.loads(ver.stdout)
        if ver.returncode == 0 and payload.get("ok"):
            ctx.early_cutoffs += 1
        else:
            ctx.invalidations += 1

        digest = json.loads(manifest.read_text(encoding="utf-8"))["contract_digest"]
        fed_plan = work_root / "fed_plan"
        fed_ev = work_root / "fed_evidence"
        fed_plan.write_text(
            _format_kv_records(
                [
                    [
                        ("id", "proto"),
                        ("project", "repo_core"),
                        ("repo", str(core)),
                        ("base", core_base_ref),
                        ("write", "proto/api.proto"),
                        ("write", "internal/helper.py"),
                        ("contract_exports", "proto/*.proto"),
                    ],
                    [
                        ("id", "app"),
                        ("project", "repo_app"),
                        ("repo", str(app)),
                        ("base", app_base_ref),
                        ("depends", "proto"),
                        ("contract_depends", "proto"),
                        ("write", "app/client.py"),
                    ],
                ]
            ),
            encoding="utf-8",
        )
        fed_ev.write_text(
            _format_kv_records(
                [
                    [
                        ("id", "proto"),
                        ("project", "repo_core"),
                        ("ref", proto_ref2),
                        ("worktree", str(wt_proto)),
                        ("status", "PASS"),
                        ("verdict_ref", proto_ref2),
                        ("verdict_base", core_sha),
                        ("contract_digest", digest),
                    ],
                    [
                        ("id", "app"),
                        ("project", "repo_app"),
                        ("ref", app_ref),
                        ("worktree", str(wt_client)),
                        ("status", "PASS"),
                        ("verdict_ref", app_ref),
                        ("verdict_base", app_sha),
                        ("verified_contracts", f"proto={digest}"),
                    ],
                    [
                        ("project", "repo_core"),
                        ("status", "PASS"),
                        ("integration_ref", proto_ref2),
                        ("verdict_base", core_sha),
                        ("input_ref", f"proto={proto_ref2}"),
                        ("contract_digest", f"proto={digest}"),
                    ],
                    [
                        ("project", "repo_app"),
                        ("status", "PASS"),
                        ("integration_ref", app_ref),
                        ("verdict_base", app_sha),
                        ("input_ref", f"app={app_ref}"),
                        ("verified_contracts", f"proto={digest}"),
                    ],
                ]
            ),
            encoding="utf-8",
        )
        jf_proc = ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_GATE),
                "join-federated",
                "--plan",
                str(fed_plan),
                "--evidence",
                str(fed_ev),
                "--json",
            ],
            cwd=work_root,
        )
        jf_res = json.loads(jf_proc.stdout)
        ctx.passed = (
            bool(jf_res.get("ok"))
            and jf_res.get("order") == ["repo_core", "repo_app"]
            and len(jf_res.get("landed", [])) == 2
            and ctx.early_cutoffs == 1
            and ctx.invalidations == 0
            and _git(core, "rev-parse", "HEAD").stdout.strip() == proto_head2
            and _git(app, "rev-parse", "HEAD").stdout.strip() == app_head
        )

    elif scenario == "S4_failure_recovery":
        plan_file = work_root / "plan"
        ev_file = work_root / "evidence"
        ledger = work_root / "recovery.sqlite3"
        ev_file.write_text("", encoding="utf-8")

        plan_blocks = []
        wts = {}
        preflight_args = [sys.executable, "-B", str(V2_GATE), "preflight", "--base", core_sha]
        for idx in range(1, 7):
            sid = f"s{idx}"
            rel = f"src/mod{idx}.py"
            wt = ctx.create_stream_wt(core, wt_core, "s4", sid, core_sha)
            wts[sid] = wt
            plan_blocks.append(f"id: {sid}\nwrite: {rel}\n")
            preflight_args.extend(["--stream", f"{sid}:{wt}:{rel}"])
        plan_file.write_text("\n".join(plan_blocks), encoding="utf-8")
        preflight_args.extend(["--plan", str(plan_file)])
        ctx.coord_cmd(preflight_args, cwd=core)
        _v2_graph(ctx, "ready", plan_file, ev_file, core_base_ref, core)

        # Initialize recovery ledger once failure occurs
        ctx.coord_cmd([sys.executable, "-B", str(CHECK_RECOVERY), "--ledger", str(ledger), "init", "--limit", "8"])

        refs = {}
        failing = {"s5", "s6"}
        for idx in range(1, 7):
            sid = f"s{idx}"
            rel = f"src/mod{idx}.py"
            if sid in failing:
                # Attempt 1 triggers a real v2-gate.py ownership violation (parity with V4 S4)
                bad_rel = f"outside/bad_{sid}.txt"
                _put(wts[sid], rel, f"def val_{idx}(n):\n    return -999\n")
                _put(wts[sid], bad_rel, "out of bounds\n")
                _commit(wts[sid], f"{sid} bad attempt 1")
                fail_proc = ctx.coord_cmd(
                    [
                        sys.executable,
                        "-B",
                        str(V2_GATE),
                        "verify-stream",
                        "--stream",
                        sid,
                        "--base",
                        core_base_ref,
                        "--worktree",
                        str(wts[sid]),
                        "--write",
                        rel,
                    ],
                    cwd=wts[sid],
                    check=False,
                )
                assert fail_proc.returncode != 0, f"expected real ownership failure for {sid}"
                ctx.coord_cmd(
                    [
                        sys.executable,
                        "-B",
                        str(CHECK_RECOVERY),
                        "--ledger",
                        str(ledger),
                        "baseline",
                        sid,
                        "--failure",
                        "ownership_violation",
                        "--evidence",
                        f"{sid} attempt 1 failed ownership gate",
                    ]
                )
                ctx.coord_cmd(
                    [
                        sys.executable,
                        "-B",
                        str(CHECK_RECOVERY),
                        "--ledger",
                        str(ledger),
                        "begin",
                        sid,
                        "--attempt",
                        "1",
                        "--kind",
                        "edit",
                        "--evidence",
                        f"{sid} fix attempt 2",
                    ]
                )
                ctx.retries += 1
                (wts[sid] / bad_rel).unlink()
                _put(wts[sid], rel, f"def val_{idx}(n):\n    return n + {idx}\n")
                _git(wts[sid], "add", "-A")
                _git(wts[sid], "commit", "--amend", "-qm", f"{sid} fixed attempt 2")
                refs[sid], _ = _v2_verify_and_record(ctx, sid, wts[sid], core_base_ref, core_sha, [rel], ev_file)
                ctx.coord_cmd(
                    [
                        sys.executable,
                        "-B",
                        str(CHECK_RECOVERY),
                        "--ledger",
                        str(ledger),
                        "finish",
                        sid,
                        "--attempt",
                        "1",
                        "--result",
                        "pass",
                        "--evidence",
                        f"{sid} retry PASS",
                    ]
                )
            else:
                _put(wts[sid], rel, f"def val_{idx}(n):\n    return n + {idx}\n")
                _commit(wts[sid], f"{sid} pass")
                refs[sid], _ = _v2_verify_and_record(ctx, sid, wts[sid], core_base_ref, core_sha, [rel], ev_file)

        int_ref = _v2_join(ctx, core, wt_core, "s4", plan_file, ev_file, core_sha, core_base_ref, refs)
        int_sha = int_ref.rsplit("@", 1)[1]
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        heads = [ref.rsplit("@", 1)[1] for ref in refs.values()]
        ctx.passed = (
            bool(int_ref)
            and ctx.retries == 2
            and core_head == int_sha
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S5_dynamic_extend":
        # Wave 1: s1, s2; then rewrite plan to add s3 (depends s1) and s4 (depends s2) and re-preflight.
        plan_file = work_root / "plan"
        ev_file = work_root / "evidence"
        ev_file.write_text("", encoding="utf-8")

        wt1 = ctx.create_stream_wt(core, wt_core, "s5", "s1", core_sha)
        wt2 = ctx.create_stream_wt(core, wt_core, "s5", "s2", core_sha)
        plan_v1 = "id: s1\nwrite: src/mod1.py\n\nid: s2\nwrite: src/mod2.py\n"
        plan_file.write_text(plan_v1, encoding="utf-8")
        ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_GATE),
                "preflight",
                "--base",
                core_sha,
                "--stream",
                f"s1:{wt1}:src/mod1.py",
                "--stream",
                f"s2:{wt2}:src/mod2.py",
                "--plan",
                str(plan_file),
            ],
            cwd=core,
        )
        _v2_graph(ctx, "ready", plan_file, ev_file, core_base_ref, core)

        _put(wt1, "src/mod1.py", "def val_1(n):\n    return n + 1\n")
        _commit(wt1, "s1 update")
        _put(wt2, "src/mod2.py", "def val_2(n):\n    return n + 2\n")
        _commit(wt2, "s2 update")
        refs = {
            "s1": _v2_verify_and_record(ctx, "s1", wt1, core_base_ref, core_sha, ["src/mod1.py"], ev_file)[0],
            "s2": _v2_verify_and_record(ctx, "s2", wt2, core_base_ref, core_sha, ["src/mod2.py"], ev_file)[0],
        }

        # Dynamic wave 2 in V2 requires rewriting the plan & re-running preflight + graph ready
        wt3 = ctx.create_stream_wt(core, wt_core, "s5", "s3", core_sha)
        wt4 = ctx.create_stream_wt(core, wt_core, "s5", "s4", core_sha)
        preflight_v2 = work_root / "plan_preflight_v2"
        ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_GATE),
                "preflight",
                "--base",
                core_sha,
                "--stream",
                f"s1:{wt1}:src/mod1.py",
                "--stream",
                f"s2:{wt2}:src/mod2.py",
                "--stream",
                f"s3:{wt3}:src/ext1.py",
                "--stream",
                f"s4:{wt4}:src/ext2.py",
                "--plan",
                str(preflight_v2),
            ],
            cwd=core,
        )
        plan_v2 = (
            plan_v1
            + "\nid: s3\nwrite: src/ext1.py\ndepends: s1\n"
            + "\nid: s4\nwrite: src/ext2.py\ndepends: s2\n"
        )
        plan_file.write_text(plan_v2, encoding="utf-8")
        _v2_graph(ctx, "ready", plan_file, ev_file, core_base_ref, core)

        _put(wt3, "src/ext1.py", "def ext_1(n):\n    return n * 10\n")
        _commit(wt3, "s3 ext1")
        _put(wt4, "src/ext2.py", "def ext_2(n):\n    return n * 20\n")
        _commit(wt4, "s4 ext2")
        refs["s3"] = _v2_verify_and_record(
            ctx, "s3", wt3, core_base_ref, core_sha, ["src/ext1.py"], ev_file, upstream={"s1": refs["s1"]}
        )[0]
        refs["s4"] = _v2_verify_and_record(
            ctx, "s4", wt4, core_base_ref, core_sha, ["src/ext2.py"], ev_file, upstream={"s2": refs["s2"]}
        )[0]

        int_ref = _v2_join(ctx, core, wt_core, "s5", plan_file, ev_file, core_sha, core_base_ref, refs)
        int_sha = int_ref.rsplit("@", 1)[1]
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        heads = [ref.rsplit("@", 1)[1] for ref in refs.values()]
        ctx.passed = (
            bool(int_ref)
            and core_head == int_sha
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S6_saga_rollback":
        # 2-repo federated landing via v2-gate.py join-federated + check-recovery.py Saga ledger:
        # Phase 1 passes both repos; Phase 2 lands repo_core, then hits a real Git ref-lock failure
        # on repo_app, emits a deterministic compensation plan, and rolls back repo_core.
        ledger = work_root / "recovery.sqlite3"
        run_id = "s6-v2"
        wt_proto = ctx.create_stream_wt(core, wt_core, "s6", "proto", core_sha)
        wt_app_s = ctx.create_stream_wt(app, wt_app, "s6", "app", app_sha)

        _put(wt_proto, "proto/api.proto", 'syntax = "proto3";\nmessage Ping { int32 v = 2; }\n')
        proto_head = _commit(wt_proto, "proto v2")
        proto_ref, _ = _v2_verify_and_record(
            ctx, "proto", wt_proto, core_base_ref, core_sha, ["proto/api.proto"], None
        )
        manifest = work_root / "proto-contract.json"
        ctx.coord_cmd(
            [
                sys.executable,
                "-B",
                str(V2_CONTRACT),
                "emit-manifest",
                "--worktree",
                str(wt_proto),
                "--stream",
                "proto",
                "--project",
                "repo_core",
                "--ref",
                proto_ref,
                "--export",
                "proto/*.proto",
                "--out",
                str(manifest),
            ],
            cwd=wt_proto,
        )
        digest = json.loads(manifest.read_text(encoding="utf-8"))["contract_digest"]

        _put(wt_app_s, "app/client.py", "def handle(v):\n    return v + 100\n")
        _commit(wt_app_s, "app v2")
        app_ref, _ = _v2_verify_and_record(
            ctx, "app", wt_app_s, app_base_ref, app_sha, ["app/client.py"], None
        )

        fed_plan = work_root / "fed_plan"
        fed_ev = work_root / "fed_evidence"
        fed_plan.write_text(
            _format_kv_records(
                [
                    [
                        ("id", "proto"),
                        ("project", "repo_core"),
                        ("repo", str(core)),
                        ("base", core_base_ref),
                        ("write", "proto/api.proto"),
                        ("contract_exports", "proto/*.proto"),
                    ],
                    [
                        ("id", "app"),
                        ("project", "repo_app"),
                        ("repo", str(app)),
                        ("base", app_base_ref),
                        ("depends", "proto"),
                        ("contract_depends", "proto"),
                        ("write", "app/client.py"),
                    ],
                ]
            ),
            encoding="utf-8",
        )
        fed_ev.write_text(
            _format_kv_records(
                [
                    [
                        ("id", "proto"),
                        ("project", "repo_core"),
                        ("ref", proto_ref),
                        ("worktree", str(wt_proto)),
                        ("status", "PASS"),
                        ("verdict_ref", proto_ref),
                        ("verdict_base", core_sha),
                        ("contract_digest", digest),
                    ],
                    [
                        ("id", "app"),
                        ("project", "repo_app"),
                        ("ref", app_ref),
                        ("worktree", str(wt_app_s)),
                        ("status", "PASS"),
                        ("verdict_ref", app_ref),
                        ("verdict_base", app_sha),
                        ("verified_contracts", f"proto={digest}"),
                    ],
                    [
                        ("project", "repo_core"),
                        ("status", "PASS"),
                        ("integration_ref", proto_ref),
                        ("verdict_base", core_sha),
                        ("input_ref", f"proto={proto_ref}"),
                        ("contract_digest", f"proto={digest}"),
                    ],
                    [
                        ("project", "repo_app"),
                        ("status", "PASS"),
                        ("integration_ref", app_ref),
                        ("verdict_base", app_sha),
                        ("input_ref", f"app={app_ref}"),
                        ("verified_contracts", f"proto={digest}"),
                    ],
                ]
            ),
            encoding="utf-8",
        )

        # Inject a real Phase-2 mid-land Git ref-lock failure on repo_app:
        # Phase 1 read-only checks pass on both repos; Phase 2 lands repo_core, then fails on repo_app.
        app_ref_lock = app / ".git" / "refs" / "heads" / "main.lock"
        app_ref_lock.parent.mkdir(parents=True, exist_ok=True)
        app_ref_lock.write_text("bench-mid-land-fault\n", encoding="utf-8")
        try:
            jf_proc = ctx.coord_cmd(
                [
                    sys.executable,
                    "-B",
                    str(V2_GATE),
                    "join-federated",
                    "--plan",
                    str(fed_plan),
                    "--evidence",
                    str(fed_ev),
                    "--ledger",
                    str(ledger),
                    "--run-id",
                    run_id,
                    "--json",
                ],
                cwd=work_root,
                check=False,
            )
        finally:
            if app_ref_lock.exists():
                app_ref_lock.unlink()

        jf_err = json.loads(jf_proc.stderr) if jf_proc.stderr.strip() else {}
        core_landed_before_rollback = _git(core, "rev-parse", "HEAD").stdout.strip() == proto_head

        # Execute the deterministic reverse-order Saga compensation plan from check-recovery.py
        plan_before = json.loads(
            ctx.coord_cmd(
                [
                    sys.executable,
                    "-B",
                    str(CHECK_RECOVERY),
                    "--ledger",
                    str(ledger),
                    "federation-plan",
                    "--run-id",
                    run_id,
                ]
            ).stdout
        )
        repo_map = {"repo_core": core, "repo_app": app}
        reverted_projects: list[str] = []
        for step in plan_before.get("compensation", []):
            proj = step["project"]
            base_target = step["base"]
            assert step.get("action") == "revert" and proj in repo_map and base_target
            _git(repo_map[proj], "reset", "--hard", base_target)
            ctx.coord_cmd(
                [
                    sys.executable,
                    "-B",
                    str(CHECK_RECOVERY),
                    "--ledger",
                    str(ledger),
                    "federation-record",
                    "--project",
                    proj,
                    "--ref",
                    step["ref"],
                    "--status",
                    "reverted",
                    "--base-sha",
                    base_target,
                    "--run-id",
                    run_id,
                    "--detail",
                    "saga compensation rollback complete",
                ]
            )
            reverted_projects.append(proj)

        plan_after = json.loads(
            ctx.coord_cmd(
                [
                    sys.executable,
                    "-B",
                    str(CHECK_RECOVERY),
                    "--ledger",
                    str(ledger),
                    "federation-plan",
                    "--run-id",
                    run_id,
                ]
            ).stdout
        )

        core_restored = _git(core, "rev-parse", "HEAD").stdout.strip() == core_sha
        app_untouched = _git(app, "rev-parse", "HEAD").stdout.strip() == app_sha
        saga_ok = (
            jf_proc.returncode == 1
            and jf_err.get("failed_project") == "repo_app"
            and core_landed_before_rollback
            and reverted_projects == ["repo_core"]
            and plan_after.get("landed") == []
            and plan_after.get("compensation") == []
            and [x["project"] for x in plan_after.get("reverted", [])] == ["repo_core"]
            and [x["project"] for x in plan_after.get("failed", [])] == ["repo_app"]
        )
        ctx.rollback_ok = saga_ok and core_restored and app_untouched
        ctx.passed = ctx.rollback_ok

    else:
        raise ValueError(f"unknown scenario: {scenario}")

    wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 2)
    return {
        "arm": "v2",
        "scenario": scenario,
        "wall_ms": wall_ms,
        "cmd_count": ctx.cmd_count,
        "retries": ctx.retries,
        "early_cutoffs": ctx.early_cutoffs,
        "invalidations": ctx.invalidations,
        "rollback_ok": ctx.rollback_ok,
        "passed": ctx.passed,
    }


# ---------------------------------------------------------------------------
# V4 Arm Helpers
# ---------------------------------------------------------------------------


def _v4_driver(
    ctx: ArmContext,
    state_dir: Path,
    subcmd: str,
    *extra: str,
    check: bool = True,
) -> tuple[int, dict[str, Any]]:
    proc = ctx.coord_cmd(
        [sys.executable, "-B", str(V4_DRIVER), subcmd, "--state-dir", str(state_dir), *extra],
        cwd=ctx.work_root,
        check=check,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, payload


def _v4_spawn(
    ctx: ArmContext,
    state_dir: Path,
    sid: str,
    repo: Path,
    base_ref: str,
    task_id: str,
) -> tuple[Path, str]:
    _, res = _v4_driver(
        ctx,
        state_dir,
        "spawn",
        "--stream",
        sid,
        "--repo-root",
        str(repo),
        "--base",
        base_ref,
        "--task-id",
        task_id,
    )
    wt_path = res.get("worktree_path")
    branch = res.get("stream_branch")
    if not wt_path or not branch:
        raise RuntimeError(f"v4 spawn for {sid!r} did not create a real worktree: {res}")
    return Path(wt_path), str(branch)


def _v4_verify(
    ctx: ArmContext,
    state_dir: Path,
    sid: str,
    wt: Path,
    base_ref: str,
    write_paths: list[str],
    export_globs: list[str] | None = None,
    verdict: str = "PASS",
) -> dict[str, Any]:
    extra: list[str] = [
        "--stream",
        sid,
        "--worktree",
        str(wt),
        "--base",
        base_ref,
        "--verdict",
        verdict,
        "--exec",
    ]
    for rel in write_paths:
        extra.extend(["--write", rel])
    for glob in export_globs or []:
        extra.extend(["--export-globs", glob])
    _, res = _v4_driver(ctx, state_dir, "verify", *extra)
    return res


def _v4_emit_manifest(
    ctx: ArmContext,
    wt: Path,
    sid: str,
    project: str,
    ref: str,
    export_glob: str,
    out_path: Path,
) -> Path:
    ctx.coord_cmd(
        [
            sys.executable,
            "-B",
            str(V2_CONTRACT),
            "emit-manifest",
            "--worktree",
            str(wt),
            "--stream",
            sid,
            "--project",
            project,
            "--ref",
            ref,
            "--export",
            export_glob,
            "--out",
            str(out_path),
        ],
        cwd=wt,
    )
    return out_path


def _v4_build_join_integration_ref(
    ctx: ArmContext,
    repo: Path,
    wt_root: Path,
    task: str,
    base_sha: str,
    commits: list[str],
) -> str:
    """Create a real combined integration branch ref in a temporary worktree for Vera JOIN."""
    int_wt = ctx.create_integration_wt(repo, wt_root, task, base_sha)
    try:
        _git(int_wt, "merge", "--no-ff", "-m", f"join {task}", *commits)
        int_ref = _observe_ref(int_wt)
    finally:
        _git(repo, "worktree", "remove", "--force", str(int_wt), check=False)
        _git(repo, "worktree", "prune", check=False)
    return int_ref


def _v4_write_join_verdict(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def run_v4_scenario(scenario: str, fixture_root: Path, base_shas: dict[str, str], work_root: Path) -> dict[str, Any]:
    core, app = clone_frozen_fixture(fixture_root, work_root / "repos")
    wt_core = work_root / "wt_core"
    state_dir = work_root / "v4_state"
    core_sha = base_shas["repo_core"]
    app_sha = base_shas["repo_app"]
    core_base_ref = f"main@{core_sha}"
    app_base_ref = f"main@{app_sha}"

    ws_path = work_root / "workspaces.json"
    ws_path.write_text(
        json.dumps(
            {
                "repo_core": {"repo_root": str(core), "default_branch": "main"},
                "repo_app": {"repo_root": str(app), "default_branch": "main"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    ctx = ArmContext("v4", scenario, work_root)
    t0 = time.perf_counter_ns()

    def write_plan(name: str, payload: dict[str, Any]) -> Path:
        p = work_root / name
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return p

    def init_net(plan: Path) -> None:
        _v4_driver(
            ctx,
            state_dir,
            "init",
            "--plan",
            str(plan),
            "--workspaces",
            str(ws_path),
            "--validate-workspaces",
        )

    if scenario == "S1_single_stream":
        plan = write_plan(
            "plan.json",
            {
                "streams": [{"id": "s1", "project": "repo_core", "write": ["src/mod1.py"]}],
                "limits": {"max_workers": 1},
            },
        )
        init_net(plan)
        wt, branch = _v4_spawn(ctx, state_dir, "s1", core, core_base_ref, "s1")
        _put(wt, "src/mod1.py", "def val_1(n):\n    return n + 1\n")
        head = _commit(wt, "s1 update mod1")
        ver_res = _v4_verify(ctx, state_dir, "s1", wt, core_base_ref, ["src/mod1.py"])
        assert ver_res.get("verdict") == "PASS" and ver_res.get("ref") == head

        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {branch}@{head}; "
                f"BASE {core_sha}; INPUT_REFS s1={branch}@{head}; CONTRACT_DIGESTS none"
            ],
        )
        _v4_driver(ctx, state_dir, "preflight-all", "--join-verdict", str(vf), "--exec")
        _, land_res = _v4_driver(ctx, state_dir, "land", "--exec")
        ctx.passed = (
            bool(land_res.get("ok"))
            and _git(core, "rev-parse", "HEAD").stdout.strip() == head
        )

    elif scenario == "S2_parallel_4":
        plan = write_plan(
            "plan.json",
            {
                "streams": [
                    {"id": f"s{i}", "project": "repo_core", "write": [f"src/mod{i}.py"]}
                    for i in range(1, 5)
                ],
                "limits": {"max_workers": 4},
            },
        )
        init_net(plan)
        heads: list[str] = []
        input_refs: list[str] = []
        for i in range(1, 5):
            sid = f"s{i}"
            rel = f"src/mod{i}.py"
            wt, branch = _v4_spawn(ctx, state_dir, sid, core, core_base_ref, "s2")
            _put(wt, rel, f"def val_{i}(n):\n    return n + {i}\n")
            head = _commit(wt, f"{sid} update")
            ver_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
            assert ver_res.get("verdict") == "PASS" and ver_res.get("ref") == head
            heads.append(head)
            input_refs.append(f"{sid}={branch}@{head}")

        int_ref = _v4_build_join_integration_ref(ctx, core, wt_core, "s2", core_sha, heads)
        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {int_ref}; "
                f"BASE {core_sha}; INPUT_REFS {','.join(input_refs)}; CONTRACT_DIGESTS none"
            ],
        )
        _v4_driver(ctx, state_dir, "preflight-all", "--join-verdict", str(vf), "--exec")
        _, land_res = _v4_driver(ctx, state_dir, "land", "--exec")
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        ctx.passed = (
            bool(land_res.get("ok"))
            and len(land_res.get("landed", [])) == 4
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S3_contract_cutoff":
        plan = write_plan(
            "plan.json",
            {
                "streams": [
                    {
                        "id": "proto",
                        "project": "repo_core",
                        "write": ["proto/api.proto", "internal/helper.py"],
                        "contract_exports": ["proto/*.proto"],
                    },
                    {
                        "id": "app",
                        "project": "repo_app",
                        "depends": ["proto"],
                        "contract_depends": ["proto"],
                        "write": ["app/client.py"],
                    },
                ],
                "limits": {"max_workers": 2},
            },
        )
        init_net(plan)

        wt_proto, proto_branch = _v4_spawn(ctx, state_dir, "proto", core, core_base_ref, "s3")
        _put(wt_proto, "proto/api.proto", 'syntax = "proto3";\nmessage Ping { int32 v = 1; string tag = 2; }\n')
        _put(wt_proto, "internal/helper.py", "def internal_tag():\n    return 'v1'\n")
        proto_head1 = _commit(wt_proto, "proto v1")
        ver_p1 = _v4_verify(
            ctx,
            state_dir,
            "proto",
            wt_proto,
            core_base_ref,
            ["proto/api.proto", "internal/helper.py"],
            export_globs=["proto/*.proto"],
        )
        assert ver_p1.get("verdict") == "PASS" and ver_p1.get("ref") == proto_head1
        digest1 = ver_p1["digest"]

        wt_client, app_branch = _v4_spawn(ctx, state_dir, "app", app, app_base_ref, "s3")
        _put(wt_client, "app/client.py", "def handle(v):\n    return f'tag:{v}'\n")
        app_head = _commit(wt_client, "app consumes proto v1")
        ver_a = _v4_verify(ctx, state_dir, "app", wt_client, app_base_ref, ["app/client.py"])
        assert ver_a.get("verdict") == "PASS" and ver_a.get("ref") == app_head

        # Upstream edits ONLY internal non-exported file internal/helper.py
        _put(wt_proto, "internal/helper.py", "def internal_tag():\n    return 'v2-internal'\n")
        proto_head2 = _commit(wt_proto, "proto internal-only refactor")
        ver_p2 = _v4_verify(
            ctx,
            state_dir,
            "proto",
            wt_proto,
            core_base_ref,
            ["proto/api.proto", "internal/helper.py"],
            export_globs=["proto/*.proto"],
        )
        assert ver_p2.get("verdict") == "PASS" and ver_p2.get("ref") == proto_head2
        digest2 = ver_p2["digest"]
        assert digest2 == digest1
        for item in ver_p2.get("cutoff", []):
            if item.get("transition") == "T_early_cutoff":
                ctx.early_cutoffs += 1
            elif item.get("transition") == "T_invalidate":
                ctx.invalidations += 1

        manifest = _v4_emit_manifest(
            ctx,
            wt_proto,
            "proto",
            "repo_core",
            f"{proto_branch}@{proto_head2}",
            "proto/*.proto",
            work_root / "proto-contract.json",
        )
        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {proto_branch}@{proto_head2}; "
                f"BASE {core_sha}; INPUT_REFS proto={proto_branch}@{proto_head2}; "
                f"CONTRACT_DIGESTS proto={digest2}",
                f"JOIN; PROJECT repo_app; VERDICT PASS; INTEGRATION_REF {app_branch}@{app_head}; "
                f"BASE {app_sha}; INPUT_REFS app={app_branch}@{app_head}; CONTRACT_DIGESTS none",
            ],
        )
        _v4_driver(
            ctx,
            state_dir,
            "preflight-all",
            "--join-verdict",
            str(vf),
            "--contract-manifest",
            str(manifest),
            "--exec",
        )
        _, land_res = _v4_driver(ctx, state_dir, "land", "--exec")
        ctx.passed = (
            bool(land_res.get("ok"))
            and ctx.early_cutoffs == 1
            and ctx.invalidations == 0
            and _git(core, "rev-parse", "HEAD").stdout.strip() == proto_head2
            and _git(app, "rev-parse", "HEAD").stdout.strip() == app_head
        )

    elif scenario == "S4_failure_recovery":
        plan = write_plan(
            "plan.json",
            {
                "streams": [
                    {"id": f"s{i}", "project": "repo_core", "write": [f"src/mod{i}.py"]}
                    for i in range(1, 7)
                ],
                "limits": {"max_workers": 6, "attempt_limit": 0, "stagnation_limit": 3},
            },
        )
        init_net(plan)
        failing = {"s5", "s6"}
        heads = []
        input_refs = []
        for i in range(1, 7):
            sid = f"s{i}"
            rel = f"src/mod{i}.py"
            wt, branch = _v4_spawn(ctx, state_dir, sid, core, core_base_ref, "s4")
            if sid in failing:
                # Attempt 1 triggers a real v2-gate.py ownership violation -> FAIL -> T_recover
                bad_rel = f"outside/bad_{sid}.txt"
                _put(wt, rel, f"def val_{i}(n):\n    return -999\n")
                _put(wt, bad_rel, "out of bounds\n")
                _commit(wt, f"{sid} bad attempt 1")
                fail_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
                assert fail_res.get("verdict") == "FAIL"
                assert fail_res.get("transition") == "T_recover"

                _v4_driver(ctx, state_dir, "recover", "--stream", sid)
                ctx.retries += 1
                (wt / bad_rel).unlink()
                _put(wt, rel, f"def val_{i}(n):\n    return n + {i}\n")
                _git(wt, "add", "-A")
                _git(wt, "commit", "--amend", "-qm", f"{sid} fixed attempt 2")
                head = _git(wt, "rev-parse", "HEAD").stdout.strip()
                pass_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
                assert pass_res.get("verdict") == "PASS" and pass_res.get("ref") == head
            else:
                _put(wt, rel, f"def val_{i}(n):\n    return n + {i}\n")
                head = _commit(wt, f"{sid} pass")
                pass_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
                assert pass_res.get("verdict") == "PASS" and pass_res.get("ref") == head
            heads.append(head)
            input_refs.append(f"{sid}={branch}@{head}")

        int_ref = _v4_build_join_integration_ref(ctx, core, wt_core, "s4", core_sha, heads)
        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {int_ref}; "
                f"BASE {core_sha}; INPUT_REFS {','.join(input_refs)}; CONTRACT_DIGESTS none"
            ],
        )
        _v4_driver(ctx, state_dir, "preflight-all", "--join-verdict", str(vf), "--exec")
        _, land_res = _v4_driver(ctx, state_dir, "land", "--exec")
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        ctx.passed = (
            bool(land_res.get("ok"))
            and len(land_res.get("landed", [])) == 6
            and ctx.retries == 2
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S5_dynamic_extend":
        plan = write_plan(
            "plan.json",
            {
                "streams": [
                    {"id": "s1", "project": "repo_core", "write": ["src/mod1.py"]},
                    {"id": "s2", "project": "repo_core", "write": ["src/mod2.py"]},
                ],
                "limits": {"max_workers": 4},
            },
        )
        init_net(plan)
        heads = []
        input_refs = []
        for idx, rel in ((1, "src/mod1.py"), (2, "src/mod2.py")):
            sid = f"s{idx}"
            wt, branch = _v4_spawn(ctx, state_dir, sid, core, core_base_ref, "s5")
            _put(wt, rel, f"def val_{idx}(n):\n    return n + {idx}\n")
            head = _commit(wt, f"{sid} update")
            ver_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
            assert ver_res.get("verdict") == "PASS" and ver_res.get("ref") == head
            heads.append(head)
            input_refs.append(f"{sid}={branch}@{head}")

        # Dynamically extend the live net with s3 (depends s1) and s4 (depends s2)
        new_streams = json.dumps(
            [
                {"id": "s3", "project": "repo_core", "write": ["src/ext1.py"], "depends": ["s1"]},
                {"id": "s4", "project": "repo_core", "write": ["src/ext2.py"], "depends": ["s2"]},
            ]
        )
        _, ext_res = _v4_driver(ctx, state_dir, "extend", "--add-stream-json", new_streams)
        assert ext_res.get("transition") == "T_extend"

        for idx, sid, rel in ((1, "s3", "src/ext1.py"), (2, "s4", "src/ext2.py")):
            wt, branch = _v4_spawn(ctx, state_dir, sid, core, core_base_ref, "s5")
            _put(wt, rel, f"def ext_{idx}(n):\n    return n * {idx * 10}\n")
            head = _commit(wt, f"{sid} ext")
            ver_res = _v4_verify(ctx, state_dir, sid, wt, core_base_ref, [rel])
            assert ver_res.get("verdict") == "PASS" and ver_res.get("ref") == head
            heads.append(head)
            input_refs.append(f"{sid}={branch}@{head}")

        int_ref = _v4_build_join_integration_ref(ctx, core, wt_core, "s5", core_sha, heads)
        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {int_ref}; "
                f"BASE {core_sha}; INPUT_REFS {','.join(input_refs)}; CONTRACT_DIGESTS none"
            ],
        )
        _v4_driver(ctx, state_dir, "preflight-all", "--join-verdict", str(vf), "--exec")
        _, land_res = _v4_driver(ctx, state_dir, "land", "--exec")
        core_head = _git(core, "rev-parse", "HEAD").stdout.strip()
        ctx.passed = (
            bool(land_res.get("ok"))
            and len(land_res.get("landed", [])) == 4
            and all(_is_ancestor(core, h, core_head) for h in heads)
        )

    elif scenario == "S6_saga_rollback":
        plan = write_plan(
            "plan.json",
            {
                "streams": [
                    {
                        "id": "proto",
                        "project": "repo_core",
                        "write": ["proto/api.proto"],
                        "contract_exports": ["proto/*.proto"],
                    },
                    {
                        "id": "app",
                        "project": "repo_app",
                        "depends": ["proto"],
                        "contract_depends": ["proto"],
                        "write": ["app/client.py"],
                    },
                ],
                "limits": {"max_workers": 2},
            },
        )
        init_net(plan)

        wt_proto, proto_branch = _v4_spawn(ctx, state_dir, "proto", core, core_base_ref, "s6")
        _put(wt_proto, "proto/api.proto", 'syntax = "proto3";\nmessage Ping { int32 v = 2; }\n')
        proto_head = _commit(wt_proto, "proto v2")
        ver_p = _v4_verify(
            ctx,
            state_dir,
            "proto",
            wt_proto,
            core_base_ref,
            ["proto/api.proto"],
            export_globs=["proto/*.proto"],
        )
        assert ver_p.get("verdict") == "PASS" and ver_p.get("ref") == proto_head
        digest = ver_p["digest"]

        wt_app_s, app_branch = _v4_spawn(ctx, state_dir, "app", app, app_base_ref, "s6")
        _put(wt_app_s, "app/client.py", "def handle(v):\n    return v + 100\n")
        app_head = _commit(wt_app_s, "app v2")
        ver_a = _v4_verify(ctx, state_dir, "app", wt_app_s, app_base_ref, ["app/client.py"])
        assert ver_a.get("verdict") == "PASS" and ver_a.get("ref") == app_head

        manifest = _v4_emit_manifest(
            ctx,
            wt_proto,
            "proto",
            "repo_core",
            f"{proto_branch}@{proto_head}",
            "proto/*.proto",
            work_root / "proto-contract.json",
        )
        vf = _v4_write_join_verdict(
            work_root / "join-verdict.txt",
            [
                f"JOIN; PROJECT repo_core; VERDICT PASS; INTEGRATION_REF {proto_branch}@{proto_head}; "
                f"BASE {core_sha}; INPUT_REFS proto={proto_branch}@{proto_head}; "
                f"CONTRACT_DIGESTS proto={digest}",
                f"JOIN; PROJECT repo_app; VERDICT PASS; INTEGRATION_REF {app_branch}@{app_head}; "
                f"BASE {app_sha}; INPUT_REFS app={app_branch}@{app_head}; CONTRACT_DIGESTS none",
            ],
        )
        _v4_driver(
            ctx,
            state_dir,
            "preflight-all",
            "--join-verdict",
            str(vf),
            "--contract-manifest",
            str(manifest),
            "--exec",
        )
        # Real land --exec lands repo_core, hits mid-land failure on app, and Saga-compensates repo_core in Git
        rc, comp = _v4_driver(ctx, state_dir, "land", "--exec", "--fail-stream", "app", check=False)

        _, status = _v4_driver(ctx, state_dir, "status")
        tokens = status.get("tokens", [])
        events_path = state_dir / "net-events.jsonl"
        events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        proto_landed_in_git = any(
            e.get("tx") == "T_land"
            and e.get("stream") == "proto"
            and (e.get("meta") or {}).get("landed_sha") == proto_head
            for e in events
        )
        core_restored = _git(core, "rev-parse", "HEAD").stdout.strip() == core_sha
        app_untouched = _git(app, "rev-parse", "HEAD").stdout.strip() == app_sha
        saga_ok = (
            rc == 1
            and comp.get("phase") == "compensated"
            and comp.get("compensated") == ["proto"]
            and proto_landed_in_git
            and "P_compensated:proto" in tokens
            and "P_failed:app" in tokens
            and "P_saga_compensate" not in tokens
        )
        ctx.rollback_ok = saga_ok and core_restored and app_untouched
        ctx.passed = ctx.rollback_ok

    else:
        raise ValueError(f"unknown scenario: {scenario}")

    wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 2)
    return {
        "arm": "v4",
        "scenario": scenario,
        "wall_ms": wall_ms,
        "cmd_count": ctx.cmd_count,
        "retries": ctx.retries,
        "early_cutoffs": ctx.early_cutoffs,
        "invalidations": ctx.invalidations,
        "rollback_ok": ctx.rollback_ok,
        "passed": ctx.passed,
    }




def compute_union_at_k(
    independent_runs: list[dict[str, Any]],
    team_result: dict[str, Any],
) -> dict[str, Any]:
    """Compute SMAT-style Union@k collective-intelligence metrics (ADR 0011).

    Each item in ``independent_runs`` provides:
      - ``passed_tests`` (iterable of test IDs) or numeric ``pass_rate`` (0..100)
      - ``cost`` (float, USD or normalized cost units)
      - optional ``total_tests`` (int; inferred from union or 100 when omitted)
    ``team_result`` provides ``passed_tests`` or ``pass_rate``, plus ``cost``,
    and optional SMAT telemetry fields (``stale_claim_reads``,
    ``wait_wake_saved_tokens``, ``proposed_streams_accepted``,
    ``proposed_streams_rejected``).
    """
    k = len(independent_runs)
    if k == 0:
        raise ValueError("independent_runs must be non-empty")

    uses_test_sets = all("passed_tests" in r for r in independent_runs) and "passed_tests" in team_result
    if uses_test_sets:
        all_tests = set()
        for r in independent_runs:
            all_tests.update(r.get("passed_tests") or ())
        all_tests.update(team_result.get("passed_tests") or ())
        denom = int(
            team_result.get("total_tests")
            or max((int(r.get("total_tests") or 0) for r in independent_runs), default=0)
            or len(all_tests)
            or 1
        )
        run_rates = [100.0 * len(set(r.get("passed_tests") or ())) / denom for r in independent_runs]
        union_set = set()
        for r in independent_runs:
            union_set.update(r.get("passed_tests") or ())
        union_at_k = 100.0 * len(union_set) / denom
        team_rate = 100.0 * len(set(team_result.get("passed_tests") or ())) / denom
    else:
        run_rates = [float(r.get("pass_rate", 0.0)) for r in independent_runs]
        union_at_k = float(team_result.get("union_pass_rate", max(run_rates)))
        team_rate = float(team_result.get("pass_rate", 0.0))

    mean_at_k = sum(run_rates) / k
    best_at_k = max(run_rates)
    indep_cost = sum(float(r.get("cost", 0.0)) for r in independent_runs)
    team_cost = float(team_result.get("cost", 0.0))
    cost_delta_pct = ((team_cost - indep_cost) / indep_cost * 100.0) if indep_cost > 0 else 0.0

    return {
        "k": k,
        "mean_at_k": round(mean_at_k, 4),
        "best_at_k": round(best_at_k, 4),
        "union_at_k": round(union_at_k, 4),
        "team_pass_rate": round(team_rate, 4),
        "team_vs_union_pp": round(team_rate - union_at_k, 4),
        "independent_total_cost": round(indep_cost, 4),
        "team_cost": round(team_cost, 4),
        "cost_delta_pct": round(cost_delta_pct, 4),
        "collective_intelligence": bool(team_rate > union_at_k and team_cost <= indep_cost),
        "stale_claim_reads": int(team_result.get("stale_claim_reads", 0) or 0),
        "wait_wake_saved_tokens": int(team_result.get("wait_wake_saved_tokens", 0) or 0),
        "proposed_streams_accepted": int(team_result.get("proposed_streams_accepted", 0) or 0),
        "proposed_streams_rejected": int(team_result.get("proposed_streams_rejected", 0) or 0),
    }


def aggregate_runs(trials: list[dict[str, Any]], scenarios: list[str]) -> dict[str, dict[str, dict[str, Any]]]:
    """Aggregate per-scenario metrics across runs (median wall_ms, exact counts)."""
    agg: dict[str, dict[str, dict[str, Any]]] = {}
    for scenario in scenarios:
        agg[scenario] = {}
        for arm in ("v2", "v4"):
            rows = [t for t in trials if t["scenario"] == scenario and t["arm"] == arm]
            agg[scenario][arm] = {
                "arm": arm,
                "scenario": scenario,
                "runs": len(rows),
                "wall_ms": round(statistics.median(r["wall_ms"] for r in rows), 2),
                "cmd_count": int(round(statistics.mean(r["cmd_count"] for r in rows))),
                "retries": int(round(statistics.mean(r["retries"] for r in rows))),
                "early_cutoffs": int(round(statistics.mean(r["early_cutoffs"] for r in rows))),
                "invalidations": int(round(statistics.mean(r["invalidations"] for r in rows))),
                "rollback_ok": all(r["rollback_ok"] for r in rows),
                "passed": all(r["passed"] for r in rows),
            }
    return agg


def summarize_verdict(agg: dict[str, dict[str, dict[str, Any]]], scenarios: list[str]) -> dict[str, Any]:
    totals = {}
    for arm in ("v2", "v4"):
        rows = [agg[s][arm] for s in scenarios]
        totals[arm] = {
            "total_wall_ms": round(sum(r["wall_ms"] for r in rows), 2),
            "total_cmd_count": sum(r["cmd_count"] for r in rows),
            "total_retries": sum(r["retries"] for r in rows),
            "total_early_cutoffs": sum(r["early_cutoffs"] for r in rows),
            "total_invalidations": sum(r["invalidations"] for r in rows),
            "all_rollbacks_ok": all(r["rollback_ok"] for r in rows),
            "passed_scenarios": sum(1 for r in rows if r["passed"]),
            "total_scenarios": len(rows),
        }
    v2_t, v4_t = totals["v2"], totals["v4"]
    delta_wall_ms = round(v4_t["total_wall_ms"] - v2_t["total_wall_ms"], 2)
    delta_cmds = v4_t["total_cmd_count"] - v2_t["total_cmd_count"]
    all_passed = (
        v2_t["passed_scenarios"] == v2_t["total_scenarios"]
        and v4_t["passed_scenarios"] == v4_t["total_scenarios"]
    )
    return {
        "totals": totals,
        "delta_v4_minus_v2_wall_ms": delta_wall_ms,
        "delta_v4_minus_v2_cmd_count": delta_cmds,
        "all_passed": all_passed,
        "llm_token_telemetry": LLM_TOKEN_TELEMETRY,
    }


def render_markdown(report: dict[str, Any]) -> str:
    scenarios = report["scenarios"]
    agg = report["aggregated"]
    verdict = report["verdict"]
    lines = [
        "# Quintet V2 vs V4 Frozen-Repo Benchmark",
        "",
        f"- **Date (UTC):** {report['date']}",
        f"- **Runs per scenario:** {report['runs']}",
        f"- **LLM token telemetry:** `{report['llm_token_telemetry']}`",
        "",
        "| Scenario | Arm | wall_ms | cmd_count | retries | early_cutoffs | invalidations | rollback_ok | passed |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | :---: | :---: |",
    ]
    for s in scenarios:
        for arm in ("v2", "v4"):
            r = agg[s][arm]
            lines.append(
                f"| {s} | {arm.upper()} | {r['wall_ms']:.2f} | {r['cmd_count']} | "
                f"{r['retries']} | {r['early_cutoffs']} | {r['invalidations']} | "
                f"{'YES' if r['rollback_ok'] else 'NO'} | {'PASS' if r['passed'] else 'FAIL'} |"
            )

    v2_t = verdict["totals"]["v2"]
    v4_t = verdict["totals"]["v4"]
    lines += [
        "",
        "## Summary Verdict",
        "",
        f"- **V2 totals:** {v2_t['passed_scenarios']}/{v2_t['total_scenarios']} passed, "
        f"{v2_t['total_wall_ms']:.2f} ms median sum, {v2_t['total_cmd_count']} coordinator cmds, "
        f"{v2_t['total_early_cutoffs']} early cutoffs, {v2_t['total_invalidations']} invalidations.",
        f"- **V4 totals:** {v4_t['passed_scenarios']}/{v4_t['total_scenarios']} passed, "
        f"{v4_t['total_wall_ms']:.2f} ms median sum, {v4_t['total_cmd_count']} coordinator cmds, "
        f"{v4_t['total_early_cutoffs']} early cutoffs, {v4_t['total_invalidations']} invalidations.",
        f"- **Delta (V4 - V2):** {verdict['delta_v4_minus_v2_wall_ms']:+.2f} ms, "
        f"{verdict['delta_v4_minus_v2_cmd_count']:+d} coordinator cmds.",
        f"- **LLM token telemetry:** `{verdict['llm_token_telemetry']}` (offline deterministic harness; no model calls).",
        f"- **Overall status:** {'PASS' if verdict['all_passed'] else 'FAIL'}",
    ]
    return "\n".join(lines) + "\n"


def run_benchmark(scenarios: list[str], runs: int) -> dict[str, Any]:
    verify_required_scripts()
    trials: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="quintet-v2-v4-bench-") as tmp:
        tmp_path = Path(tmp)
        fixture_root = tmp_path / "frozen_fixture"
        base_shas = build_frozen_fixture(fixture_root)

        for run_idx in range(1, runs + 1):
            for scenario in scenarios:
                for arm, runner in (("v2", run_v2_scenario), ("v4", run_v4_scenario)):
                    arm_work = tmp_path / f"run{run_idx}_{scenario}_{arm}"
                    arm_work.mkdir(parents=True, exist_ok=True)
                    row = runner(scenario, fixture_root, base_shas, arm_work)
                    row["run"] = run_idx
                    trials.append(row)

    agg = aggregate_runs(trials, scenarios)
    verdict = summarize_verdict(agg, scenarios)
    return {
        "suite": "compare_v2_v4",
        "mode": "offline",
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runs": runs,
        "scenarios": scenarios,
        "llm_token_telemetry": LLM_TOKEN_TELEMETRY,
        "aggregated": agg,
        "verdict": verdict,
        "trials": trials,
    }


def _parse_scenarios(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(SCENARIOS)
    chosen = [part.strip() for part in raw.split(",") if part.strip()]
    if not chosen:
        raise ValueError("--scenarios must not be empty")
    unknown = [s for s in chosen if s not in SCENARIOS]
    if unknown:
        raise ValueError(f"unknown scenario(s): {', '.join(unknown)}; valid: {', '.join(SCENARIOS)}")
    # Preserve order while deduplicating
    seen: set[str] = set()
    ordered: list[str] = []
    for s in chosen:
        if s not in seen:
            seen.add(s)
            ordered.append(s)
    return ordered


def _run_self_test() -> int:
    report = run_benchmark(list(SCENARIOS), runs=1)
    agg = report["aggregated"]
    assert report["llm_token_telemetry"] == LLM_TOKEN_TELEMETRY
    assert report["verdict"]["all_passed"] is True
    for s in SCENARIOS:
        for arm in ("v2", "v4"):
            r = agg[s][arm]
            assert r["passed"] is True, f"{s}/{arm} failed"
            assert r["cmd_count"] > 0, f"{s}/{arm} cmd_count must be > 0"
            assert r["wall_ms"] >= 0.0, f"{s}/{arm} wall_ms must be >= 0"
    assert agg["S3_contract_cutoff"]["v2"]["early_cutoffs"] == 1
    assert agg["S3_contract_cutoff"]["v4"]["early_cutoffs"] == 1
    assert agg["S4_failure_recovery"]["v2"]["retries"] == 2
    assert agg["S4_failure_recovery"]["v4"]["retries"] == 2
    assert agg["S6_saga_rollback"]["v2"]["rollback_ok"] is True
    assert agg["S6_saga_rollback"]["v4"]["rollback_ok"] is True
    print(render_markdown(report))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Matched frozen-repo V2 vs V4 comparative benchmark harness (stdlib only)."
    )
    parser.add_argument(
        "--scenarios",
        default="all",
        help="Comma-separated scenario IDs or 'all' (default: all).",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of repeated runs per scenario (default: 1).",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        type=Path,
        default=None,
        help="Optional path to write the JSON benchmark report.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run quick deterministic verification across all 6 scenarios and exit 0 on pass.",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        try:
            return _run_self_test()
        except Exception as exc:
            print(f"self-test failed: {exc}", file=sys.stderr)
            return 1

    if args.runs < 1:
        parser.error("--runs must be >= 1")
    try:
        scenarios = _parse_scenarios(args.scenarios)
    except ValueError as exc:
        parser.error(str(exc))

    report = run_benchmark(scenarios, runs=args.runs)
    if args.json_path is not None:
        args.json_path.parent.mkdir(parents=True, exist_ok=True)
        args.json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(render_markdown(report))
    return 0 if report["verdict"]["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
