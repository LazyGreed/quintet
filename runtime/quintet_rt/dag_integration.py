"""Integration assembly, verification, and interrupted Git operations."""
import os
import time

from . import config, dag_handoff, dag_state, events, gates, notify, policy, recovery, state, supervisor, worktrees


def land_locked(store, cfg, doc, tstore, tdir, integration_branch=None, verdict=None,
                combined_verify=False, cleanup=False, retry_evidence=None, *, check_checkout):
    base = doc["base"]
    int_branch = integration_branch or doc["integration_branch"]
    if int_branch in {base["branch"]} | {s["branch"] for s in doc["streams"].values()}:
        raise ValueError("integration branch must differ from target and stream branches")
    dag_mode = doc["mode"] == "dag"
    if not dag_mode and (combined_verify or verdict is not None):
        raise ValueError("combined verification is for DAG tasks")
    if combined_verify and config.route(cfg, "vera") != "runtime":
        raise ValueError("Vera is native. Use task handoff and provide --combined-verdict-file")
    integration = doc.get("integration")
    inputs = _integration_inputs(doc)
    if integration and integration["branch"] != int_branch:
        raise ValueError("integration already prepared on %s" % integration["branch"])
    if verdict is not None and (not integration or integration["status"] != "prepared"
                                or integration["input_refs"] != inputs or integration.get("session_id")):
        if (integration and integration["status"] == "PASS" and integration.get("verdict")
                and gates.parse_join_verdict(verdict) == integration["verdict"]):
            return dag_state.save_summary(doc, tstore)
        raise ValueError("prepare the current integration worktree with task land before providing a verdict")
    if not all(s["state"] == "verified" for s in doc["streams"].values()):
        if integration and integration["status"] == "FAIL":
            return dict(dag_state.save_summary(doc, tstore), status="blocked", reason="landing requires verified streams")
        raise RuntimeError("cannot land until every stream is verified")
    if integration and integration["status"] == "PASS":
        if cleanup and not dag_mode:
            _cleanup_fast_stream(doc, tstore)
        return dag_state.save_summary(doc, tstore)
    if not integration:
        root = dag_state.new_worktree_root(doc)
        dag_state.claim_migrated_namespace(doc, tstore, root)
        integration = {"branch": int_branch, "worktree": os.path.join(root, doc["tid"], "_integration"),
                       "worktree_root": root, "head": None, "ref": None, "input_refs": {},
                       "status": "assembling", "create_operation": doc["tid"]}
        doc.update(integration=integration, integration_branch=int_branch)
    sess = integration.get("session_id")
    if sess and integration["status"] == "FAIL" and os.path.isfile(store.path(sess, "session.json")):
        supervisor.reconcile_one(store, sess)
        if store.read(sess)["status"] not in events.TERMINAL:
            raise policy.Blocked("previous combined reviewer still active: %s" % sess)
    if integration["status"] != "prepared":
        if not integration.get("assembly"):
            attempt = tstore.next_binding_attempt("integration")
            integration.update(attempt=attempt, status="assembling")
            integration.pop("session_id", None)
            integration.pop("dispatch_pending", None)
            integration["assembly"] = {"inputs": inputs, "operation": "%s/integration/%d" % (doc["tid"], attempt),
                                       "timestamp": int(time.time()), "from_head": integration["head"],
                                       "evidence": retry_evidence or "assemble and verify integration"}
            tstore.save_task(doc["tid"], doc)
        attempt = integration["attempt"]
        try:
            tstore.reserve_attempt("integration", attempt, "recheck",
                                   integration["assembly"].get("evidence", "assemble and verify integration"),
                                   None, "vera" if dag_mode else "felix", "combined",
                                   integration["ref"], base["sha"])
        except recovery.RecoveryBlocked as exc:
            integration["status"] = "FAIL"
            if not integration.get("last_error"):
                integration["last_error"] = str(exc)
            integration.pop("assembly", None)
            return dag_state.save_summary(doc, tstore)
        fingerprint = "invalidate"
        try:
            _validate_landing_inputs(doc, tstore)
            fingerprint = "assembly"
            info = _assemble_integration(doc, tstore, check_checkout)
            fingerprint = "integration_verification"
            _check_integration_binding(doc, info)
            _validate_landing_inputs(doc, tstore)
            if dag_mode:
                snap = dag_state.snapshot(doc, tdir, "integration-%d" % attempt, integration["worktree"])
                integration.update(status="prepared", snap_path=snap, last_error=None)
                integration.pop("assembly", None)
                dag_state.save_summary(doc, tstore)
            else:
                with tstore.publish(doc) as outcome:
                    integration.update(status="PASS", last_error=None)
                    integration.pop("assembly", None)
                    outcome.finish_recovery_pass("integration", attempt, "integration ownership PASS",
                                                 ref=integration["ref"])
                if cleanup:
                    _cleanup_fast_stream(doc, tstore)
        except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
            _integration_failure(doc, tstore, str(exc), fingerprint)
            return dag_state.save_summary(doc, tstore)
    if combined_verify:
        verdict = _run_combined_vera(store, cfg, doc, tstore)
    elif verdict is not None:
        integration["pending_verdict"] = verdict
        tstore.save_task(doc["tid"], doc)
    if verdict is not None:
        _accept_combined(doc, tstore, verdict)
    return dag_state.save_summary(doc, tstore)


