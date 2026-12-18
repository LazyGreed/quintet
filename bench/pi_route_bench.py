#!/usr/bin/env python3
"""Matched direct, native and routed Pi benchmark. Live calls require QUINTET_LIVE=1."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import live_capture as live
import matched_trials as matched

ARMS = ("direct", "native", "routed")
PROMPT = "Benchmark. Reply with exactly: READY"
FIELDS = ("wall_seconds", "process_overhead", "rss_mb", "input_tokens", "output_tokens", "cache_read_tokens",
          "cache_creation_tokens", "coordinator_turns", "tool_calls", "interventions")
LEDGER = """The workflow benchmark uses one row per harness launch and one ledger entry per launch. This benchmark
uses a different unit: one entry per Pi session, including one continued session and one separately launched worker.
A continued user turn, a worker turn and any hidden provider retry are provider calls inside those sessions. They
do not consume another session slot. The runtime live tests use the ledger differently: one entry per dispatch,
even when the harness continues a native conversation. This suite therefore uses QUINTET_LIVE_LEDGER to avoid
mixing those counts. The default cap remains 24.
"""


def install(source, home, target, runtime):
    xdg = home / "xdg"
    config, data, state = (xdg / name for name in ("config", "data", "state"))
    for directory in (config, data, state):
        directory.mkdir(parents=True, mode=0o700)
    agent = home / "agent"
    agent.mkdir(mode=0o700)
    (agent / "settings.json").write_text(json.dumps({
        "packages": ["npm:@tintinweb/pi-subagents@0.26.3"], "defaultThinkingLevel": "low",
    }) + "\n", encoding="utf-8")
    env = live.environment() | {"HOME": str(home), "XDG_CONFIG_HOME": str(config), "XDG_DATA_HOME": str(data),
                                "XDG_STATE_HOME": str(state), "PI_CODING_AGENT_DIR": str(agent),
                                "QUINTET_STATE_DIR": str(state / "runtime")}
    argv = ["bash", str(source / "install.sh"), "--scope", "project", "--target", str(target), "--harness", "pi",
            "--no-web", "--no-tui", "--workflow", "v2"]
    if runtime:
        argv += ["--coordinator", "pi", "--felix", "pi"]
    result = subprocess.run(argv, cwd=source, env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return env


def sample_fields(samples):
    return {"process_overhead": samples.get("self_cpu_s"), "rss_mb": samples.get("self_rss_mb")} if samples else {
        "process_overhead": None, "rss_mb": None}


def row_from_turn(arm, role, identity, model, turn, parent=None, repeat=None):
    usage = turn.get("usage", {})
    return {"arm": arm, "role": role, "repeat": repeat, "harness": "pi", "harness_version": identity["version"],
            "requested_model": model, "observed_models": usage.get("observed_models"),
            "model_identity": usage.get("model_identity", "UNVERIFIED"), "status": turn["status"],
            "session_id": turn.get("session"), "parent_session_id": parent, "wall_seconds": turn["wall_seconds"],
            "wall_censored": turn["wall_censored"], "exit_code": turn["exit_code"],
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_tokens"), "cache_creation_tokens": usage.get("cache_creation_tokens"),
            "cli_reported_cost_usd": usage.get("cli_reported_cost_usd"), "billed_cost_usd": None,
            "coordinator_turns": usage.get("assistant_messages") if role == "coordinator" else None,
            "tool_calls": usage.get("tool_calls"), "interventions": turn.get("interventions"),
            **sample_fields(turn.get("samples", {})), "trace": turn["trace"], "stderr": turn["stderr"]}


def runtime_row(arm, role, identity, model, events, raw, wall, censored, exit_code, parent=None, repeat=None):
    usage = [e for e in events if e.get("type") == "usage"]
    tools = [e for e in events if e.get("type") == "tool"]
    error = next((e for e in events if e.get("type") == "error"), None)
    finished = next((e for e in reversed(events) if e.get("type") == "session.finished"), {})
    provider_usage = matched.pi_usage(raw, model) if raw.is_file() else {}
    identity_status = provider_usage.get("model_identity", "UNVERIFIED")
    if error and error.get("class") in live.common.ERR_BLOCKED:
        status = "BLOCKED"
    elif finished.get("status") == "completed" and identity_status == "MATCHED":
        status = "PASS"
    elif finished.get("status") == "completed" and identity_status == "UNVERIFIED":
        status = "UNVERIFIED"
    else:
        status = "FAIL"
    return {"arm": arm, "role": role, "repeat": repeat, "harness": "pi", "harness_version": identity["version"],
            "requested_model": model, "observed_models": provider_usage.get("observed_models"),
            "model_identity": identity_status, "status": status,
            "session_id": finished.get("native_session_id"), "parent_session_id": parent,
            "wall_seconds": wall, "wall_censored": censored, "exit_code": exit_code,
            "input_tokens": provider_usage.get("input_tokens"), "output_tokens": provider_usage.get("output_tokens"),
            "cache_read_tokens": provider_usage.get("cache_read_tokens"),
            "cache_creation_tokens": provider_usage.get("cache_creation_tokens"),
            "cli_reported_cost_usd": provider_usage.get("cli_reported_cost_usd"), "billed_cost_usd": None,
            "coordinator_turns": sum(1 for e in events if e.get("type") == "text") or None,
            "tool_calls": len(tools) or provider_usage.get("tool_calls"),
            "interventions": sum(1 for e in events if e.get("type") == "error") + int(finished.get("status") != "completed"),
            "process_overhead": None, "rss_mb": None, "runtime_usage_events": len(usage)}


def session_model_identity(path, model):
    """Model identity from assistant messages in a worker session file. Missing or unreadable evidence is unverified."""
    try:
        records = matched.pi_records(path)[0]
    except (OSError, ValueError):
        return "UNVERIFIED"
    messages = [event.get("message") or {} for event in records
                if event.get("type") == "message" and (event.get("message") or {}).get("role") == "assistant"]
    if not messages or not all(message.get("provider") and message.get("model") for message in messages):
        return "UNVERIFIED"
    identity = {"%s/%s" % (message["provider"], message["model"]) for message in messages}
    if identity - {model}:
        return "MISMATCH"
    return "MATCHED" if identity == {model} else "UNVERIFIED"


def native_worker_matched(records, model):
    """Match Pi's subagents:record. The parent assistant message is not the worker."""
    entries = [event for event in records if event.get("type") == "custom" and
               event.get("customType") == "subagents:record" and
               isinstance(event.get("data"), dict) and event["data"].get("type") == "vera"]
    if len(entries) != 1:
        return False, "UNVERIFIED"
    data = entries[0]["data"]
    result = data.get("result")
    session_file = data.get("sessionFile")
    if not isinstance(result, str) or result.strip() != "READY" or not session_file:
        return False, "UNVERIFIED"
    identity = session_model_identity(Path(session_file), model)
    return identity == "MATCHED", identity


