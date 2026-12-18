"""Task submission and initial checkout provisioning."""
import hashlib
import json
import math
import os
import shutil

from . import config, dag_spec, dag_state, events, gates, policy, recovery, state, worktrees


def _new_tid():
    return "task-" + state.new_id()


def _resolve_routes(cfg, raw_route_felix, raw_route_vera):
    rf = raw_route_felix if raw_route_felix in ("runtime", "native") else config.route(cfg, "felix")
    rv = raw_route_vera if raw_route_vera in ("runtime", "native") else config.route(cfg, "vera")
    return rf, rv


def _rollback_worktrees(placement, repo, added):
    if not added:
        return
    try:
        with placement.locked():
            for wt_path, branch in reversed(added):
                worktrees.git(repo, "worktree", "remove", "--force", wt_path, check=False)
                worktrees.git(repo, "branch", "-D", branch, check=False)
    except Exception:
        pass


def submit_task(store, cfg, spec, project, quintet_root, tid=None, force_dag=False):
    """Create a task, pin BASE, provision linked worktrees, and initialize DAG/fast-path state."""
    streams, order = dag_spec.validate_spec(spec)
    explicit_tid = tid is not None
    tid = tid or _new_tid()
    tdir = dag_state.task_dir(store, tid)
    created_tdir = not os.path.exists(tdir)
    os.makedirs(tdir, mode=0o700, exist_ok=True)
    saved = False
    try:
        with state.advance_guard(os.path.join(tdir, "advance.lock")):
            if os.path.isfile(os.path.join(tdir, "task.sqlite3")):
                raise ValueError("task %s already exists" % tid)
            res = _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag,
                               streams, order, rollback_worktrees=not explicit_tid)
            saved = True
            return res
    except BaseException:
        if created_tdir and not saved and not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
            shutil.rmtree(tdir, ignore_errors=True)
        raise


