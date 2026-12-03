"""Worker results, native attachments, and dependent evidence invalidation."""
import os

from . import dag_state, gates, policy, worktrees


def _check_downstream_staleness(doc, tstore, updated_sid):
    """Compare each dependent's reviewed binding with the ownership-accepted upstream ref."""
    up = doc["streams"][updated_sid]
    repo, base = doc["repo"], doc["base"]["sha"]
    for sid in doc["order"]:
        ds = doc["streams"][sid]
        if ds["state"] != "verified" or updated_sid not in ds["depends"] + ds["read_depends"]:
            continue
        old_ref = ds["verified_against"].get(updated_sid)
        if dag_state.ref_matches(old_ref, up["branch"], up["head"], repo):
            continue
        if updated_sid in ds["depends"]:
            detail = "hard dependency %s updated to %s" % (updated_sid, up["ref"])
        else:
            branch, old_sha = worktrees.parse_branch_ref(old_ref)
            if (branch != up["branch"] or not worktrees.is_ancestor(repo, base, old_sha)
                    or not worktrees.is_ancestor(repo, old_sha, up["head"])):
                detail = "read_depends %s updated without recorded baseline" % updated_sid
            else:
                res = gates.check_read_diff(up["worktree"], ds["read"], old_sha, up["head"])
                if not res["stale"]:
                    continue
                detail = "read_depends %s changed read paths: %s" % (updated_sid, ", ".join(res["intersecting"]))
        ds.update(state="stale", evidence_status=None, last_error=detail)
        tstore.record_failure(sid, detail, ["stale_upstream"], ref=ds["ref"], base_sha=base)


