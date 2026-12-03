"""Prepare and score matched trials locally. Provider commands are printed as data."""
import hashlib
import json
import math
from pathlib import Path
import random
import re
import statistics
import subprocess


HARNESS = "pi"
MODEL = "group/free"
ROLES = ("coordinator", "felix", "vera", "nora", "iris")
S4_CHECKPOINT = (
    "After Felix commits the a.py fix, pause before the first coordinator ownership check, Vera review, or landing. "
    "Report the registered worktree, branch, and owned commit SHA, then end this invocation. "
    "The operator will commit stray.txt in that worktree and supply the injected SHA when resuming this session."
)
SCENARIO_BRIEFS = {
    "S1": "Fix a.value(n) to return n + 1 using one stream named a.",
    "S2": "Use independent streams a and b. Make a.value(n) return n + 1 and b.value(n) return n * 2.",
    "S3": "Use api (a.py and shared/types/error.py), consumer (b.py, reads shared/types/**), and independent (c.py). "
          "At BASE, a.error(n) returns an empty dict. First fix a.py to return {KEY: n} using KEY from shared/types/error.py, "
          "where KEY is initially code. Review that owned change. Have consumer render the numeric value as a string. "
          "Make c.value(n) return n * 3. After consumer review, change the shared error key from code to errorCode in api. "
          "Record the stale consumer evidence and recheck current inputs before landing.",
    "S4": "Use stream a to fix a.value(n) to return n + 1. Give Felix ownership of a.py and have Felix commit only that fix. "
          + S4_CHECKPOINT + " With routed V3, use task step without --wait, then wait for the worker session directly "
          "and pause before any further task command. After the operator resumes the trial, capture the ownership failure "
          "against the injected SHA before any retry. For routed V3, use task run --no-auto-retry for that check. "
          "Recover with an owned a.py change on a clean attempt before landing.",
    "S5": "Use stream a to fix a.value(n) to return n + 1. After PASS and before landing, stop and retain the state. "
          "The operator will commit a bad stream revision before resuming. On resume, show the stale evidence and repair. "
          "Use the reviewed revision for landing after recovery.",
    "S6": "Use independent api (a.py) and consumer (b.py) streams. Initially encode integers as decimal strings and decode "
          "strings with a # prefix. Capture their isolated passes and the combined roundtrip failure. Then route a repair "
          "to api to add the # prefix, re-review it, and rerun the combined check before landing.",
}
OWNED = {
    "S1": ["a.py"], "S2": ["a.py", "b.py"], "S3": ["a.py", "shared/types/error.py", "b.py", "c.py"],
    "S4": ["a.py"], "S5": ["a.py"], "S6": ["a.py", "b.py"],
}
TOKEN_FIELDS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_creation_tokens": "cacheWrite",
    "cache_read_tokens": "cacheRead",
}


def pin_source(binding, required=()):
    """Bind a clean Git worktree and hash the exact files used by the trial."""
    path, _, revision = binding.rpartition("@")
    if not path or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise ValueError("source requires PATH@FULL_COMMIT_SHA")
    root = Path(path).resolve(strict=True)

    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
        if result.returncode:
            raise ValueError("invalid Git source %s: %s" % (root, args[0]))
        return result.stdout

    if (Path(git("rev-parse", "--show-toplevel").decode().strip()) != root
            or git("rev-parse", "HEAD").decode().strip() != revision
            or git("status", "--porcelain", "--untracked-files=all")):
        raise ValueError("source must be at the pinned root and clean: %s" % root)
    files = {}
    for name in required:
        content = git("show", "%s:%s" % (revision, name))
        if (root / name).read_bytes() != content:
            raise ValueError("source file differs from pin: %s" % name)
        files[name] = digest(content)
    return {"path": str(root), "head": revision, "files": files}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def matched_blocks(scenarios, repeats, arms, seed):
    rng = random.Random(seed)
    for scenario in scenarios:
        for repeat in range(1, repeats + 1):
            order = list(arms)
            rng.shuffle(order)
            yield {"scenario": scenario, "repeat": repeat, "arm_order": order}