def _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag, streams, order, rollback_worktrees=True):
    project = worktrees.project_root(project)
    target = spec.get("repo") or project
    root = spec.get("worktree_root")
    if root is None:
        root = worktrees.default_worktree_root(target)
    placement = worktrees.placement_rules.Placement(target, root, worktrees.git)
    repo, wt_root = placement.repo, placement.root
    base = worktrees.pin_base(repo, spec.get("base"))
    worktrees.validate_state_root(repo, store.root, worktree_root=wt_root)
    verify_default = spec.get("verify", True)
    if not isinstance(verify_default, bool):
        raise ValueError("verify must be a boolean")
    raw_timeout = spec.get("timeout")
    timeout = float(config.default_timeout_sec(cfg) if raw_timeout is None else raw_timeout)
    if timeout < 0 or not math.isfinite(timeout):
        raise ValueError("timeout must be non-negative and finite (0 = unlimited)")
    retry_limit = int(spec.get("retry_limit", recovery.DEFAULT_LIMIT))
    if retry_limit < 1:
        raise ValueError("retry_limit must be positive")
    int_branch = spec.get("integration_branch") or worktrees.placement_rules.integration_branch(tid)
    placement.check_branch(int_branch)

    is_fast = (len(streams) == 1 and not streams[0]["depends"] and not streams[0]["read_depends"] and not force_dag)
    mode = "fast" if is_fast else "dag"
    if int_branch == base["branch"]:
        raise ValueError("integration branch must differ from the target branch")
    if not is_fast and any(not (verify_default if s["verify"] is None else s["verify"]) for s in streams):
        raise ValueError("DAG streams require independent Vera verification")

    tdir = dag_state.task_dir(store, tid)
    if mode == "dag":
        plan_path = os.path.join(tdir, "plan")
        ev_path = os.path.join(tdir, "evidence")
        gates.emit_plan(streams, plan_path)
        gates.emit_evidence([], None, ev_path)
        cg = gates.find_script("check-graph.sh", project=project, quintet_root=quintet_root)
        roots = [s["id"] for s in streams if not (s["depends"] or s["read_depends"])]
        for sid in roots:
            res = gates.run_check_graph(cg, "ready", plan_path, base["ref"], ev_path, repo, stream_id=sid)
            if not res["ok"]:
                raise RuntimeError("check-graph.sh ready failed at submit: %s" % (res["stderr"] or res["stdout"]))

    binding = {"state": os.path.realpath(tdir), "root": wt_root, "base": base["ref"], "mode": mode,
               "spec": hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()}
    prepared = {}
    branches = {base["branch"], int_branch}
    added_worktrees = []
    saved = False
    try:
        with placement.locked():
            placement.validate_root()
            recovering = placement.check_task(tid, binding, [os.path.abspath(s["worktree"]) for s in streams if s["worktree"]])
            placement.check_new_branch(int_branch)
            for s in streams:
                sid = s["id"]
                if s["worktree"]:
                    info = worktrees.check_stream_worktree(s["worktree"], base, s["branch"])
                    if policy.inside(store.root, info["worktree"]):
                        raise ValueError("runtime state is inside the provided worktree: %s" % info["worktree"])
                    placement.check_commit(info["head"])
                else:
                    branch = s["branch"] or worktrees.placement_rules.stream_branch(tid, sid)
                    path = placement.path(tid, "stream", sid)
                    found = placement.prepare(path, base["sha"], branch=branch, recover=recovering)
                    info = {"worktree": path, "branch": branch}
                    s["provision"] = found is None
                branch = info["branch"]
                if any(branch == old or branch.startswith(old + "/") or old.startswith(branch + "/") for old in branches):
                    raise ValueError("stream %s has a conflicting branch %s" % (sid, branch))
                branches.add(branch)
                prepared[sid] = info
            if not recovering:
                placement.reserve_task(tid, binding)
            for s in streams:
                if s.get("provision"):
                    info = prepared[s["id"]]
                    placement.add(info["worktree"], base["sha"], branch=info["branch"])
                    added_worktrees.append((info["worktree"], info["branch"]))

        stream_map = {}
        for s in streams:
            rf, rv = _resolve_routes(cfg, s["route"], s["route_vera"])
            wt_info = prepared[s["id"]]
            stream_map[s["id"]] = {
                "id": s["id"],
                "brief": s["brief"],
                "vera_brief": s["vera_brief"],
                "write": s["write"],
                "read": s["read"],
                "depends": s["depends"],
                "read_depends": s["read_depends"],
                "verify": verify_default if s["verify"] is None else bool(s["verify"]),
                "route_felix": rf,
                "route_vera": rv,
                "worktree": wt_info["worktree"],
                "worktree_managed": not s["worktree"],
                "branch": wt_info["branch"],
                "state": "pending",
                "ref": None,
                "head": None,
                "result_text": None,
                "evidence_status": None,
                "verdict_ref": None,
                "verdict_base": None,
                "verified_against": {},
                "pending_verified_against": {},
                "active_session": None,
                "last_error": None,
                "sessions": [],
            }

        doc = {
            "tid": tid,
            "mode": mode,
            "project": os.path.realpath(project),
            "quintet_root": os.path.realpath(quintet_root),
            "repo": repo,
            "worktree_root": wt_root,
            "worktree_root_explicit": spec.get("worktree_root") is not None,
            "base": base,
            "integration_branch": int_branch,
            "integration": None,
            "combined_brief": spec.get("combined_brief") or "",
            "verify": verify_default,
            "timeout": timeout,
            "retry_limit": retry_limit,
            "status": "running",
            "order": order,
            "streams": stream_map,
            "created_at": events.now(),
            "updated_at": events.now(),
        }

        tstore = recovery.TaskStore(tdir, project=project, quintet_root=quintet_root, retry_limit=retry_limit)
        tstore.save_task(tid, doc)
        saved = True
        return dag_state.summary_doc(doc, tstore)
    except BaseException:
        if not saved and rollback_worktrees:
            _rollback_worktrees(placement, repo, added_worktrees)
        raise