def _cleanup_fast_stream(doc, tstore):
    s = doc["streams"][doc["order"][0]]
    if s.get("cleaned_up"):
        return
    if not s.get("worktree_managed"):
        s["cleanup_error"] = "cleanup requires a stream checkout created by this runtime"
    else:
        if not s.get("cleanup_requested"):
            s["cleanup_requested"] = True
            tstore.save_task(doc["tid"], doc)
        s["cleaned_up"], s["cleanup_error"] = worktrees.remove_worktree(
            doc["repo"], s["worktree"], s["ref"], doc["integration"]["head"],
            lambda info: gates.require_clean_checkout(dag_state.ownership_script(doc), info))
        s.pop("cleanup_requested", None)
    tstore.save_task(doc["tid"], doc)


def _integration_inputs(doc):
    return {sid: doc["streams"][sid]["ref"] for sid in doc["order"]}


def _validate_landing_inputs(doc, tstore):
    if doc["mode"] == "dag":
        dag_state.require_gate(dag_state.graph_gate(doc, tstore.task_dir, "invalidate"), "invalidate")
        return
    s = doc["streams"][doc["order"][0]]
    if s.get("cleaned_up"):
        # Cleanup removes the source worktree. The branch and reviewed commit still bind the result.
        _, head, _ = worktrees.git(doc["repo"], "show-ref", "--hash", "--verify", "refs/heads/" + s["branch"])
        info = {"branch": s["branch"], "head": head.strip()}
        source = dict(s, worktree=doc["repo"])
    else:
        info = dag_state.bound_stream_checkout(doc, s)
        source = s
    if (s["state"] != "verified" or s["evidence_status"] != "PASS"
            or not dag_state.ref_matches(s["ref"], info["branch"], info["head"], doc["repo"])
            or not dag_state.ref_matches(s["verdict_ref"], info["branch"], info["head"], doc["repo"])
            or not dag_state.sha_matches(s["verdict_base"], doc["base"]["sha"], doc["repo"])
            or s["verified_against"]):
        raise RuntimeError("stream %s has stale or missing review bindings" % s["id"])
    dag_state.check_stream_history(doc, source, info["head"])


def _integration_checkout_info(doc):
    integration = doc["integration"]
    cwd = integration["worktree"]
    info = worktrees.check_stream_worktree(cwd, doc["base"], integration["branch"])
    if info["worktree"] != cwd:
        raise RuntimeError("integration path changed: %s" % cwd)
    return info


def check_integration_checkout(doc):
    info = _integration_checkout_info(doc)
    gates.require_clean_checkout(dag_state.ownership_script(doc), info)
    return info


def _check_integration_binding(doc, info=None, *, check_tree=True, check_checkout=check_integration_checkout):
    integration = doc["integration"]
    if info is None:
        info = check_checkout(doc) if check_tree else _integration_checkout_info(doc)
    elif worktrees.checkout_info(info["worktree"], check_status=False)["ref"] != info["ref"]:
        raise RuntimeError("integration ref changed during checks: %s" % info["worktree"])
    if info["ref"] != integration["ref"]:
        raise RuntimeError("integration ref changed (expected %s, current %s)" % (integration["ref"], info["ref"]))
    if integration["input_refs"] != _integration_inputs(doc):
        raise RuntimeError("integration inputs changed")
    if check_tree:
        _check_integration_history(doc, info, integration["input_refs"])
    return info