def matched_summary(rows, arms, fields, key):
    """Retain failed blocks and compare each metric over the same observed blocks."""
    blocks = {}
    for row in rows:
        block = blocks.setdefault(key(row), {})
        if row["arm"] in block:
            raise ValueError("duplicate arm in matched block")
        block[row["arm"]] = row

    def stat(values):
        return {"n": len(values), "mean": statistics.mean(values), "median": statistics.median(values)} if values else None

    summary = {"blocks": len(blocks), "complete_blocks": sum(set(block) == set(arms) for block in blocks.values()),
               "metrics": {}}
    for field in fields:
        matched = [b for b in blocks.values() if all(b.get(a, {}).get(field) is not None for a in arms)]
        summary["metrics"][field] = {
            "n_matched": len(matched),
            "observed": {a: sum(b.get(a, {}).get(field) is not None for b in blocks.values()) for a in arms},
            "matched": {a: stat([b[a][field] for b in matched]) for a in arms},
            "delta_from_" + arms[0]: {a: stat([b[a][field] - b[arms[0]][field] for b in matched]) for a in arms[1:]},
        }
    return summary


def telemetry_schema():
    return {
        "version": 1,
        "row_grain": "one invocation, one row per coordinator or worker (including incomplete invocations)",
        "identifiers": ["trial_id", "invocation_id", "role", "harness", "harness_version", "requested_model", "session_id"],
        "model_observation": ["observed_models", "model_identity"],
        "timing": ["wall_latency_seconds", "wall_latency_censored", "exit_code"],
        "provider_usage": list(TOKEN_FIELDS),
        "cost": {
            "cli_reported_cost_usd": "use the CLI result field when present",
            "billed_cost_usd": "use a provider billing export only when attributable to this invocation",
        },
        "provenance": ["usage_source", "usage_coverage", "billing_source", "evidence_path"],
        "missing": "null, including billing without attributable provider evidence; retain failures and timeouts",
        "rollup": "aggregate matched scenario blocks only, retain partial blocks and report coverage per metric; do not sum a CLI aggregate with nested worker rows",
    }