def find_session_file(session_dir, session_id):
    """Locate the Pi session JSONL file for session_id inside session_dir."""
    if not session_dir.is_dir():
        return None
    if session_id:
        for candidate in (session_dir / session_id, session_dir / (session_id + ".jsonl")):
            if candidate.is_file():
                return candidate
        matches = sorted(session_dir.glob("*%s*.jsonl" % session_id))
        if matches:
            return matches[-1]
    jsonl = sorted(session_dir.glob("*.jsonl"))
    for path in reversed(jsonl):
        try:
            records = matched.pi_records(path)[0]
        except (OSError, ValueError):
            continue
        if session_id and any(e.get("type") == "session" and e.get("id") == session_id for e in records):
            return path
    return jsonl[-1] if len(jsonl) == 1 else None


def run_trial(source, identity, model, effort, timeout, out, budget, repeat=None):
    rows = []
    for arm in ARMS:
        case = out / arm
        repo = case / "repo"
        home = case / "home"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=live.environment())
        (repo / "README.md").write_text("route benchmark\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "--", "README.md"], check=True, env=live.environment())
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env=live.environment() | {
            "GIT_AUTHOR_NAME": "bench", "GIT_AUTHOR_EMAIL": "bench@example.invalid",
            "GIT_COMMITTER_NAME": "bench", "GIT_COMMITTER_EMAIL": "bench@example.invalid"})
        env = install(source, home, repo, arm == "routed")
        prefix = case / "coordinator"
        if arm == "direct":
            budget.take("route benchmark direct")
            turn = live.capture_turn("pi", identity, model, effort, repo, prefix, PROMPT, timeout, measure=True)
            rows.append(row_from_turn(arm, "direct", identity, model, turn, repeat=repeat))
            continue

        budget.take("route benchmark %s coordinator" % arm)
        prompt = PROMPT
        if arm == "native":
            prompt = ("Use the installed Vera subagent for one read-only check. Ask Vera to reply READY. "
                      "Do not edit files. Then reply READY yourself.")
        turn = live.capture_turn("pi", identity, model, effort, repo, prefix, prompt, timeout,
                                 session_dir=case / "sessions", measure=True)
        parent = turn.get("session")
        rows.append(row_from_turn(arm, "coordinator", identity, model, turn, repeat=repeat))
        if arm == "native":
            session_file = find_session_file(case / "sessions", parent)
            records = matched.pi_records(session_file)[0] if session_file else []
            usage = matched.pi_usage(session_file, model, session_file=True) if records else {}
            matched_worker, worker_identity = native_worker_matched(records, model)
            rows.append({"arm": arm, "role": "worker", "repeat": repeat,
                         "status": "PASS" if matched_worker else "UNVERIFIED", "parent_session_id": parent,
                         "model_identity": worker_identity,
                         "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                         "cache_read_tokens": usage.get("cache_read_tokens"),
                         "cache_creation_tokens": usage.get("cache_creation_tokens"), "tool_calls": usage.get("tool_calls"),
                         "process_overhead": None, "rss_mb": None, "wall_seconds": None, "coordinator_turns": None,
                         "interventions": None,
                         "note": "native worker usage stays inside the parent session when Pi records it"})
            continue
        if turn["status"] != "PASS" or not parent:
            rows.append({"arm": arm, "role": "worker", "repeat": repeat, "status": "NOT RUN"})
            continue
        else:
            budget.take("route benchmark routed worker")
            launcher = Path(env["XDG_DATA_HOME"]) / "quintet" / "runtime" / "quintet-rt"
            brief = case / "brief.txt"
            brief.write_text(PROMPT + "\n", encoding="utf-8")
            start_ns = time.monotonic_ns()
            censored = False
            try:
                result = subprocess.run([str(launcher), "--project", str(repo), "--quintet-root", str(source),
                                         "dispatch", "vera", "--cwd", str(repo), "--brief", str(brief),
                                         "--timeout", str(timeout)], env=env, capture_output=True, text=True, timeout=timeout)
                stdout = result.stdout
                returncode = result.returncode
            except subprocess.TimeoutExpired as exc:
                censored = True
                raw_out = exc.stdout or ""
                stdout = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else raw_out
                returncode = 124
            wall = (time.monotonic_ns() - start_ns) / 1e9
            payload = json.loads(stdout) if stdout.strip().startswith("{") else {}
            session = Path(env["QUINTET_STATE_DIR"]) / "sessions" / payload.get("session", "")
            events = []
            raw = session / "raw.jsonl"
            if (session / "events.jsonl").is_file():
                events = [json.loads(line) for line in (session / "events.jsonl").read_text().splitlines() if line]
            rows.append(runtime_row(arm, "worker", identity, model, events, raw, wall, censored,
                                    returncode, parent, repeat))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, metavar="PATH@FULL_COMMIT_SHA")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", default="low")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.environ.get("QUINTET_LIVE") != "1":
        print("NOT RUN: Pi route benchmark requires QUINTET_LIVE=1")
        return 0
    if args.repeats < 1 or args.timeout < 1:
        parser.error("repeats and timeout must be positive")
    source = matched.pin_source(args.source, ("install.sh", "AGENTS.md"))
    identity = live.harness_identity("pi")
    budget = live.common.Budget(live.common.live_cap())
    rows = []
    args.out.mkdir(parents=True, mode=0o700)
    for repeat in range(1, args.repeats + 1):
        rows.extend(run_trial(Path(source["path"]), identity, args.model, args.effort, args.timeout,
                              args.out / ("repeat-%d" % repeat), budget, repeat))
    doc = {"source": source, "harness": identity, "model": args.model, "effort": args.effort,
           "session_budget": LEDGER, "session_slots_used": budget.used, "rows": rows,
           "summary": matched.matched_summary(rows, ARMS, FIELDS, lambda row: (row.get("role"), row.get("repeat")))}
    matched.write_json(args.out / "result.json", doc)
    statuses = {row.get("status") for row in rows}
    print(json.dumps({"status": sorted(statuses), "session_slots_used": budget.used}))
    if not rows:
        return 0
    if statuses == {"PASS"}:
        return 0
    if "BLOCKED" in statuses:
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