def _check_integration_history(doc, info, inputs):
    tips = [worktrees.parse_branch_ref(ref)[1] for ref in inputs.values()]
    worktrees.check_integration_assembly(info["worktree"], doc["base"]["sha"], info["head"], tips)
    if doc["mode"] == "fast" and tips != [info["head"]]:
        raise RuntimeError("fast integration HEAD must equal its reviewed stream tip")


def _check_legacy_assembly(integration, info):
    if "assembly_inputs" in integration and info["ref"] != integration["ref"]:
        raise RuntimeError("legacy integration assembly has no recorded candidate (current %s). "
                           "Preserve any work you need, restore the integration worktree to %s, "
                           "then run task retry for integration" % (info["ref"], integration["ref"]))


def _assemble_integration(doc, tstore, check_checkout):
    integration = doc["integration"]
    intent = integration["assembly"]
    base = doc["base"]["sha"]
    if intent["inputs"] != _integration_inputs(doc):
        raise RuntimeError("integration inputs changed during assembly")
    creating = integration["head"] is None
    root = integration.get("worktree_root", doc["worktree_root"])
    if creating:
        worktrees.create_integration_worktree(doc["repo"], root, integration["worktree"], base,
                                             integration["branch"], integration["create_operation"])
    info = _integration_checkout_info(doc)
    if creating:
        if info["head"] != base:
            raise RuntimeError("new integration worktree does not match BASE")
        integration.update(head=base, ref=info["ref"])
        intent["from_head"] = base
        tstore.save_task(doc["tid"], doc)
    _check_legacy_assembly(integration, info)
    if integration["input_refs"] == intent["inputs"]:
        gates.require_clean_checkout(dag_state.ownership_script(doc), info)
        return info
    if "candidate" not in intent:
        if info["head"] != intent["from_head"]:
            unpublished = integration.get("unpublished_assembly")
            if unpublished and unpublished["inputs"] == intent["inputs"]:
                reconciled = _reconcile_assembly(doc, tstore, unpublished, check_checkout)
                if reconciled:
                    return reconciled
            raise RuntimeError("restore the recorded integration ref %s before retrying" % integration["ref"])
        integration.pop("unpublished_assembly", None)
        entries = [dag_state.integration_entry(doc, sid) for sid in doc["order"]]
        reflogs = worktrees.assembly_reflogs(info["worktree"], info["branch"])
        candidate = worktrees.integration_candidate(doc["repo"], base, entries, intent["operation"],
                                                    intent["timestamp"])
        worktrees.check_integration_assembly(doc["repo"], base, candidate, [e["head"] for e in entries])
        worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git).check_commit(candidate)
        intent.update(candidate=candidate, from_reflogs=reflogs)
        integration.pop("assembly_inputs", None)
        tstore.save_task(doc["tid"], doc)
    reconciled = _reconcile_assembly(doc, tstore, intent, check_checkout)
    if reconciled:
        return reconciled
    _validate_landing_inputs(doc, tstore)
    placement = worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git)
    with placement.locked():
        placement.prepare(info["worktree"], intent["from_head"], branch=integration["branch"], recover=True)
        placement.check_commit(intent["candidate"])
        worktrees.apply_integration_candidate(info["worktree"], intent["candidate"], intent["operation"],
                                              intent["from_head"], integration["branch"], intent["from_reflogs"])
    reconciled = _reconcile_assembly(doc, tstore, intent, check_checkout)
    if not reconciled:
        raise RuntimeError("Git did not install the integration candidate")
    return reconciled


