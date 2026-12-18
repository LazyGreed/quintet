"""Task locking, shared checkout checks, and status projections."""
from contextlib import contextmanager
from contextvars import ContextVar
import os

from . import config, dag_handoff, events, gates, policy, recovery, state, worktrees

_OWNERSHIP_CACHE = ContextVar("task_ownership_cache", default=None)


def task_dir(store, tid):
    if not state.ID_RE.fullmatch(tid or ""):
        raise ValueError("invalid task id %r" % (tid,))
    return os.path.join(store.root, "tasks", tid)


def load_task(store, tid):
    tdir = task_dir(store, tid)
    if not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
        raise ValueError("unknown task %r" % (tid,))
    tstore = recovery.TaskStore(tdir)
    doc = tstore.load_task(tid)
    tstore.project = doc["project"]
    tstore.quintet_root = doc["quintet_root"]
    tstore.retry_limit = doc.get("retry_limit", recovery.DEFAULT_LIMIT)
    return doc, tstore, tdir


@contextmanager
def locked_task(store, tid):
    tdir = task_dir(store, tid)
    if not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
        raise ValueError("unknown task %r" % tid)
    with state.advance_guard(os.path.join(tdir, "advance.lock")):
        token = _OWNERSHIP_CACHE.set({})
        try:
            yield load_task(store, tid)
        finally:
            _OWNERSHIP_CACHE.reset(token)


def sha_matches(expected, observed, repo=None):
    if not expected or not observed or not observed.startswith(expected.lower()):
        return False
    if expected.lower() == observed:
        return True
    if not repo:
        return False
    rc, out, _ = worktrees.git(repo, "rev-parse", "--verify", "--end-of-options",
                              expected.lower() + "^{commit}", check=False)
    return rc == 0 and out.strip() == observed


def ref_matches(expected_ref, actual_branch, actual_sha, repo=None):
    eb, esha = worktrees.parse_branch_ref(expected_ref)
    if not eb or not esha:
        return False
    return eb == actual_branch and sha_matches(esha, actual_sha, repo)


def ref_maps_match(expected, observed, repo):
    return expected.keys() == observed.keys() and all(
        ref_matches(observed[sid], *worktrees.parse_branch_ref(ref), repo=repo)
        for sid, ref in expected.items()
    )


def ownership_script(doc):
    return gates.find_script("check-ownership.sh", project=doc["project"], quintet_root=doc["quintet_root"])


def check_stream_history(doc, stream, head):
    base = doc["base"]["sha"]
    script = ownership_script(doc)
    argv, result = gates.check_committed_ownership(
        script, stream["worktree"], base, head, stream["write"], _OWNERSHIP_CACHE.get(),
    )
    if not result["ok"]:
        detail = result["stderr"] or result["stdout"]
        marker = detail.partition("\n")[0]
        if marker == "ownership-range: merge":
            raise RuntimeError("stream %s requires linear history without merge commits above BASE" % stream["id"])
        if marker.startswith("ownership-range: commit "):
            raise RuntimeError("ownership check failed at commit %s: %s" % (marker.split()[-1][:12], detail))
        raise RuntimeError("ownership check failed: %s" % detail)
    branch_ref = "refs/heads/" + stream["branch"]
    if stream.get("cleaned_up"):
        ref = branch_ref
    else:
        _, actual_branch, _ = worktrees.git(stream["worktree"], "symbolic-ref", "HEAD")
        if actual_branch.strip() != branch_ref:
            raise RuntimeError("stream %s branch changed during the ownership check" % stream["id"])
        ref = "HEAD"
    _, actual_head, _ = worktrees.git(stream["worktree"], "rev-parse", "--verify", ref)
    if actual_head.strip() != head:
        raise RuntimeError("stream %s HEAD changed during the ownership check" % stream["id"])
    _check_base_tip(doc)
    commits, _, net = ("\n" + result["stdout"]).partition("\nNET ")
    if not net.startswith("OWNERSHIP PASS:"):
        raise RuntimeError("ownership checker did not report a net patch result")
    summary = "\n".join([net.partition("\n")[0], *commits.strip().splitlines()])
    return [{"argv": argv, "rc": result["rc"], "summary": summary}]


def _check_base_tip(doc):
    base = doc["base"]
    _, tip, _ = worktrees.git(doc["repo"], "show-ref", "--verify", "--hash", "refs/heads/" + base["branch"])
    if tip.strip() != base["sha"]:
        raise RuntimeError("base ref stale: expected %s got %s@%s" % (base["ref"], base["branch"], tip.strip()))


