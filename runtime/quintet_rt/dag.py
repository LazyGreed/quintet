"""Event-driven DAG and single-stream fast-path task orchestrator (Python 3.8+ stdlib)."""
import time

from . import dag_completion, dag_handoff, dag_integration, dag_reconcile, dag_schedule, dag_state
from . import notify, policy, supervisor
from .dag_handoff import supervisor_prompt as supervisor_prompt
from .dag_integration import check_integration_checkout as _check_integration_checkout
from .dag_spec import validate_spec as validate_spec
from .dag_submit import submit_task as submit_task


def build_handoff(store, tid, stream_id=None, stage="felix"):
    doc, _, _ = dag_state.load_task(store, tid)
    return dag_handoff.build_handoff(doc, stream_id, stage)


def _reconcile_task(store, doc, tstore, cfg=None, continue_dispatch=False):
    # Resolve the checkout check here so crash tests can interrupt the live recovery path.
    return dag_reconcile.reconcile_task(
        store, doc, tstore, cfg=cfg, continue_dispatch=continue_dispatch,
        check_checkout=_check_integration_checkout,
    )


def step_task(store, cfg, tid, wait=False, timeout=None, auto_retry=True):
    """Serialize advance, then wait without holding the task lock."""
    with dag_state.locked_task(store, tid) as (doc, tstore, tdir):
        dispatched = _reconcile_task(store, doc, tstore, cfg=cfg, continue_dispatch=True)
        dispatched.extend(dag_schedule.dispatch_ready_streams(store, cfg, doc, tstore, tdir, auto_retry))
        out = dag_state.save_summary(doc, tstore, auto_retry=auto_retry)
        active_ids = [act["session_id"] for s in doc["streams"].values()
                      for act in [s.get("active_session")] if act and act["session_id"] and not act.get("dispatch_pending")]
    if wait and active_ids:
        notify.wait_sessions(store, active_ids, any_mode=True, timeout=timeout, reconcile_fn=supervisor.reconcile_one)
        out = status_task(store, tid, auto_retry=auto_retry)
    out["dispatched"] = dispatched
    return out


def run_task(store, cfg, tid, timeout=None, land=False, auto_retry=True, cleanup=False):
    """Drive a task until all runtime work completes, blocks, or awaits native handoff."""
    end = time.monotonic() + timeout if timeout is not None else None
    while True:
        left = (end - time.monotonic()) if end is not None else None
        if left is not None and left <= 0:
            doc, tstore, _ = dag_state.load_task(store, tid)
            res = dag_state.summary_doc(doc, tstore)
            res["timed_out"] = True
            return res
        res = step_task(store, cfg, tid, wait=True, timeout=left, auto_retry=auto_retry)
        if land and res["status"] in ("verified", "assembling"):
            return land_task(store, cfg, tid, cleanup=cleanup)
        if res["status"] == "verified":
            return res
        if res["status"] != "running":
            return res


def attach_stream(store, tid, sid, stage="felix", cwd=None, ref=None, verdict=None,
                  verdict_text=None, result_text=None, session_id=None):
    """Complete a registered native stage using the prepared checkout and attempt."""
    with dag_state.locked_task(store, tid) as (doc, tstore, _):
        dag_completion.attach_native_result(
            doc, tstore, sid, stage, cwd, ref, verdict, verdict_text, result_text, session_id,
        )
        dag_integration.reconcile_integration(doc, tstore, check_checkout=_check_integration_checkout)
        return dag_state.save_summary(doc, tstore)


def land_task(store, cfg, tid, integration_branch=None, combined_verdict_text=None,
              combined_verify=False, cleanup=False):
    """Prepare the dedicated checkout and accept a separately observed combined verdict."""
    if combined_verify and combined_verdict_text is not None:
        raise ValueError("choose --combined-verify or --combined-verdict-file")
    with dag_state.locked_task(store, tid) as (doc, tstore, tdir):
        _reconcile_task(store, doc, tstore)
        return dag_integration.land_locked(
            store, cfg, doc, tstore, tdir, integration_branch, combined_verdict_text,
            combined_verify, cleanup, check_checkout=_check_integration_checkout,
        )


def resume_task(store, cfg, tid, run=False, timeout=None):
    """Reconcile live sessions and finish durable dispatch or assembly intents."""
    with dag_state.locked_task(store, tid) as (doc, tstore, tdir):
        _reconcile_task(store, doc, tstore, cfg=cfg, continue_dispatch=True)
        integration = doc.get("integration") or {}
        if integration.get("status") == "assembling" and (integration.get("assembly") or "assembly_inputs" in integration):
            out = dag_integration.land_locked(store, cfg, doc, tstore, tdir, check_checkout=_check_integration_checkout)
        else:
            out = dag_state.save_summary(doc, tstore)
    return run_task(store, cfg, tid, timeout=timeout) if run else out


def status_task(store, tid, auto_retry=False):
    with dag_state.locked_task(store, tid) as (doc, tstore, _):
        _reconcile_task(store, doc, tstore)
        return dag_state.save_summary(doc, tstore, auto_retry=auto_retry)


def retry_task(store, tid, sid, evidence, brief=None, action="retry"):
    with dag_state.locked_task(store, tid) as (doc, tstore, _):
        _reconcile_task(store, doc, tstore)
        if sid == "integration":
            if action in ("strategy", "replan"):
                record = tstore.record_strategy_change if action == "strategy" else tstore.record_replan
                record(sid, evidence)
                return dag_state.save_summary(doc, tstore)
            if not doc.get("integration") or doc["integration"]["status"] != "FAIL":
                raise ValueError("integration retry requires a recorded integration failure")
            if brief is not None:
                raise ValueError("integration retry does not accept a Felix brief")
            return dag_integration.land_locked(
                store, None, doc, tstore, tstore.task_dir, retry_evidence=evidence,
                check_checkout=_check_integration_checkout,
            )
        if sid not in doc["streams"]:
            raise ValueError("unknown stream %s" % sid)
        s = doc["streams"][sid]
        if s.get("active_session") or s.get("cleaned_up"):
            raise ValueError("stream %s has a registered stage or was cleaned up" % sid)
        for other in doc["streams"].values():
            if other.get("active_session") and sid in dag_state.upstream_ids(doc, other):
                raise policy.Blocked("dependent stream %s still has a registered stage" % other["id"])
        if action == "strategy":
            tstore.record_strategy_change(sid, evidence)
        elif action == "replan":
            tstore.record_replan(sid, evidence)
        with tstore.publish(doc) as outcome:
            if action == "retry":
                outcome.record_failure(sid, evidence, ["coordinator_retry"], ref=s["ref"], base_sha=doc["base"]["sha"])
            if brief is not None:
                s["brief"] = brief
            s.update(state="ready", evidence_status=None, last_error=evidence)
        return dag_state.save_summary(doc, tstore)