def _reconcile_assembly(doc, tstore, intent, check_checkout):
    integration = doc["integration"]
    if intent["inputs"] != _integration_inputs(doc):
        raise RuntimeError("integration inputs changed during assembly")
    info = check_checkout(doc)
    if integration["input_refs"] == intent["inputs"]:
        return _check_integration_binding(doc, info)
    reflogs = worktrees.assembly_reflogs(info["worktree"], info["branch"])
    candidate = intent["candidate"]
    expected = "%s\tquintet assemble %s: updating HEAD" % (candidate, intent["operation"])
    unchanged = info["head"] == intent["from_head"] and reflogs == intent["from_reflogs"]
    if unchanged and candidate != info["head"]:
        return False
    if info["head"] != candidate or (not unchanged and reflogs != [expected, expected]):
        raise RuntimeError("integration worktree changed during interrupted assembly (current %s). "
                           "Restore the recorded integration ref %s before retrying" % (info["ref"], integration["ref"]))
    _check_integration_history(doc, info, intent["inputs"])
    integration.update(head=info["head"], ref=info["ref"], input_refs=intent["inputs"])
    integration.pop("unpublished_assembly", None)
    tstore.save_task(doc["tid"], doc)
    return info


def reconcile_integration(doc, tstore, *, check_checkout):
    integration = doc.get("integration")
    if not integration or integration["status"] == "FAIL":
        return
    try:
        if integration["status"] == "assembling":
            intent = integration.get("assembly") or {}
            if intent.get("candidate"):
                _validate_landing_inputs(doc, tstore)
                _reconcile_assembly(doc, tstore, intent, check_checkout)
            elif not intent and integration.get("head"):
                info = check_checkout(doc)
                _check_legacy_assembly(integration, info)
                if info["ref"] != integration["ref"]:
                    raise RuntimeError("integration ref changed before the candidate was recorded")
            return
        if integration["status"] == "PASS" and doc["mode"] == "dag":
            _verify_join(doc, tstore, integration.get("verdict"))
        else:
            if integration["status"] == "PASS" and doc["streams"][doc["order"][0]].get("cleanup_requested"):
                _check_integration_binding(doc, check_checkout=check_checkout)
                _cleanup_fast_stream(doc, tstore)
            _validate_landing_inputs(doc, tstore)
            _check_integration_binding(doc, check_checkout=check_checkout)
    except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
        _integration_failure(doc, tstore, str(exc), "stale_integration")


def _verify_join(doc, tstore, verdict):
    _check_integration_binding(doc, check_tree=False)
    dag_state.require_gate(dag_state.graph_gate(doc, tstore.task_dir, "join", verdict=verdict), "join")


def _integration_failure(doc, tstore, detail, fingerprint):
    integration = doc["integration"]
    with tstore.publish(doc) as outcome:
        outcome.record_failure("integration", detail, [fingerprint], ref=integration["ref"],
                               base_sha=doc["base"]["sha"])
        if integration["status"] in ("assembling", "prepared") and integration.get("attempt"):
            outcome.update_attempt("integration", integration["attempt"], "failed", detail=detail)
        integration.update(status="FAIL", last_error=detail)
        intent = integration.pop("assembly", None)
        if intent and intent.get("candidate") and integration["input_refs"] != intent["inputs"]:
            # Git may have applied the candidate before checkout validation failed.
            integration["unpublished_assembly"] = intent
        integration.pop("dispatch_pending", None)
        integration.pop("pending_verdict", None)
    dag_state.save_summary(doc, tstore)


def reconcile_combined_session(store, cfg, doc, tstore, integration, continue_dispatch):
    if integration.get("status") == "prepared":
        if "pending_verdict" in integration:
            _accept_combined(doc, tstore, integration["pending_verdict"])
        elif integration.get("dispatch_pending"):
            if continue_dispatch:
                _dispatch_combined(store, cfg, doc, tstore)
            else:
                operation = "%s/integration/%d" % (doc["tid"], integration["attempt"])
                if supervisor.adopt_session(store, integration["session_id"], operation, "vera",
                                            integration["worktree"], "integration"):
                    _publish_combined_dispatch(doc, tstore)
    session_id = integration.get("session_id")
    if session_id and integration["status"] == "prepared" and not integration.get("dispatch_pending"):
        if not os.path.isfile(store.path(session_id, "session.json")):
            _integration_failure(doc, tstore, "missing session after combined dispatch", "combined_interrupted")
            return
        supervisor.reconcile_one(store, session_id)
        status = store.read(session_id)["status"]
        if status == "completed":
            _accept_combined(doc, tstore, _combined_result(store, session_id))
        elif status in events.TERMINAL:
            _integration_failure(doc, tstore, "combined review ended with status %s" % status, "combined_session_failed")