def bound_stream_checkout(doc, stream):
    info = worktrees.check_stream_worktree(stream["worktree"], doc["base"], stream["branch"])
    gates.require_clean_checkout(ownership_script(doc), info)
    if not ref_matches(stream.get("ref"), info["branch"], info["head"], doc["repo"]):
        raise RuntimeError("stream %s checkout changed (expected %s, current %s)" % (
            stream["id"], stream.get("ref"), info["ref"]))
    return info


def guard_task_checkout(store, doc, cwd, access):
    worktrees.validate_state_root(doc["repo"], store.root, worktree_root=doc["worktree_root"])
    if policy.inside(store.root, cwd):
        raise ValueError("runtime state is inside the worker checkout: %s" % cwd)
    config.guard_cwd(worktrees.project_root(doc["project"]), cwd, access)


def new_worktree_root(doc):
    saved_root = doc["worktree_root"]
    if "worktree_root_explicit" in doc:
        return saved_root
    old_repo = doc["repo"]
    sibling = os.path.realpath(os.path.join(os.path.dirname(old_repo), ".quintet-worktrees"))
    # The old temp parent came from tempfile.gettempdir() and could differ on resume.
    temp_name = "quintet-wt-" + state.digest(old_repo)
    if saved_root == sibling or os.path.basename(saved_root) == temp_name:
        return worktrees.default_worktree_root(old_repo)
    return saved_root


def claim_migrated_namespace(doc, tstore, root):
    if "worktree_root_explicit" in doc or root == doc["worktree_root"]:
        return
    placement = worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git)
    binding = {"state": os.path.realpath(tstore.task_dir), "root": root}
    authorized = [stream["worktree"] for stream in doc["streams"].values()]
    with placement.locked():
        placement.validate_root()
        if not placement.check_task(doc["tid"], binding, authorized, existing_task=True):
            placement.reserve_task(doc["tid"], binding)


def snapshot(doc, tdir, label, cwd):
    script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    path = os.path.join(tdir, "snapshots", label + ".snap")
    result = gates.run_readonly_snapshot(script, cwd, path)
    if not result["ok"]:
        raise RuntimeError("check-readonly.sh snapshot failed: %s" % (result["stderr"] or result["stdout"]))
    return path


