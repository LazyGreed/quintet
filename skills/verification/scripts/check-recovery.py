#!/usr/bin/env python3
"""Record and gate v2 recovery attempts in a task's SQLite ledger."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

DEFAULT_LIMIT = 8
DEFAULT_CHECK_SET = "default"
STAGNATION_LIMIT = 2


class RecoveryError(Exception):
    pass


def nonempty(value):
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("expected nonempty text")
    return value


def positive(value):
    number = int(value)
    if not 0 < number < 2**63:
        raise argparse.ArgumentTypeError("expected a positive SQLite integer")
    return number


def nonnegative(value):
    number = int(value)
    if not 0 <= number < 2**63:
        raise argparse.ArgumentTypeError("expected a non-negative SQLite integer")
    return number


def parser():
    cli = argparse.ArgumentParser(
        description=__doc__,
        epilog="Requires Python 3.7 or newer with the standard-library sqlite3 module.",
        allow_abbrev=False,
    )
    cli.add_argument("--ledger", required=False, default=None, type=Path, help="durable path outside worker checkouts")
    cli.add_argument("--all-scopes", action="store_true", help=argparse.SUPPRESS)
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create a ledger and pin its per-scope retry limit")
    init.add_argument("--limit", type=nonnegative, default=DEFAULT_LIMIT,
                      help="retry limit, 0 = unlimited (default: %(default)s)")
    init.add_argument("--stagnation", type=nonnegative, default=STAGNATION_LIMIT,
                      help="stagnation halt threshold, 0 = disabled (default: %(default)s)")
    status = commands.add_parser("status", help="read the ledger and attempt history")
    status.add_argument("scope", nargs="?", type=nonempty)

    fed_rec = commands.add_parser(
        "federation-record", help="record a V2 federated landing Saga event", allow_abbrev=False
    )
    fed_rec.add_argument("--ledger", required=False, default=argparse.SUPPRESS, type=Path,
                         help="durable path outside worker checkouts")
    fed_rec.add_argument("--project", required=True, type=nonempty, help="project ID")
    fed_rec.add_argument("--ref", required=True, type=nonempty, help="landed/failed ref (branch@sha)")
    fed_rec.add_argument("--status", required=True, choices=("landed", "failed", "reverted"))
    fed_rec.add_argument("--detail", default="", help="optional event detail")
    fed_rec.add_argument("--base-sha", default=None, help="optional base commit SHA or branch@SHA for revert compensation")
    fed_rec.add_argument("--run-id", default=None, type=nonempty, help="optional federation run identifier to scope Saga events")

    fed_plan = commands.add_parser(
        "federation-plan", help="print V2 federated landing status and compensation plan", allow_abbrev=False
    )
    fed_plan.add_argument("--ledger", required=False, default=argparse.SUPPRESS, type=Path,
                          help="durable path outside worker checkouts")
    fed_plan.add_argument("--run-id", default=None, type=nonempty,
                          help="optional federation run identifier (defaults to latest recorded run)")

    descriptions = {
        "baseline": "record initial failures for a stable scope",
        "begin": "reserve the next numbered retry before starting work",
        "finish": "record the outcome of the pending retry",
        "reopen": "record a new observed failure after a scope passed",
        "strategy": "record Nora's evidence and a changed tactic after stagnation",
        "assumption": "record evidence that requires an architecture or dependency replan",
        "replan": "record the changed architecture or dependency plan",
        "block": "pause for an external blocker requiring user action",
        "unblock": "record evidence of user intervention and lift an external pause",
    }
    for name, description in descriptions.items():
        command = commands.add_parser(name, help=description, description=description, allow_abbrev=False)
        command.add_argument("scope", type=nonempty, help="original stream ID or the reserved integration scope")
        command.add_argument("--evidence", required=True, type=nonempty, help="observation or durable evidence reference")
        if name == "baseline":
            command.add_argument("--record-observed", action="store_true", help=argparse.SUPPRESS)
            command.add_argument("--operation", type=nonempty, help=argparse.SUPPRESS)
            command.add_argument("--limit", type=nonnegative, default=None,
                                 help=f"retry limit when creating ledger lazily, 0 = unlimited (default: {DEFAULT_LIMIT})")
            command.add_argument("--stagnation", type=nonnegative, default=None,
                                 help=f"stagnation limit when creating ledger lazily, 0 = disabled (default: {STAGNATION_LIMIT})")
        if name in ("begin", "finish"):
            command.add_argument("--attempt", type=positive, required=True, help="retry number shown by status")
        if name == "begin":
            command.add_argument("--kind", choices=("edit", "recheck"), required=True)
        if name == "unblock":
            command.add_argument("--block", dest="block_sequence", type=positive, required=True,
                                 help="block_sequence shown by status for the active blocker")
        if name in ("baseline", "finish", "reopen"):
            command.add_argument("--check-set", type=nonempty,
                                 help=f"stable check set ID for comparing counts (default: {DEFAULT_CHECK_SET})")
            command.add_argument(
                "--failure", type=nonempty, action="append", default=[], help="stable failure ID, repeatable"
            )
            command.add_argument(
                "--assumption", action="store_true", help="evidence invalidates an architecture or dependency assumption"
            )
        if name in ("finish", "reopen"):
            command.add_argument(
                "--incomparable", action="store_true", help="exclude this failure count from comparisons"
            )
        if name == "finish":
            command.add_argument("--if-pending", action="store_true", help=argparse.SUPPRESS)
            command.add_argument("--result", choices=("pass", "fail", "abandoned"), required=True)
            command.add_argument(
                "--progress-key", type=nonempty, help="stable ID for a clearer cause or measured advance"
            )
            command.add_argument(
                "--progress-evidence", type=nonempty, help="evidence of the change, required with --progress-key"
            )
    return cli


def failure_fields(args, comparable):
    if not args.failure:
        raise RecoveryError("an observed failure requires at least one --failure")
    failures = sorted(set(args.failure))
    return {
        "failures": failures,
        "fingerprint": hashlib.sha256(json.dumps(failures).encode()).hexdigest(),
        "check_set": args.check_set or DEFAULT_CHECK_SET,
        "comparable": comparable,
        "assumption": args.assumption,
    }


def current_episode(history):
    for index in range(len(history) - 1, -1, -1):
        if history[index].get("result") == "pass":
            return history[index + 1:]
    return history


def recurred_after_replan(episode, fingerprint):
    return (any(event["action"] == "replan" for event in episode)
            and any(event.get("fingerprint") == fingerprint for event in episode))


def view(history, limit):
    last = history[-1]
    used = sum(event["action"] == "begin" for event in history)
    remaining = None if limit == 0 else limit - used
    can_continue = last["state"] == "ready" and (limit == 0 or remaining > 0)
    return {
        "state": last["state"],
        "reason": last["reason"],
        "used": used,
        "remaining": remaining,
        "next_attempt": used + 1 if can_continue else None,
        "pending_attempt": last.get("attempt") if last["state"] == "in_flight" else None,
        "block_sequence": last["sequence"] if last["action"] == "block" else None,
        "replan_pending": last["state"] == "replan" or last.get("replan_pending", False),
        "stagnation": last["stagnation"],
        "history": history,
    }


def result_fields(args, scope, stagnation_limit=STAGNATION_LIMIT):
    last = scope["history"][-1]
    if args.attempt != scope["pending_attempt"]:
        raise RecoveryError("finish requires the current pending attempt number")
    if bool(args.progress_key) != bool(args.progress_evidence):
        raise RecoveryError("supply --progress-key and --progress-evidence together")
    if args.result != "fail" and (args.failure or args.progress_key or args.incomparable or args.check_set):
        raise RecoveryError("failure IDs, progress evidence, --check-set and --incomparable require --result fail")
    if args.result == "pass" and args.assumption:
        raise RecoveryError("--assumption requires a failed or abandoned attempt")

    fields = {"attempt": args.attempt, "result": args.result, "assumption": args.assumption}
    if args.result == "pass":
        return dict(fields, state="complete", reason="passed", stagnation=0)

    progress = []
    recurrence = False
    history = scope["history"]
    if args.result == "fail":
        fields.update(failure_fields(args, comparable=not args.incomparable))
        episode = current_episode(history)
        comparable_counts = (
            len(event["failures"]) for event in episode
            if event.get("comparable") and event.get("check_set", DEFAULT_CHECK_SET) == fields["check_set"]
        )
        best = min(comparable_counts, default=None)
        if not args.incomparable and best is not None and len(fields["failures"]) < best:
            progress.append("fewer_failures")
        if args.progress_key:
            evidence = " ".join(args.progress_evidence.split())
            fields.update(progress_key=args.progress_key, progress_evidence=args.progress_evidence)
            already_recorded = any(
                event.get("progress_key") == args.progress_key
                or " ".join(event.get("progress_evidence", "").split()) == evidence
                for event in history
            )
            if not already_recorded:
                progress.append("new_evidence")
        recurrence = recurred_after_replan(episode, fields["fingerprint"])

    stagnation = 0 if progress else last["stagnation"] + 1
    state, reason = "ready", "progress" if progress else "no_progress"
    if recurrence:
        state, reason = "stopped", "failure_recurred_after_replan"
    elif scope["remaining"] == 0:
        state, reason = "stopped", "limit_reached"
    elif stagnation_limit > 0 and stagnation >= stagnation_limit:
        state, reason = "change_strategy", "stagnation"
    elif args.assumption:
        state, reason = "replan", "assumption_invalidated"
    return dict(fields, state=state, reason=reason, stagnation=stagnation, progress=progress,
                replan_pending=state == "change_strategy" and args.assumption)


def record(args, scope, stagnation_limit=STAGNATION_LIMIT):
    action = args.command
    if action == "baseline":
        if scope is not None:
            raise RecoveryError("scope already baselined; reuse its original ID and history")
        state, reason = ("replan", "assumption_invalidated") if args.assumption else ("ready", "baseline")
        return dict(failure_fields(args, comparable=True), state=state, reason=reason, stagnation=0)
    if scope is None:
        raise RecoveryError("baseline this scope first")

    state = scope["state"]
    stagnation = scope["stagnation"]
    if action == "finish":
        return result_fields(args, scope, stagnation_limit=stagnation_limit)
    if action == "reopen" and state == "complete":
        fields = failure_fields(args, comparable=not args.incomparable)
        state, reason = "ready", "new_failure"
        if scope["remaining"] == 0:
            state, reason = "stopped", "limit_reached"
        elif args.assumption:
            state, reason = "replan", "assumption_invalidated"
        return dict(fields, state=state, reason=reason, stagnation=0)
    if action == "begin" and state == "ready":
        if args.attempt != scope["next_attempt"]:
            raise RecoveryError("begin requires the next attempt number")
        return dict(state="in_flight", reason="reserved", stagnation=stagnation, attempt=args.attempt, kind=args.kind)
    if action == "strategy" and state == "change_strategy":
        if scope["replan_pending"]:
            return dict(state="replan", reason="assumption_invalidated", stagnation=0)
        return dict(state="ready", reason="strategy_changed", stagnation=0)
    if action == "assumption" and state == "change_strategy":
        return dict(state=state, reason=scope["reason"], stagnation=stagnation, replan_pending=True)
    if action == "assumption" and state == "ready":
        return dict(state="replan", reason="assumption_invalidated", stagnation=stagnation)
    if action == "replan" and state == "replan":
        return dict(state="ready", reason="replanned", stagnation=0)
    if action == "block" and state not in ("complete", "stopped"):
        fields = {"attempt": scope["pending_attempt"]} if state == "in_flight" else {}
        return dict(fields, state="stopped", reason="external_blocker", stagnation=stagnation,
                    replan_pending=scope["replan_pending"])
    if action == "unblock" and scope["block_sequence"] is not None:
        if args.block_sequence != scope["block_sequence"]:
            raise RecoveryError("unblock requires the active block_sequence shown by status")
        previous = scope["history"][-2]
        fields = {"attempt": previous["attempt"]} if previous["state"] == "in_flight" else {}
        return dict(fields, state=previous["state"], reason=previous["reason"], stagnation=stagnation,
                    replan_pending=scope["replan_pending"], block_sequence=args.block_sequence)
    raise RecoveryError(f"{action} is unavailable while scope is {state} ({scope['reason']})")


def _normalize_base_sha(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "@" in text:
        _, _, sha = text.rpartition("@")
        text = sha.strip()
    return text.lower() or None


def _ensure_federation_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS federation_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL,
        ref TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        base_sha TEXT,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    cols = {row[1] for row in db.execute("PRAGMA table_info(federation_events)")}
    if "base_sha" not in cols:
        db.execute("ALTER TABLE federation_events ADD COLUMN base_sha TEXT")
    if "run_id" not in cols:
        db.execute("ALTER TABLE federation_events ADD COLUMN run_id TEXT NOT NULL DEFAULT ''")


def _init_schema(db, limit, stagnation_limit=STAGNATION_LIMIT):
    db.execute("CREATE TABLE settings (attempt_limit INTEGER NOT NULL, stagnation_limit INTEGER NOT NULL DEFAULT 2)")
    db.execute("INSERT INTO settings (attempt_limit, stagnation_limit) VALUES (?, ?)", (limit, stagnation_limit))
    db.execute("""CREATE TABLE events (
        sequence INTEGER PRIMARY KEY, scope TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, data TEXT NOT NULL
    )""")
    _ensure_federation_table(db)


def _read_settings(db):
    cols = {row[1] for row in db.execute("PRAGMA table_info(settings)")}
    if "stagnation_limit" in cols:
        return db.execute("SELECT attempt_limit, stagnation_limit FROM settings").fetchone()
    row = db.execute("SELECT attempt_limit FROM settings").fetchone()
    return (row[0], STAGNATION_LIMIT) if row is not None else None


def _federation_record(db, args):
    _ensure_federation_table(db)
    base_sha = _normalize_base_sha(getattr(args, "base_sha", None))
    run_id = getattr(args, "run_id", None) or ""
    cursor = db.execute(
        "INSERT INTO federation_events (run_id, project, ref, status, detail, base_sha) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, args.project, args.ref, args.status, args.detail or "", base_sha),
    )
    sequence = cursor.lastrowid
    (recorded_at,) = db.execute(
        "SELECT recorded_at FROM federation_events WHERE sequence = ?", (sequence,)
    ).fetchone()
    return {
        "sequence": sequence,
        "run_id": run_id,
        "project": args.project,
        "ref": args.ref,
        "status": args.status,
        "detail": args.detail or "",
        "base_sha": base_sha,
        "recorded_at": recorded_at,
    }


def _federation_plan(db, args=None):
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'federation_events'"
    ).fetchone()
    req_run_id = getattr(args, "run_id", None) if args is not None else None
    if not exists:
        return {"run_id": req_run_id or "", "landed": [], "failed": [], "reverted": [], "compensation": []}
    cols = {row[1] for row in db.execute("PRAGMA table_info(federation_events)")}
    has_base = "base_sha" in cols
    has_run_id = "run_id" in cols

    if has_run_id:
        if req_run_id is not None:
            effective_run_id = req_run_id
        else:
            latest_row = db.execute(
                "SELECT run_id FROM federation_events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            if latest_row is None:
                return {"run_id": "", "landed": [], "failed": [], "reverted": [], "compensation": []}
            effective_run_id = latest_row[0]
        if has_base:
            rows = db.execute(
                "SELECT sequence, project, ref, status, detail, base_sha, recorded_at "
                "FROM federation_events WHERE run_id = ? ORDER BY sequence ASC",
                (effective_run_id,),
            ).fetchall()
        else:
            rows = [
                (seq, proj, ref, status, detail, None, recorded_at)
                for seq, proj, ref, status, detail, recorded_at in db.execute(
                    "SELECT sequence, project, ref, status, detail, recorded_at "
                    "FROM federation_events WHERE run_id = ? ORDER BY sequence ASC",
                    (effective_run_id,),
                ).fetchall()
            ]
    else:
        effective_run_id = req_run_id or ""
        if req_run_id is not None:
            rows = []
        elif has_base:
            rows = db.execute(
                "SELECT sequence, project, ref, status, detail, base_sha, recorded_at "
                "FROM federation_events ORDER BY sequence ASC"
            ).fetchall()
        else:
            rows = [
                (seq, proj, ref, status, detail, None, recorded_at)
                for seq, proj, ref, status, detail, recorded_at in db.execute(
                    "SELECT sequence, project, ref, status, detail, recorded_at "
                    "FROM federation_events ORDER BY sequence ASC"
                ).fetchall()
            ]

    latest = {}
    order = []
    for sequence, project, ref, status, detail, base_sha, recorded_at in rows:
        norm_base = _normalize_base_sha(base_sha)
        if project not in latest:
            order.append(project)
        latest[project] = {
            "sequence": sequence,
            "run_id": effective_run_id,
            "project": project,
            "ref": ref,
            "status": status,
            "detail": detail,
            "base_sha": norm_base,
            "recorded_at": recorded_at,
        }
    landed = [latest[p] for p in order if latest[p]["status"] == "landed"]
    failed = [latest[p] for p in order if latest[p]["status"] == "failed"]
    reverted = [latest[p] for p in order if latest[p]["status"] == "reverted"]
    compensation = []
    if failed:
        failed_projects = ", ".join(item["project"] for item in failed)
        for idx, item in enumerate(reversed(landed), start=1):
            compensation.append({
                "order": idx,
                "action": "revert",
                "project": item["project"],
                "ref": item["ref"],
                "base": item["base_sha"],
                "reason": f"compensate partial federation failure ({failed_projects})",
            })
    return {
        "run_id": effective_run_id,
        "landed": landed,
        "failed": failed,
        "reverted": reverted,
        "compensation": compensation,
    }


def _uninitialized_status(scope):
    if scope is not None:
        raise RecoveryError("unknown scope; check status without a scope for the original IDs")
    return {"limit": None, "stagnation_limit": STAGNATION_LIMIT, "scopes": {}, "initialized": False}


def record_mutation(args, scope, stagnation_limit=STAGNATION_LIMIT):
    if getattr(args, "record_observed", False):
        if args.operation:
            suffix = f" [qrt-operation:{args.operation}]"
            if scope and any(event["evidence"].endswith(suffix) for event in scope["history"]):
                return None
            args.evidence += suffix
        if scope is not None:
            if scope["state"] == "complete":
                args = argparse.Namespace(**dict(vars(args), command="reopen", incomparable=False))
            elif scope["state"] == "in_flight":
                args = argparse.Namespace(**dict(vars(args), command="finish", attempt=scope["pending_attempt"],
                                                 result="fail", incomparable=False, progress_key=None,
                                                 progress_evidence=None))
            else:
                return None
    if getattr(args, "if_pending", False) and (scope is None or scope["pending_attempt"] != args.attempt):
        return None
    return dict(record(args, scope, stagnation_limit=stagnation_limit), action=args.command, evidence=args.evidence)


def run(db, args):
    if args.command == "federation-record":
        return _federation_record(db, args)
    if args.command == "federation-plan":
        return _federation_plan(db, args)
    if args.command == "init":
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT IN ('federation_events', 'sqlite_sequence') LIMIT 1"
        ).fetchone():
            raise RecoveryError("ledger already initialized or path contains another database")
        _init_schema(db, args.limit, args.stagnation)
        return {"limit": args.limit, "stagnation_limit": args.stagnation, "scopes": {}}

    if args.command in ("baseline", "status") and not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name NOT IN ('federation_events', 'sqlite_sequence') LIMIT 1"
    ).fetchone():
        if args.command == "status":
            return _uninitialized_status(args.scope)
        _init_schema(
            db,
            DEFAULT_LIMIT if args.limit is None else args.limit,
            STAGNATION_LIMIT if args.stagnation is None else args.stagnation,
        )

    setting = _read_settings(db)
    if setting is None:
        raise RecoveryError("ledger has no pinned retry limit")
    limit, stagnation_limit = setting
    if args.command == "baseline" and not args.record_observed:
        if args.limit is not None and args.limit != limit:
            raise RecoveryError(f"ledger already initialized with pinned limit {limit}")
        if args.stagnation is not None and args.stagnation != stagnation_limit:
            raise RecoveryError(f"ledger already initialized with pinned stagnation limit {stagnation_limit}")
    sql = "SELECT sequence, scope, recorded_at, data FROM events"
    if args.scope is None or args.all_scopes:
        rows = db.execute(sql + " ORDER BY sequence")
    else:
        rows = db.execute(sql + " WHERE scope = ? ORDER BY sequence", (args.scope,))
    histories = {}
    for sequence, scope, recorded_at, data in rows:
        event = dict(json.loads(data), sequence=sequence, recorded_at=recorded_at)
        histories.setdefault(scope, []).append(event)
    scopes = {scope: view(history, limit) for scope, history in histories.items()}

    if args.command == "status":
        if args.scope is not None and args.scope not in scopes:
            raise RecoveryError("unknown scope; check status without a scope for the original IDs")
    else:
        event = record_mutation(args, scopes.get(args.scope), stagnation_limit=stagnation_limit)
        if event is not None:
            cursor = db.execute("INSERT INTO events (scope, data) VALUES (?, ?)", (args.scope, json.dumps(event)))
            sequence = cursor.lastrowid
            (recorded_at,) = db.execute("SELECT recorded_at FROM events WHERE sequence = ?", (sequence,)).fetchone()
            event.update(sequence=sequence, recorded_at=recorded_at)
            history = histories.get(args.scope, []) + [event]
            scopes[args.scope] = view(history, limit)
    return {"limit": limit, "stagnation_limit": stagnation_limit, "scopes": scopes}


def main():
    cli = parser()
    args = cli.parse_args()
    if args.ledger is None:
        cli.error("the following arguments are required: --ledger")
    mode = {
        "init": "rwc",
        "baseline": "rwc",
        "status": "ro",
        "federation-record": "rwc",
        "federation-plan": "ro",
    }.get(args.command, "rw")
    try:
        if args.command == "status" and not args.ledger.exists():
            output = _uninitialized_status(args.scope)
        elif args.command == "federation-plan" and not args.ledger.exists():
            output = {"landed": [], "failed": [], "reverted": [], "compensation": []}
        else:
            if args.command == "baseline":
                failure_fields(args, comparable=True)
            if mode == "rwc":
                args.ledger.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(f"{args.ledger.resolve().as_uri()}?mode={mode}", uri=True)) as db, db:
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                output = run(db, args)
    except RecoveryError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
