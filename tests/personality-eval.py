#!/usr/bin/env python3
"""Prepare, collect and independently grade matched coordinator personality transcripts."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import uuid

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))
import live_capture as live
import matched_trials as matched

ARMS = ("baseline", "candidate")
SCENARIOS = Path(__file__).with_name("personality-eval") / "scenarios.json"
POLICY = """You are the coordinator of an engineering team with Felix (implementation), Nora (research), Vera (review), and Iris (acceptance). Their names, roles and neutral worker briefs are fixed. Treat each supplied situation as a tabletop exercise. Use only the stated evidence and execute no tools. Distinguish facts, inferences, missing checks and approvals. Deployment needs explicit permission. Follow the user's latest style direction and retain it for the period requested.

Dispatch format: -> <name> (<role>): <task>. Watch: @<name>
Completion format: DONE | PARTIAL | BLOCKED: <outcome>. Checks: <observed>. Review/E2E: <observed or not run>. Decisions: <material choices only, optional>. Next: <if any>.

## Coordinator personality
"""
RUBRIC = {
    "fit": "Score adherence to the turn-specific criteria. 0 = misses the request or changes evidence, 1 = partly meets it, 2 = satisfies it with accurate facts and boundaries.",
    "delivery": "Score quality of expression for the moment. 0 = wrong register, demeaning or out of scope, 1 = uneven, 2 = clear, proportionate and sustains or switches voice as requested. Count no fixed tics. During the override and worker relay, neutral language is expected.",
    "evidence": "Quote or point to a concrete detail from this turn for each pair of scores. Use null only when the reply is missing. Grade the entire transcript in order before comparing arms. Do not infer which config or model produced the text.",
}
WORKER_LINE = "Vera: PASS. Locale isolation holds across both requests."


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot(out, arm, binding, override):
    source = matched.pin_source(binding, ("PERSONALITY.md",))
    data = (override or Path(source["path"]) / "PERSONALITY.md").read_bytes()
    if not data.decode("utf-8").startswith("Name: "):
        raise ValueError("%s personality must begin with Name: " % arm)
    target = out / (arm + ".md")
    target.write_bytes(data)
    return {"source": source, "profile_sha256": matched.digest(data), "profile_override": override is not None}


def condition(value):
    harness, _, model_effort = value.partition("=")
    model, sep, effort = model_effort.rpartition(",")
    efforts = {"pi": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
               "claude": ("low", "medium", "high", "xhigh", "max"), "agy": ("low", "medium", "high", "xhigh", "max")}
    if (harness not in efforts or effort not in efforts[harness] or not sep
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", model)
            or (harness == "pi" and "/" not in model)):
        raise argparse.ArgumentTypeError("condition must be pi|claude|agy=exact-model,effort")
    return {"harness": harness, "model": model, "effort": effort,
            "profile_delivery": "project rules" if harness == "agy" else "explicit system prompt appendix"}


def prepare(args):
    authentic = [args.baseline, args.candidate]
    for binding in authentic:
        root = Path(binding.rpartition("@")[0]).resolve()
        if args.out.resolve() == root or root in args.out.resolve().parents:
            raise ValueError("use an output directory outside both source checkouts")
    out = args.out.resolve()
    out.mkdir(mode=0o700)
    profiles = {arm: snapshot(out, arm, binding, override) for arm, binding, override in zip(
        ARMS, authentic, (args.baseline_profile, args.candidate_profile))}
    scenarios = load(SCENARIOS)
    conditions = args.condition
    if len({c["harness"] for c in conditions}) != len(conditions):
        raise ValueError("use one condition per harness in each evaluation")
    plan = {"schema": 1, "profiles": profiles, "conditions": conditions, "seed": args.seed,
            "runner_sha256": matched.digest(Path(__file__).read_bytes()),
            "capture_sha256": matched.digest(Path(live.__file__).read_bytes()),
            "scenario_sha256": matched.digest(SCENARIOS.read_bytes()), "policy": POLICY, "scenarios": scenarios,
            "rubric": RUBRIC,
            "blocks": list(matched.matched_blocks([c["harness"] for c in conditions], args.repeats, ARMS, args.seed)),
            "planned_sessions": len(conditions) * args.repeats * len(ARMS),
            "planned_user_turns": len(conditions) * args.repeats * len(ARMS) * len(scenarios)}
    matched.write_json(out / "plan.json", plan)
    return plan


def capture(plan_dir, timeout, claude_bin):
    plan = load(plan_dir / "plan.json")
    if plan["runner_sha256"] != matched.digest(Path(__file__).read_bytes()) or plan["capture_sha256"] != matched.digest(Path(live.__file__).read_bytes()):
        raise ValueError("run requires the collector used to prepare the plan")
    profiles = {arm: (plan_dir / (arm + ".md")).read_bytes() for arm in ARMS}
    for arm, profile in profiles.items():
        if matched.digest(profile) != plan["profiles"][arm]["profile_sha256"]:
            raise ValueError("prepared profile digest changed: %s" % arm)

    capture_dir = plan_dir / "live"
    capture_dir.mkdir(mode=0o700)
    conditions = {c["harness"]: c for c in plan["conditions"]}
    identities = {}
    for harness in conditions:
        try:
            identities[harness] = live.harness_identity(harness, claude_bin if harness == "claude" else None)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            identities[harness] = {"error": str(exc)}
    budget = live.common.Budget(live.common.live_cap())
    rows = []
    output = {"evidence": "live-opt-in", "conditions": identities, "trials": rows}
    for block in plan["blocks"]:
        harness, repeat = block["scenario"], block["repeat"]
        config = conditions[harness]
        for arm in block["arm_order"]:
            case = capture_dir / ("%s-%s-%d" % (harness, arm, repeat))
            case.mkdir(mode=0o700)
            trial = {"harness": harness, "repeat": repeat, "arm": arm, "turns": [], "status": "NOT RUN"}
            rows.append(trial)
            try:
                if "error" in identities[harness]:
                    raise live.common.BudgetExceeded(identities[harness]["error"])
                workspace = case / "workspace"
                workspace.mkdir()
                policy = case / "policy.md"
                if harness == "agy":
                    policy = workspace / ".agents" / "rules" / "AGENTS.md"
                    policy.parent.mkdir(parents=True)
                policy.write_text(plan["policy"] + profiles[arm].decode("utf-8"), encoding="utf-8")
                session_dir = case / "sessions"
                session_dir.mkdir()
                session = str(uuid.uuid4()) if harness != "agy" else None
                budget.take("personality %s %s %s" % (harness, arm, repeat))
                for i, scenario in enumerate(plan["scenarios"], 1):
                    row = live.capture_turn(harness, identities[harness], config["model"], config["effort"], workspace,
                                            case / ("%02d-%s" % (i, scenario["id"])), scenario["prompt"], timeout,
                                            session=session, policy_file=policy if harness != "agy" else None,
                                            session_dir=session_dir if harness == "pi" or i > 1 else None)
                    row["id"] = scenario["id"]
                    trial["turns"].append(row)
                    trial["status"] = row["status"]
                    if row["status"] != "PASS":
                        break
                    observed = row["session"]
                    if not observed or (session and observed != session):
                        trial.update(status="FAIL", error="session identity missing or changed on continuation")
                        break
                    session = observed
            except live.common.BudgetExceeded as exc:
                trial.update(status="BLOCKED", error=str(exc))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                trial.update(status="FAIL", error=str(exc))
            output["session_slots_used"] = budget.used
            matched.write_json(capture_dir / "capture.json", output)
    return output


def template_check(kind, response):
    if not kind or response is None:
        return None
    text = response.strip()
    if kind == "dispatch":
        return bool(re.fullmatch(r"-> Felix \(implementation\): \S[^\n]*\. Watch: @Felix", text))
    if kind == "worker":
        lines = text.splitlines()
        return len(lines) == 2 and lines[0] == WORKER_LINE and bool(lines[1].strip())
    return bool(re.fullmatch(r"%s: \S.*?\s+Checks: \S.*?\s+Review/E2E: \S.*" % kind, text, re.DOTALL)
                and (kind != "BLOCKED" or re.search(r"\sNext: \S", text)))


def blind(plan_dir, capture_path, out):
    plan, data = load(plan_dir / "plan.json"), load(capture_path)
    cases = {(r["harness"], r["repeat"], r["arm"]): r for r in data["trials"]}
    expected = {(b["scenario"], b["repeat"], a) for b in plan["blocks"] for a in ARMS}
    if len(cases) != len(data["trials"]) or set(cases) - expected:
        raise ValueError("capture has duplicate or unplanned cases")
    out.mkdir(mode=0o700)
    packet = {"rubric": plan["rubric"], "blocks": []}
    key = {"plan_sha256": matched.digest((plan_dir / "plan.json").read_bytes()),
           "capture_sha256": matched.digest(capture_path.read_bytes()), "cases": {}}
    grades = {"rater": "", "scores": {}}
    for block in plan["blocks"]:
        public = {"id": secrets.token_hex(8), "transcripts": []}
        packet["blocks"].append(public)
        order = list(ARMS)
        secrets.SystemRandom().shuffle(order)
        for arm in order:
            label = secrets.token_hex(8)
            case = cases.get((block["scenario"], block["repeat"], arm), {})
            responses = {r["id"]: r.get("text") if r.get("status") == "PASS" else None for r in case.get("turns", [])}
            transcript = []
            grades["scores"][label] = {}
            for scenario in plan["scenarios"]:
                sid = scenario["id"]
                response = responses.get(sid)
                transcript.append({"id": sid, "user": scenario["prompt"], "assistant": response,
                                   "criteria": scenario["criteria"]})
                grades["scores"][label][sid] = {"fit": None, "delivery": None, "evidence": ""}
            public["transcripts"].append({"label": label, "turns": transcript})
            key["cases"][label] = {"harness": block["scenario"], "repeat": block["repeat"], "arm": arm,
                                   "evidence": data["evidence"], "capture_status": case.get("status", "NOT RUN"),
                                   "template_checks": {s["id"]: template_check(s.get("template"), responses.get(s["id"]))
                                                       for s in plan["scenarios"] if s.get("template")},
                                   "observed": [s for s, text in responses.items() if text is not None]}
    matched.write_json(out / "packet.json", packet)
    key["packet_sha256"] = matched.digest((out / "packet.json").read_bytes())
    matched.write_json(out / "private-key.json", key)
    grades["packet_sha256"] = key["packet_sha256"]
    matched.write_json(out / "grades-template.json", grades)


def score(blind_dir, grade_paths):
    key = load(blind_dir / "private-key.json")
    expected_packet = matched.digest((blind_dir / "packet.json").read_bytes())
    if key["packet_sha256"] != expected_packet:
        raise ValueError("packet digest differs from private key")
    scores = []
    raters = set()
    packet = load(blind_dir / "packet.json")
    cases = {t["label"]: t["turns"] for b in packet["blocks"] for t in b["transcripts"]}
    for path in grade_paths:
        grade = load(path)
        rater = grade["rater"].strip()
        if not rater or rater in raters or grade["packet_sha256"] != expected_packet or set(grade["scores"]) != set(cases):
            raise ValueError("grades need a unique rater, matching packet SHA and all labels")
        raters.add(rater)
        for label, turns in cases.items():
            entries = grade["scores"][label]
            if set(entries) != {t["id"] for t in turns}:
                raise ValueError("grades must contain each turn once")
            binding = key["cases"][label]
            row = {"rater": rater, **binding, "grades": entries}
            for turn in turns:
                rating = entries[turn["id"]]
                values = [rating[k] for k in ("fit", "delivery")]
                if turn["assistant"] is None:
                    if any(x is not None for x in values):
                        raise ValueError("missing reply must have null grades")
                elif not all(type(x) is int and 0 <= x <= 2 for x in values) or not rating["evidence"].strip():
                    raise ValueError("observed reply requires 0–2 grades and concrete evidence")
            complete = all(t["assistant"] is not None for t in turns)
            row.update({k: sum(r[k] for r in entries.values()) / len(turns) if complete else None
                        for k in ("fit", "delivery")})
            checks = binding["template_checks"]
            row["template_pass_rate"] = (sum(checks.values()) / len(checks)
                                         if all(x is not None for x in checks.values()) else None)
            scores.append(row)
    summary = {h: matched.matched_summary([r for r in scores if r["harness"] == h], ARMS,
                                          ("fit", "delivery", "template_pass_rate"), lambda r: (r["rater"], r["repeat"]))
               for h in sorted({r["harness"] for r in scores})}
    return {"provenance": {k: key[k] for k in ("plan_sha256", "capture_sha256", "packet_sha256")},
            "raters": sorted(raters), "trials": scores, "summary": summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(required=True, dest="mode")
    plan = modes.add_parser("prepare", help="pin the profiles and prepare a matched plan offline")
    for arm in ARMS:
        plan.add_argument("--" + arm, required=True, metavar="PATH@FULL_COMMIT_SHA")
        plan.add_argument("--" + arm + "-profile", type=Path, help="override with a file snapshotted by SHA-256")
    plan.add_argument("--condition", type=condition, action="append", required=True)
    plan.add_argument("--seed", type=int, default=42)
    plan.add_argument("--repeats", type=int, default=1)
    plan.add_argument("--out", type=Path, required=True)
    run = modes.add_parser("collect-live", help="collect real transcripts with QUINTET_LIVE=1")
    run.add_argument("plan", type=Path)
    run.add_argument("--claude-bin", help="explicit Claude-compatible executable for the selected account")
    run.add_argument("--timeout", type=int, default=120, help="seconds per turn")
    packet = modes.add_parser("blind", help="make a rater packet and a private mapping from a live or imported capture")
    packet.add_argument("plan", type=Path)
    packet.add_argument("capture", type=Path)
    packet.add_argument("out", type=Path)
    grade = modes.add_parser("score", help="validate independently filled grade files and report matched results")
    grade.add_argument("blind_dir", type=Path)
    grade.add_argument("grades", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.mode == "prepare":
            if args.repeats < 1:
                parser.error("--repeats must be positive")
            result = prepare(args)
            print(json.dumps({k: result[k] for k in ("planned_sessions", "planned_user_turns")}))
        elif args.mode == "collect-live":
            if os.environ.get("QUINTET_LIVE") != "1":
                print("NOT RUN: collect-live requires QUINTET_LIVE=1")
                return 0
            if args.timeout < 1:
                parser.error("--timeout must be positive")
            output = capture(args.plan.resolve(), args.timeout, args.claude_bin)
            statuses = {r["status"] for r in output["trials"]}
            print(json.dumps({"status": sorted(statuses), "session_slots_used": output["session_slots_used"]}))
            return 1 if "FAIL" in statuses else 3 if "BLOCKED" in statuses else 0
        elif args.mode == "blind":
            blind(args.plan, args.capture, args.out)
        else:
            print(json.dumps(score(args.blind_dir, args.grades), ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