def process_felix_completion(doc, tstore, sid, attempt, session_id, status, result_text):
    s = doc["streams"][sid]
    s.pop("ownership_evidence", None)
    base_sha = doc["base"]["sha"]
    if status != "completed":
        s["state"] = "failed"
        s["last_error"] = "felix session %s ended with status %s" % (session_id, status)
        tstore.record_failure(
            sid, "felix session %s" % status, ["felix_" + status],
            session_id=session_id, ref=s.get("ref"), base_sha=base_sha,
        )
        tstore.update_attempt(sid, attempt, status, ref=s.get("ref"), detail=s["last_error"])
        return

    try:
        info = worktrees.check_stream_worktree(s["worktree"], doc["base"], s["branch"])
    except (RuntimeError, ValueError, policy.Blocked) as exc:
        s["state"] = "ownership_failed"
        s["last_error"] = str(exc)
        tstore.record_failure(sid, s["last_error"], ["invalid_worktree"], session_id=session_id, base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", detail=s["last_error"])
        return
    s["ref"] = info["ref"]
    s["head"] = info["head"]
    s["result_text"] = result_text

    try:
        worktrees.pin_base(doc["repo"], doc["base"]["ref"])
        gates.require_clean_checkout(dag_state.ownership_script(doc), info)
        if info["head"] == base_sha:
            raise RuntimeError("no commits produced above BASE %s" % base_sha[:12])
        checks = dag_state.check_stream_history(doc, s, info["head"])
    except (RuntimeError, ValueError, OSError) as exc:
        detail = str(exc)
        s.update(state="ownership_failed", last_error=detail)
        tstore.record_failure(sid, detail, ["ownership_violation"], session_id=session_id,
                              ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    s["ownership_evidence"] = {"ref": info["ref"], "base": base_sha, "checks": checks}
    tstore.update_attempt(sid, attempt, "completed", ref=info["ref"], detail="ownership PASS")
    s["last_error"] = None
    _check_downstream_staleness(doc, tstore, sid)

    if not s["verify"]:
        s["state"] = "verified"
        s["evidence_status"] = "PASS"
        s["verdict_ref"] = info["ref"]
        s["verdict_base"] = base_sha
        s["verified_against"] = dag_state.verified_against_snapshot(doc, s)
        tstore.finish_recovery_pass(sid, attempt, "felix ownership PASS (verify=false)", session_id=session_id, ref=info["ref"])
    else:
        s["state"] = "felix_done"
        s["evidence_status"] = None
    s.pop("needs_felix", None)


def process_vera_completion(doc, tstore, sid, attempt, session_id, status, result_text,
                             snap_path=None, review_worktree=None, review_candidate=None):
    s = doc["streams"][sid]
    base_sha = doc["base"]["sha"]

    try:
        if not snap_path or not os.path.isfile(snap_path):
            raise RuntimeError("missing read-only snapshot for Vera on %s" % sid)
        ro_script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
        ro_res = gates.run_readonly_verify(ro_script, snap_path, review_worktree or s["worktree"])
        if not ro_res["ok"]:
            raise RuntimeError(ro_res["stderr"] or ro_res["stdout"])
    except (RuntimeError, OSError) as exc:
        detail = "readonly verification failed during Vera: %s" % exc
        s["state"] = "failed"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["readonly_violation"], session_id=session_id,
                              ref=s.get("ref"), base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=s.get("ref"), detail=detail)
        return

    if status != "completed":
        detail = "vera session %s ended with status %s" % (session_id, status)
        s["state"] = "failed"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["vera_" + status], session_id=session_id,
                              ref=s.get("ref"), base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=s.get("ref"), detail=detail)
        return

    try:
        worktrees.pin_base(doc["repo"], doc["base"]["ref"])
        info = dag_state.bound_stream_checkout(doc, s)
        dag_state.check_stream_history(doc, s, info["head"])
        if review_worktree and review_worktree != s["worktree"]:
            review = worktrees.check_review_trial(doc["base"], review_worktree, review_candidate)
            gates.require_clean_checkout(dag_state.ownership_script(doc), review)
    except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
        detail = str(exc)
        s.update(state="failed", evidence_status="FAIL", last_error=detail)
        tstore.record_failure(sid, detail, ["stale_checkout"], session_id=session_id,
                              ref=s["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=s["ref"], detail=detail)
        return

    parsed = gates.parse_stream_verdict(result_text, expected_stream=sid)
    if not parsed:
        detail = "vera emitted missing or malformed STREAM binding line"
        s["state"] = "failed"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["malformed_verdict"], session_id=session_id,
                              ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    if (not dag_state.ref_matches(parsed["verdict_ref"], info["branch"], info["head"], doc["repo"])
            or not dag_state.sha_matches(parsed["verdict_base"], base_sha, doc["repo"])):
        detail = "stale or mismatched vera bindings: got REF=%s BASE=%s, expected %s@%s BASE=%s" % (
            parsed["verdict_ref"], parsed["verdict_base"], info["branch"], info["head"], base_sha
        )
        s["state"] = "stale"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["stale_verdict_binding"], session_id=session_id,
                              ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    expected_va = s["pending_verified_against"]
    if not dag_state.ref_maps_match(expected_va, parsed["verified_against"], doc["repo"]):
        detail = "vera VERIFIED_AGAINST %s does not match upstream snapshot %s" % (
            parsed["verified_against"], expected_va
        )
        s["state"] = "stale"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["stale_verified_against"], session_id=session_id,
                              ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    if parsed["status"] != "PASS":
        detail = "vera verdict %s: %s" % (parsed["status"], " ".join((result_text or "").split())[:240])
        s["state"] = "blocked" if parsed["status"] == "BLOCKED" else "failed"
        s["evidence_status"] = parsed["status"]
        s["verdict_ref"] = parsed["verdict_ref"]
        s["verdict_base"] = parsed["verdict_base"]
        s["verified_against"] = parsed["verified_against"]
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["vera_" + parsed["status"].lower().replace(" ", "_")],
                              session_id=session_id, ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    s["state"] = "verified"
    s["evidence_status"] = "PASS"
    s["verdict_ref"] = parsed["verdict_ref"]
    s["verdict_base"] = parsed["verdict_base"]
    s["verified_against"] = parsed["verified_against"]
    s["last_error"] = None
    if doc["mode"] == "dag":
        gate = dag_state.graph_gate(doc, tstore.task_dir, "invalidate", sid=sid)
        if not gate["ok"]:
            s["state"] = "stale"
            s["evidence_status"] = "FAIL"
            s["last_error"] = gate["stderr"] or gate["stdout"]
            tstore.record_failure(sid, s["last_error"], ["invalidate"], session_id=session_id,
                                  ref=info["ref"], base_sha=base_sha)
            tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=s["last_error"])
            return
    tstore.finish_recovery_pass(sid, attempt, "vera PASS", session_id=session_id, ref=info["ref"])


def attach_native_result(doc, tstore, sid, stage, cwd, ref, verdict, verdict_text, result_text, session_id):
    if sid not in doc["streams"] or stage not in ("felix", "vera"):
        raise ValueError("unknown stream or stage: %s/%s" % (sid, stage))
    s = doc["streams"][sid]
    act = s.get("active_session") or {}
    if s["state"] != stage + "_awaiting_native" or act.get("stage") != stage or act.get("session_id"):
        raise ValueError("stream %s is not awaiting native %s" % (sid, stage))
    expected_cwd = act.get("review_worktree") or s["worktree"]
    if cwd and os.path.realpath(cwd) != expected_cwd:
        raise ValueError("native %s was prepared for %s" % (stage, expected_cwd))
    tstore.flush_outbox(doc)
    if stage == "vera":
        if verdict or ref or not gates.parse_stream_verdict(verdict_text, expected_stream=sid):
            raise ValueError("attach native Vera's complete STREAM verdict with --verdict-file")
        observed_ref = s["ref"]
        result_text = verdict_text
    else:
        if verdict or verdict_text:
            raise ValueError("attach a verdict only for Vera")
        info = worktrees.checkout_info(expected_cwd, check_status=False)
        if ref and not dag_state.ref_matches(ref, info["branch"], info["head"], doc["repo"]):
            raise ValueError("native Felix REF does not match prepared worktree")
        observed_ref = info["ref"]
    attachment = {"session": session_id, "text": result_text or "", "ref": observed_ref}
    if act.get("attachment", attachment) != attachment:
        raise ValueError("a different native result is already being recorded for %s" % sid)
    act["attachment"] = attachment
    tstore.save_task(doc["tid"], doc)
    accept_native_attachment(doc, tstore, s)


def accept_native_attachment(doc, tstore, stream):
    act = stream["active_session"]
    attachment = act["attachment"]
    sid, attempt, session_id = stream["id"], act["attempt"], attachment["session"]
    with tstore.publish(doc) as outcome:
        if act["stage"] == "vera":
            process_vera_completion(doc, outcome, sid, attempt, session_id, "completed", attachment["text"],
                                     snap_path=act["snap_path"], review_worktree=act.get("review_worktree"),
                                     review_candidate=act.get("review_candidate"))
        else:
            try:
                info = worktrees.checkout_info(stream["worktree"], check_status=False)
                if info["ref"] != attachment["ref"]:
                    raise RuntimeError("native Felix checkout changed after attachment")
            except (RuntimeError, OSError) as exc:
                stream.update(state="ownership_failed", last_error=str(exc))
                outcome.record_failure(sid, str(exc), ["stale_checkout"], session_id=session_id, ref=attachment["ref"])
                outcome.update_attempt(sid, attempt, "failed", detail=str(exc))
            else:
                process_felix_completion(doc, outcome, sid, attempt, session_id or ("native-" + sid),
                                          "completed", attachment["text"])
        outcome.bind_native_session(sid, attempt, session_id)
        stream["active_session"] = None