def _run_combined_vera(store, cfg, doc, tstore):
    if config.route(cfg, "vera") != "runtime":
        raise ValueError("Vera is native. Use task handoff and provide --combined-verdict-file")
    integration = doc["integration"]
    sess = integration.get("session_id")
    if not sess:
        sess = state.new_id()
        integration.update(session_id=sess, dispatch_pending=True)
        tstore.save_task(doc["tid"], doc)
    if integration.get("dispatch_pending"):
        _dispatch_combined(store, cfg, doc, tstore)
        if integration["status"] == "FAIL":
            return None
    done, _ = notify.wait_sessions(store, [sess], timeout=doc["timeout"], reconcile_fn=supervisor.reconcile_one)
    if not done:
        raise policy.Blocked("combined review still running: %s" % sess)
    if store.read(sess)["status"] != "completed":
        _integration_failure(doc, tstore, "combined review did not complete: %s" % sess, "combined_session_failed")
        return None
    return _combined_result(store, sess)


def _dispatch_combined(store, cfg, doc, tstore):
    integration = doc["integration"]
    sess, attempt = integration["session_id"], integration["attempt"]
    try:
        cwd = integration["worktree"]
        dag_state.guard_task_checkout(store, doc, cwd, "read")
        operation = "%s/integration/%d" % (doc["tid"], attempt)
        if not supervisor.adopt_session(store, sess, operation, "vera", cwd, "integration"):
            if config.route(cfg, "vera") != "runtime":
                raise policy.Blocked("combined reviewer has no runtime binding")
            prompt = dag_handoff.supervisor_prompt(
                doc["quintet_root"], "vera", "read", "integration", (),
                dag_handoff.build_handoff(doc, None, "combined"),
            )
            supervisor.start_session(store, "vera", cfg["agents"]["vera"], cwd, prompt,
                                     stream="integration", timeout=doc["timeout"],
                                     session_id=sess, operation=operation)
    except (policy.Blocked, config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        _integration_failure(doc, tstore, str(exc), "combined_dispatch")
        return
    _publish_combined_dispatch(doc, tstore)


def _publish_combined_dispatch(doc, tstore):
    integration = doc["integration"]
    with tstore.publish(doc) as outcome:
        del integration["dispatch_pending"]
        outcome.bind_native_session("integration", integration["attempt"], integration["session_id"])


def _combined_result(store, sid):
    journal = events.read_events(store.path(sid, "events.jsonl"))
    if journal and journal[-1]["type"] == "session.finished" and journal[-1]["status"] == "completed":
        return journal[-1]["result_text"] or ""
    return ""


def _accept_combined(doc, tstore, verdict_text):
    integration = doc["integration"]
    observed = gates.parse_join_verdict(verdict_text)
    base = doc["base"]["sha"]
    if not observed or not (
        dag_state.ref_matches(observed["integration_ref"], integration["branch"], integration["head"], doc["repo"])
        and dag_state.sha_matches(observed["verdict_base"], base, doc["repo"])
        and dag_state.ref_maps_match(integration["input_refs"], observed["input_refs"], doc["repo"])
    ):
        _integration_failure(
            doc, tstore, "combined verdict bindings do not match the prepared worktree", "combined_binding",
        )
        return
    script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    result = gates.run_readonly_verify(script, integration["snap_path"], integration["worktree"])
    if not result["ok"] or observed["status"] != "PASS":
        detail = result["stderr"] or result["stdout"] if not result["ok"] else "combined verdict %s" % observed["status"]
        _integration_failure(doc, tstore, detail, "combined_readonly" if not result["ok"] else "combined_verdict")
        return
    try:
        _verify_join(doc, tstore, observed)
    except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
        _integration_failure(doc, tstore, str(exc), "join")
        return
    with tstore.publish(doc) as outcome:
        integration.update(status="PASS", verdict=observed, last_error=None)
        integration.pop("pending_verdict", None)
        outcome.finish_recovery_pass("integration", integration["attempt"], "combined join PASS", ref=integration["ref"])
