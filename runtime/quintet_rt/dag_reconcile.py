"""Replay of durable task intents and collection of terminated sessions."""
import os

from . import dag_completion, dag_integration, dag_schedule, dag_state, events, policy, supervisor, worktrees


def reconcile_task(store, doc, tstore, cfg=None, continue_dispatch=False, *, check_checkout):
    tstore.flush_outbox(doc)
    integration = doc.get("integration") or {}
    dispatched = []
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session") or {}
        if not act.get("dispatch_pending"):
            continue
        if continue_dispatch:
            session = dag_schedule.continue_dispatch(store, cfg, doc, tstore, tstore.task_dir, sid)
            if session:
                dispatched.append({"stream": sid, "stage": act["stage"], "session": session})
        elif act["session_id"]:
            session, stage = act["session_id"], act["stage"]
            operation = "%s/%s/%d" % (doc["tid"], sid, act["attempt"])
            cwd = act["review_worktree"] or s["worktree"]
            if supervisor.adopt_session(store, session, operation, stage, cwd, sid):
                dag_schedule.publish_dispatch(doc, tstore, s)
    for s in doc["streams"].values():
        if (s.get("active_session") or {}).get("attachment"):
            dag_completion.accept_native_attachment(doc, tstore, s)
    _reconcile_active_sessions(store, doc, tstore)
    _abandon_orphaned_attempts(doc, tstore, integration)

    if doc["mode"] == "fast" and doc["streams"][doc["order"][0]].get("cleanup_requested"):
        dag_integration.reconcile_integration(doc, tstore, check_checkout=check_checkout)
    _recheck_stream_checkouts(doc, tstore)
    dag_integration.reconcile_integration(doc, tstore, check_checkout=check_checkout)
    dag_integration.reconcile_combined_session(store, cfg, doc, tstore, integration, continue_dispatch)
    return dispatched


def _abandon_orphaned_attempts(doc, tstore, integration):
    for att in tstore.in_flight_attempts():
        sid = att["scope"]
        if sid == "integration":
            if integration.get("status") in ("assembling", "prepared") and integration.get("attempt") == att["attempt"]:
                continue
        elif (doc["streams"][sid].get("active_session") or {}).get("attempt") == att["attempt"]:
            continue
        detail = "interrupted while preparing %s dispatch" % att["stage"]
        with tstore.publish(doc) as outcome:
            if att["ledger_attempt"] is not None:
                outcome.abandon_recovery_attempt(sid, detail, attempt=att["ledger_attempt"])
            outcome.update_attempt(sid, att["attempt"], "abandoned", detail=detail)


def _recheck_stream_checkouts(doc, tstore):
    for s in doc["streams"].values():
        if s.get("cleaned_up") or s["state"] not in ("verified", "felix_done", "stale") or s.get("needs_felix"):
            continue
        try:
            if doc["mode"] == "fast":
                dag_state.bound_stream_checkout(doc, s)
            else:
                info = worktrees.check_stream_worktree(s["worktree"], doc["base"], s["branch"], check_status=True)
                if not info["clean"] or info["ref"] != s["ref"]:
                    raise RuntimeError("stream %s worktree changed (expected %s, current %s)" % (
                        s["id"], s["ref"], info["ref"]))
        except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
            detail = str(exc)
            with tstore.publish(doc) as outcome:
                s.update(state="stale", evidence_status="FAIL", needs_felix=True, last_error=detail)
                outcome.record_failure(s["id"], detail, ["stale_checkout"], ref=s["ref"], base_sha=doc["base"]["sha"])


def _reconcile_active_sessions(store, doc, tstore):
    """Reconcile any running runtime sessions and harvest completed/crashed results."""
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session")
        if not act or not act.get("session_id") or act.get("dispatch_pending"):
            continue
        sess_id = act["session_id"]
        if not os.path.isfile(store.path(sess_id, "session.json")):
            dag_schedule.fail_dispatch(
                doc, tstore, s, act, "missing session %s after dispatch" % sess_id, "session_missing",
            )
            continue
        supervisor.reconcile_one(store, sess_id)
        meta = store.read(sess_id)
        if meta["status"] not in events.TERMINAL:
            continue
        evs = events.read_events(store.path(sess_id, "events.jsonl"))
        fin = evs[-1] if evs and evs[-1]["type"] == "session.finished" else None
        status = meta["status"] if fin and fin["status"] == meta["status"] else "crashed"
        rtext = fin["result_text"] if fin else ""
        with tstore.publish(doc) as outcome:
            s["active_session"] = None
            if act["stage"] == "felix":
                dag_completion.process_felix_completion(doc, outcome, sid, act["attempt"], sess_id, status, rtext)
            else:
                dag_completion.process_vera_completion(
                    doc, outcome, sid, act["attempt"], sess_id, status, rtext,
                    snap_path=act.get("snap_path"), review_worktree=act.get("review_worktree"),
                    review_candidate=act.get("review_candidate"),
                )