def graph_gate(doc, tdir, command, sid=None, verdict=None):
    script = gates.find_script("check-graph.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    ev_path = os.path.join(tdir, "evidence")
    evidence_streams = []
    for k in doc["order"]:
        s = doc["streams"][k]
        direct = set(s["depends"]) | set(s["read_depends"])
        va = s.get("verified_against") or {}
        if any(dep not in direct for dep in va):
            s = dict(s, verified_against={dep: ref for dep, ref in va.items() if dep in direct})
        evidence_streams.append(s)
    gates.emit_evidence(evidence_streams, verdict, ev_path)
    integration = doc["integration"] if command == "join" else None
    return gates.run_check_graph(
        script, command, os.path.join(tdir, "plan"), doc["base"]["ref"], ev_path, doc["repo"], stream_id=sid,
        integration_ref=integration["ref"] if integration else None,
        integration_wt=integration["worktree"] if integration else None,
    )


def require_gate(result, phase):
    if not result["ok"]:
        raise RuntimeError("check-graph.sh %s failed: %s" % (phase, result["stderr"] or result["stdout"]))


def upstream_ids(doc, stream):
    pending = list(stream["depends"] + stream["read_depends"])
    seen = set()
    while pending:
        sid = pending.pop()
        if sid in seen:
            continue
        seen.add(sid)
        upstream = doc["streams"][sid]
        pending.extend(upstream["depends"] + upstream["read_depends"])
    return seen


def _dependencies_verified(doc, stream):
    return all(doc["streams"][sid]["state"] == "verified" for sid in upstream_ids(doc, stream))


def verified_against_snapshot(doc, stream):
    upstream = upstream_ids(doc, stream)
    va = {}
    for up_id in doc["order"]:
        if up_id in upstream:
            up = doc["streams"][up_id]
            if up.get("ref"):
                va[up_id] = up["ref"]
    return va


def integration_entry(doc, sid):
    s = doc["streams"][sid]
    return {"id": sid, "head": s["head"]}


def next_stage(doc, stream, scopes, auto_retry):
    if not _dependencies_verified(doc, stream):
        return None
    status = stream["state"]
    retry = scopes.get(stream["id"], {})
    retry_ready = retry.get("state", "ready") == "ready"
    if status == "pending":
        return "felix"
    if status == "ready":
        return "felix" if retry_ready else None
    if status == "felix_done":
        return "vera"
    if auto_retry and retry_ready and status == "stale":
        if stream.get("needs_felix") or not stream["verify"]:
            return "felix"
        return "vera"
    if auto_retry and retry_ready and status in ("failed", "ownership_failed"):
        return "felix"
    return None


def _refresh_task_status(doc, scopes=None, auto_retry=False):
    streams = list(doc["streams"].values())
    states = {s["state"] for s in streams}
    integration = doc.get("integration") or {}
    if states == {"verified"}:
        if integration.get("status") == "FAIL":
            ledger = (scopes or {}).get("integration", {})
            doc["status"] = "failed" if ledger.get("state") == "ready" else "blocked"
        elif integration.get("status") == "prepared" and integration.get("session_id"):
            doc["status"] = "running"
        else:
            doc["status"] = {"PASS": "landed", "prepared": "awaiting_combined",
                             "assembling": "assembling"}.get(integration.get("status"), "verified")
    elif states & {"felix_running", "vera_running"} or any(
        next_stage(doc, s, scopes or {}, auto_retry) for s in streams
    ):
        doc["status"] = "running"
    elif states & {"felix_awaiting_native", "vera_awaiting_native"}:
        doc["status"] = "awaiting_native"
    elif "cancelled" in states and not (states & {"failed", "ownership_failed"}):
        doc["status"] = "cancelled"
    elif states & {"blocked", "stale", "pending", "ready", "felix_done"}:
        doc["status"] = "blocked"
    else:
        doc["status"] = "failed"
    doc["approval_required_for_target_merge"] = doc["status"] == "landed"


def save_summary(doc, tstore, auto_retry=False):
    recovery_status = tstore.recovery_status(reuse=True)
    _refresh_task_status(doc, recovery_status["scopes"], auto_retry=auto_retry)
    doc["updated_at"] = events.now()
    tstore.save_task(doc["tid"], doc)
    out = summary_doc(doc, tstore, recovery_status=recovery_status)
    out["native_ready"] = dag_handoff.native_handoffs(doc)
    return out


def summary_doc(doc, tstore, recovery_status=None):
    integration = doc.get("integration")
    if integration and "pending_verdict" in integration:
        integration = {key: value for key, value in integration.items() if key != "pending_verdict"}
    ancestors = {}
    for sid in doc["order"]:
        s = doc["streams"][sid]
        anc = set()
        for up in s["depends"] + s["read_depends"]:
            anc.add(up)
            anc.update(ancestors[up])
        ancestors[sid] = anc
    return {
        "task_id": doc["tid"],
        "mode": doc["mode"],
        "status": doc["status"],
        "base": doc["base"],
        "integration_branch": doc["integration_branch"],
        "integration": integration,
        "order": doc["order"],
        "streams": {
            sid: {
                "state": doc["streams"][sid]["state"],
                "ref": doc["streams"][sid]["ref"],
                "head": doc["streams"][sid]["head"],
                "branch": doc["streams"][sid]["branch"],
                "worktree": doc["streams"][sid]["worktree"],
                "evidence_status": doc["streams"][sid]["evidence_status"],
                "verdict_ref": doc["streams"][sid]["verdict_ref"],
                "verdict_base": doc["streams"][sid]["verdict_base"],
                "verified_against": doc["streams"][sid]["verified_against"],
                "route_felix": doc["streams"][sid]["route_felix"],
                "route_vera": doc["streams"][sid]["route_vera"],
                "active_session": doc["streams"][sid]["active_session"],
                "cleaned_up": doc["streams"][sid].get("cleaned_up", False),
                "cleanup_error": doc["streams"][sid].get("cleanup_error"),
                "last_error": doc["streams"][sid]["last_error"],
                "blocked_by": [up for up in doc["order"] if up in ancestors[sid]
                               and doc["streams"][up]["state"] != "verified"],
                "sessions": doc["streams"][sid]["sessions"],
            }
            for sid in doc["order"]
        },
        "recovery": tstore.recovery_status() if recovery_status is None else recovery_status,
        "approval_required_for_target_merge": doc.get("approval_required_for_target_merge", False),
    }