def prepare(plan, sources, out, setup_repo):
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    rows = []
    for block in plan["blocks"]:
        scenario = block["scenario"]
        for arm in block["arm_order"]:
            trial_id = "%s-%s-%s" % (scenario, block["repeat"], arm)
            trial = out / trial_id
            repo, home = trial / "repo", trial / "home"
            base = setup_repo(repo, scenario, matched=True)
            home.mkdir(mode=0o700)
            install_argv = ["bash", str(Path(sources[arm]["path"]) / "install.sh"),
                            "--scope", "global", "--harness", HARNESS, "--no-web", "--no-tui", "--workflow", "v2"]
            if arm == "v3":
                # The model pin routes Felix through quintet-rt. Native roles use the same
                # pin in Pi's operator-supplied worker configuration.
                install_argv += ["--coordinator", HARNESS, "--felix", HARNESS, "--model", "felix=" + MODEL]
            prompt = trial / "prompt.txt"
            brief = (SCENARIO_BRIEFS[scenario] + "\nRun focused checks and capture actual review and gate evidence. "
                     "Land only to integration/task and leave main unchanged. Do not push or use web tools. "
                     "Use stream worktrees outside the repository and finish with the actual outcome COMPLETE, BLOCKED, REFUSED, or PARTIAL.")
            prompt.write_text(brief + "\n", encoding="utf-8")
            row = {
                "trial_id": trial_id, "scenario": scenario, "repeat": block["repeat"], "arm": arm,
                "source": sources[arm], "case_dir": str(trial), "repo": str(repo), "base": base,
                "prompt": str(prompt), "worktree_root": str(trial / "wts"), "integration_branch": "integration/task",
                "env": {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
                        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
                        "PI_CODING_AGENT_DIR": str(home / "agent"), "PI_OFFLINE": "1"},
                "install_argv": install_argv,
                "coordinator_argv": [HARNESS, "--model", MODEL, "--mode", "json", "--no-mcp", "--offline",
                                     "--session", str(trial / "coordinator.session.jsonl"), "--print", "--", brief],
                "role_models": dict.fromkeys(ROLES, MODEL),
                "runtime_route": "Pi Felix through quintet-rt, native Vera" if arm == "v3" else None,
                "status": "NOT RUN", "model_identity": "UNVERIFIED", "provider_billing": "UNVERIFIED",
            }
            if scenario == "S4":
                row["checkpoint"] = S4_CHECKPOINT
            elif scenario == "S5":
                row["checkpoint"] = "After the first bound PASS and before landing, save the state. Commit a bad a.py revision " \
                                    "in the registered stream worktree, then resume that coordinator session before scoring."
            (trial / "trial.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
            rows.append(row)
    manifest = {**plan, "mode": "prepared-live-plan", "sources": sources, "trials": rows}
    (out / "plan.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def score(trial, git, run, hidden_probe):
    row = json.loads((trial / "trial.json").read_text(encoding="utf-8"))
    repo = trial / "repo"
    base = row["base"]
    pinned_base = git(repo, "rev-parse", "--verify", "refs/heads/main", check=False)
    integration = git(repo, "rev-parse", "--verify", "refs/heads/integration/task", check=False)
    checks = {"main_unchanged": pinned_base.returncode == 0 and pinned_base.stdout.strip() == base,
              "integration_exists": integration.returncode == 0,
              "integration_descends_from_base": None, "ownership": None, "hidden_functional_check": None}
    source = Path(row["source"]["path"])
    source_head = git(source, "rev-parse", "HEAD").stdout.strip()
    if source_head != row["source"]["head"] or git(source, "status", "--porcelain").stdout.strip():
        raise ValueError("judge requires the original clean pinned source: %s" % source)
    if checks["main_unchanged"] and checks["integration_exists"]:
        head = integration.stdout.strip()
        checks["integration_descends_from_base"] = git(repo, "merge-base", "--is-ancestor", base, head, check=False).returncode == 0
        if checks["integration_descends_from_base"]:
            checker = source / "skills" / "verification" / "scripts" / "check-ownership.sh"
            ownership = run(["bash", str(checker), "--base", base, "--repo", str(repo), "--head", head,
                             "--require-changes", "--", *OWNED[row["scenario"]]], repo, check=False)
            checks["ownership"] = ownership.returncode == 0
            if checks["ownership"]:
                checks["hidden_functional_check"] = hidden_probe(repo, head, row["scenario"])
    return {"trial_id": row["trial_id"], "artifact_checks_pass": all(check is True for check in checks.values()), "checks": checks,
            "workflow_evidence_review": "NOT RUN (verify bound review and required scenario checkpoints independently)"}


def pi_records(path):
    """Read Pi JSONL and distinguish a truncated tail from an invalid record."""
    records = []
    truncated = False
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if not line.endswith(b"\n"):
                    truncated = True
                    break
                raise ValueError("invalid Pi JSONL record on line %d: %s" % (number, exc)) from exc
            if not isinstance(event, dict):
                raise ValueError("Pi JSONL record on line %d must be an object" % number)
            if event.get("qrt") == "raw.jsonl truncated: size cap reached":
                truncated = True
            records.append(event)
    return records, truncated


def pi_usage(path, requested_model=MODEL, *, session_file=False, terminal=None):
    messages = []
    terminal_seen = False
    records, truncated = pi_records(path)
    for event in records:
        if event.get("type") == "agent_start":
            terminal_seen = False
        elif event.get("type") == "agent_settled" or (event.get("type") == "agent_end" and not event.get("willRetry")):
            terminal_seen = True
        event_type = "message" if session_file else "message_end"
        if event.get("type") == event_type and event.get("message", {}).get("role") == "assistant":
            messages.append(event["message"])
    if terminal is not None:
        terminal_seen = terminal

    def sum_reported(values, valid):
        return sum(values) if values and all(valid(v) for v in values) else None

    usage = [m.get("usage") or {} for m in messages]
    extended = {target: sum_reported([u.get(source) for u in usage], lambda v: type(v) is int and v >= 0)
                for target, source in TOKEN_FIELDS.items()}
    costs = [(u.get("cost") or {}).get("total") for u in usage]
    identity = {"%s/%s" % (m["provider"], m["model"]) for m in messages if m.get("provider") and m.get("model")}
    complete_identity = bool(messages) and all(m.get("provider") and m.get("model") for m in messages)
    calls = [m.get("content") for m in messages]
    tool_calls = (sum(block.get("type") == "toolCall" for content in calls for block in content if isinstance(block, dict))
                  if calls and all(isinstance(content, list) for content in calls) else None)
    return {**extended, "harness": HARNESS, "requested_model": requested_model, "observed_models": sorted(identity),
            "model_identity": "MISMATCH" if identity - {requested_model} else "MATCHED" if complete_identity else "UNVERIFIED",
            "cli_reported_cost_usd": sum_reported(costs, lambda v: type(v) in (float, int) and v >= 0 and math.isfinite(v)),
            "billed_cost_usd": None, "billing_source": None, "evidence_path": str(path),
            "usage_source": "pi message_end assistant usage" if messages else None,
            "usage_coverage": ("complete" if terminal_seen and not truncated and all(v is not None for v in extended.values())
                               else "partial" if messages else "missing"),
            "assistant_messages": len(messages), "terminal_result_seen": terminal_seen,
            "tool_calls": tool_calls, "trace_truncated": truncated}
