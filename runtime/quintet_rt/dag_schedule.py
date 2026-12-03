"""Ready-stage scheduling and resumable worker dispatch."""
import time

from . import config, dag_handoff, dag_state, gates, policy, recovery, state, supervisor, worktrees


def dispatch_ready_streams(store, cfg, doc, tstore, tdir, auto_retry):
    dispatched = []
    scopes = tstore.recovery_status(reuse=True)["scopes"]
    for sid in doc["order"]:
        s = doc["streams"][sid]
        stage = dag_state.next_stage(doc, s, scopes, auto_retry)
        if not stage:
            continue
        if doc["mode"] == "dag":
            gate = dag_state.graph_gate(doc, tdir, "ready", sid=sid)
            if not gate["ok"]:
                s["state"] = "blocked"
                s["last_error"] = gate["stderr"] or gate["stdout"]
                continue
        try:
            sess = _dispatch_stage(store, cfg, doc, tstore, tdir, sid, stage)
        except (policy.Blocked, recovery.RecoveryBlocked) as exc:
            s["state"] = "blocked"
            s["last_error"] = str(exc)
            continue
        if sess:
            dispatched.append({"stream": sid, "stage": stage, "session": sess})
    return dispatched


def _dispatch_stage(store, cfg, doc, tstore, tdir, sid, stage):
    s = doc["streams"][sid]
    native = s["route_" + stage] == "native"
    if not native and config.route(cfg, stage) != "runtime":
        raise policy.Blocked("role %s has no runtime binding" % stage)
    sess_id = None if native else state.new_id()
    att = tstore.next_binding_attempt(sid)
    s["active_session"] = {"session_id": sess_id, "role": stage, "stage": stage, "attempt": att,
                           "snap_path": None, "review_worktree": None, "dispatch_pending": True,
                           "timestamp": int(time.time())}
    s["state"] = stage + "_running"
    if stage == "vera":
        s["pending_verified_against"] = dag_state.verified_against_snapshot(doc, s)
    tstore.save_task(doc["tid"], doc)
    return continue_dispatch(store, cfg, doc, tstore, tdir, sid)


def continue_dispatch(store, cfg, doc, tstore, tdir, sid):
    s = doc["streams"][sid]
    act = s["active_session"]
    stage, att, sess_id = act["stage"], act["attempt"], act["session_id"]
    try:
        tstore.reserve_attempt(sid, att, "edit" if stage == "felix" else "recheck", "%s dispatch" % stage,
                               sess_id, stage, stage, s.get("ref"), doc["base"]["sha"])
    except recovery.RecoveryBlocked as exc:
        s.update(active_session=None, state="blocked", last_error=str(exc))
        tstore.save_task(doc["tid"], doc)
        return None
    failure = "review_preparation" if stage == "vera" else "invalid_worktree"
    try:
        worktrees.check_stream_worktree(s["worktree"], doc["base"], s["branch"])
        dag_state.guard_task_checkout(store, doc, s["worktree"], config.ACCESS[stage])
        if stage == "vera" and act["snap_path"] is None:
            worktrees.pin_base(doc["repo"], doc["base"]["ref"])
            info = dag_state.bound_stream_checkout(doc, s)
            dag_state.check_stream_history(doc, s, info["head"])
            upstream = dag_state.upstream_ids(doc, s)
            cwd = s["worktree"]
            if upstream:
                dag_state.require_gate(dag_state.graph_gate(doc, tdir, "ready", sid=sid), "ready")
                entries = [dag_state.integration_entry(doc, k) for k in doc["order"] if k in upstream or k == sid]
                if not dag_state.ref_maps_match(
                    s["pending_verified_against"], dag_state.verified_against_snapshot(doc, s), doc["repo"],
                ):
                    raise RuntimeError("upstream refs changed before preparing review trial")
                had_candidate = bool(act.get("review_candidate"))
                if not had_candidate:
                    act["review_candidate"] = worktrees.integration_candidate(
                        doc["repo"], doc["base"]["sha"], entries, "%s/%s/%d" % (doc["tid"], sid, att), act["timestamp"],
                    )
                    worktrees.check_integration_assembly(doc["repo"], doc["base"]["sha"],
                                                         act["review_candidate"], [e["head"] for e in entries])
                _bind_review_trial(doc, tstore, s, att, had_candidate)
                tstore.save_task(doc["tid"], doc)
                info = worktrees.create_review_trial(doc["base"], act.get("review_root", doc["worktree_root"]),
                                                     act["review_worktree"], act["review_candidate"])
                cwd = info["worktree"]
                gates.require_clean_checkout(dag_state.ownership_script(doc), info)
            act["review_worktree"] = cwd
            act["snap_path"] = dag_state.snapshot(doc, tdir, "%s-%d" % (sid, att), cwd)
            tstore.save_task(doc["tid"], doc)
        cwd = act["review_worktree"] or s["worktree"]
        if cwd != s["worktree"]:
            worktrees.check_review_trial(doc["base"], cwd, act.get("review_candidate"))
            dag_state.guard_task_checkout(store, doc, cwd, config.ACCESS[stage])
        if sess_id:
            failure = "dispatch_failed"
            operation = "%s/%s/%d" % (doc["tid"], sid, att)
            if not supervisor.adopt_session(store, sess_id, operation, stage, cwd, sid):
                if config.route(cfg, stage) != "runtime":
                    raise policy.Blocked("role %s has no runtime binding" % stage)
                owned = s["write"] if stage == "felix" else ()
                prompt = dag_handoff.supervisor_prompt(
                    doc["quintet_root"], stage, config.ACCESS[stage], sid, owned,
                    dag_handoff.build_handoff(doc, sid, stage),
                )
                supervisor.start_session(
                    store, stage, cfg["agents"][stage], cwd, prompt, stream=sid, timeout=doc["timeout"],
                    owned=owned, session_id=sess_id, operation=operation,
                )
    except (policy.Blocked, config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        fail_dispatch(doc, tstore, s, act, str(exc), failure)
        return None
    publish_dispatch(doc, tstore, s)
    return sess_id


def _bind_review_trial(doc, tstore, stream, attempt, had_candidate):
    active = stream["active_session"]
    base, tid, sid = doc["base"], doc["tid"], stream["id"]
    if active.get("review_worktree"):
        return
    root = dag_state.new_worktree_root(doc)
    saved_root = doc["worktree_root"]
    if had_candidate and saved_root != root:
        prior_path = worktrees.review_trial_path(base, saved_root, tid, sid, attempt)
        if worktrees.placement_rules.registration_at(doc["repo"], prior_path, worktrees.git):
            root = saved_root
    dag_state.claim_migrated_namespace(doc, tstore, root)
    active["review_root"] = root
    active["review_worktree"] = worktrees.review_trial_path(base, root, tid, sid, attempt)


def publish_dispatch(doc, tstore, stream):
    act = stream["active_session"]
    del act["dispatch_pending"]
    if act["session_id"]:
        stream["sessions"].append(act["session_id"])
    else:
        stream["state"] = act["stage"] + "_awaiting_native"
    tstore.save_task(doc["tid"], doc)


def fail_dispatch(doc, tstore, stream, act, detail, failure):
    with tstore.publish(doc) as outcome:
        stream.update(active_session=None, state="blocked", last_error=detail)
        outcome.record_failure(stream["id"], detail, [failure], session_id=act["session_id"],
                               ref=stream["ref"], base_sha=doc["base"]["sha"])
        outcome.update_attempt(stream["id"], act["attempt"], "failed", detail=detail)
