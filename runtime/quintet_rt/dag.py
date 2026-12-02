"""Event-driven DAG and single-stream fast-path task orchestrator (Python 3.8+ stdlib)."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
import os
import shlex
import textwrap
import time

from . import config, events, gates, notify, policy, recovery, state, supervisor, worktrees

_OWNERSHIP_CACHE = ContextVar("task_ownership_cache", default=None)


def _task_dir(store, tid):
    if not state.ID_RE.fullmatch(tid or ""):
        raise ValueError("invalid task id %r" % (tid,))
    return os.path.join(store.root, "tasks", tid)


def _new_tid():
    return "task-" + state.new_id()


def _topo_sort(streams):
    by_id = {s["id"]: s for s in streams}
    visited = {}
    order = []

    def visit(sid, stack):
        st = visited.get(sid)
        if st == "done":
            return
        if st == "active":
            raise ValueError("dependency cycle: %s -> %s" % (" -> ".join(stack), sid))
        visited[sid] = "active"
        for up in list(by_id[sid].get("depends") or ()) + list(by_id[sid].get("read_depends") or ()):
            visit(up, stack + [sid])
        visited[sid] = "done"
        order.append(sid)

    for s in streams:
        visit(s["id"], [])
    return order


def validate_spec(spec):
    """Validate task spec dict and return (normalized_streams, topo_order)."""
    raw_streams = spec.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise ValueError("task spec must contain a non-empty 'streams' list")

    seen = set()
    streams = []
    for raw in raw_streams:
        if not isinstance(raw, dict):
            raise ValueError("each stream must be an object")
        sid = worktrees.placement_rules.stream_id(raw.get("id"))
        for field in ("worktree", "branch"):
            if field in raw and raw[field] is not None and (not isinstance(raw[field], str) or not raw[field]):
                raise ValueError("stream %s: %s must be a nonempty string" % (sid, field))
        if sid in seen:
            raise ValueError("duplicate stream id %r" % (sid,))
        seen.add(sid)
        for key in ("write", "read", "depends", "read_depends"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError("stream %s: %s must be an array of strings" % (sid, key))
        if raw.get("verify") is not None and not isinstance(raw["verify"], bool):
            raise ValueError("stream %s: verify must be a boolean" % sid)
        write = [gates.normalize_pattern(w) for w in (raw.get("write") or ())]
        if not write:
            raise ValueError("stream %s requires at least one 'write' path pattern" % sid)
        read = [gates.normalize_pattern(r) for r in (raw.get("read") or ())]
        depends = list(raw.get("depends") or ())
        read_depends = list(raw.get("read_depends") or ())
        if read_depends and not read:
            raise ValueError("stream %s: read_depends requires non-empty 'read' paths" % sid)
        overlap_edges = set(depends) & set(read_depends)
        if overlap_edges:
            raise ValueError("stream %s: edges declared as both depends and read_depends: %s" % (sid, sorted(overlap_edges)))
        for key in ("route", "route_vera"):
            if raw.get(key) not in (None, "auto", "runtime", "native"):
                raise ValueError("stream %s: invalid %s" % (sid, key))
        streams.append({
            "id": sid,
            "brief": raw.get("brief") or "",
            "vera_brief": raw.get("vera_brief") or "",
            "write": write,
            "read": read,
            "depends": depends,
            "read_depends": read_depends,
            "route": raw.get("route") or "auto",
            "route_vera": raw.get("route_vera") or "auto",
            "verify": raw.get("verify"),
            "worktree": raw.get("worktree"),
            "branch": raw.get("branch"),
        })

    by_id = {s["id"]: s for s in streams}
    for s in streams:
        for kind in ("depends", "read_depends"):
            for up in s[kind]:
                if up not in by_id:
                    raise ValueError("stream %s: unknown %s target %r" % (s["id"], kind, up))
                if up == s["id"]:
                    raise ValueError("stream %s cannot depend on itself" % s["id"])

    # Disjoint write/write and declared read/write checks matching check-graph.sh.
    for i in range(len(streams)):
        a = streams[i]
        for j in range(i + 1, len(streams)):
            b = streams[j]
            for wa in a["write"]:
                for wb in b["write"]:
                    if gates.patterns_overlap(wa, wb):
                        raise ValueError("write/write overlap between %s (%s) and %s (%s)" % (a["id"], wa, b["id"], wb))
    for s in streams:
        declared = set(s["depends"]) | set(s["read_depends"])
        for writer in streams:
            if writer["id"] == s["id"] or writer["id"] in declared:
                continue
            for rp in s["read"]:
                for wp in writer["write"]:
                    if gates.patterns_overlap(rp, wp):
                        raise ValueError(
                            "read/write overlap without dependency: %s reads %r overlapping %s write %r"
                            % (s["id"], rp, writer["id"], wp)
                        )

    order = _topo_sort(streams)
    return streams, order


def _resolve_routes(cfg, raw_route_felix, raw_route_vera):
    rf = raw_route_felix if raw_route_felix in ("runtime", "native") else config.route(cfg, "felix")
    rv = raw_route_vera if raw_route_vera in ("runtime", "native") else config.route(cfg, "vera")
    return rf, rv


def submit_task(store, cfg, spec, project, quintet_root, tid=None, force_dag=False):
    """Create a task, pin BASE, provision linked worktrees, and initialize DAG/fast-path state."""
    tid = tid or _new_tid()
    tdir = _task_dir(store, tid)
    os.makedirs(tdir, mode=0o700, exist_ok=True)
    with state.advance_guard(os.path.join(tdir, "advance.lock")):
        if os.path.isfile(os.path.join(tdir, "task.sqlite3")):
            raise ValueError("task %s already exists" % tid)
        return _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag)


def _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag):
    streams, order = validate_spec(spec)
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
    timeout = float(spec.get("timeout", 3600))
    if timeout <= 0 or not math.isfinite(timeout):
        raise ValueError("timeout must be positive and finite")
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

    tdir = _task_dir(store, tid)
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
    return _summary_doc(doc, tstore)


def _load(store, tid):
    tdir = _task_dir(store, tid)
    if not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
        raise ValueError("unknown task %r" % (tid,))
    tstore = recovery.TaskStore(tdir)
    doc = tstore.load_task(tid)
    tstore.project = doc["project"]
    tstore.quintet_root = doc["quintet_root"]
    tstore.retry_limit = doc.get("retry_limit", recovery.DEFAULT_LIMIT)
    return doc, tstore, tdir


@contextmanager
def _task_lock(store, tid):
    tdir = _task_dir(store, tid)
    if not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
        raise ValueError("unknown task %r" % tid)
    with state.advance_guard(os.path.join(tdir, "advance.lock")):
        token = _OWNERSHIP_CACHE.set({})
        try:
            yield
        finally:
            _OWNERSHIP_CACHE.reset(token)


def _sha_matches(expected, observed, repo=None):
    if not expected or not observed or not observed.startswith(expected.lower()):
        return False
    if expected.lower() == observed:
        return True
    if not repo:
        return False
    rc, out, _ = worktrees.git(repo, "rev-parse", "--verify", "--end-of-options",
                              expected.lower() + "^{commit}", check=False)
    return rc == 0 and out.strip() == observed


def _ref_matches(expected_ref, actual_branch, actual_sha, repo=None):
    eb, esha = worktrees.parse_branch_ref(expected_ref)
    if not eb or not esha:
        return False
    return eb == actual_branch and _sha_matches(esha, actual_sha, repo)


def _ref_maps_match(expected, observed, repo):
    return expected.keys() == observed.keys() and all(
        _ref_matches(observed[sid], *worktrees.parse_branch_ref(ref), repo=repo)
        for sid, ref in expected.items()
    )


def _upstream_records(doc, stream):
    recs = []
    for kind in ("depends", "read_depends"):
        edge = "depends" if kind == "depends" else "read_depends"
        for up_id in stream[kind]:
            up = doc["streams"][up_id]
            ref = up.get("ref") or (
                ("%s@%s" % (up["branch"], doc["base"]["sha"])) if up.get("branch") else doc["base"]["ref"]
            )
            dstat = ""
            if up.get("head") and up["head"] != doc["base"]["sha"]:
                dstat = worktrees.diff_stat(doc["repo"], doc["base"]["sha"], up["head"])
            recs.append({
                "id": up_id,
                "edge": edge,
                "ref": ref,
                "verdict": up.get("evidence_status"),
                "diff_stat": dstat,
                "result_text": up.get("result_text"),
            })
    return recs


def _verified_against_snapshot(doc, stream):
    va = {}
    for up_id in stream["depends"] + stream["read_depends"]:
        up = doc["streams"][up_id]
        if up.get("ref"):
            va[up_id] = up["ref"]
    return va


def build_handoff(store, tid, stream_id=None, stage="felix"):
    doc, _, _ = _load(store, tid)
    return _build_handoff(doc, stream_id, stage)


def _build_handoff(doc, stream_id, stage):
    base_ref = doc["base"]["ref"]
    if stage == "combined":
        integration = doc.get("integration")
        if not integration or integration["status"] not in ("prepared", "PASS") or not integration["input_refs"]:
            raise ValueError("prepare the integration checkout with task land first")
        inputs = []
        for sid in doc["order"]:
            ref = integration["input_refs"][sid]
            _, head = worktrees.parse_branch_ref(ref)
            s = doc["streams"][sid]
            inputs.append({
                "id": sid,
                "edge": "join",
                "ref": ref,
                "verdict": s["evidence_status"] if s["ref"] == ref else None,
                "diff_stat": worktrees.diff_stat(doc["repo"], doc["base"]["sha"], head),
                "result_text": s["result_text"] if s["ref"] == ref else None,
            })
        return notify.build_handoff_brief(
            "integration", base_ref, owned=(), read_paths=(),
            upstream_records=inputs,
            base_brief=(doc.get("combined_brief", "") + "\n\n") +
                       "Run the separate combined checks in %s and report commands and results. "
                       "Use BASE %s and the listed input refs in your verdict."
                       % (integration["worktree"], doc["base"]["sha"]),
            stage="combined", integration_ref=integration["ref"],
            checkout="%s (%s)" % (integration["worktree"], integration["branch"]),
        )
    if stream_id not in doc["streams"]:
        raise ValueError("unknown stream %r in task %s" % (stream_id, doc["tid"]))
    s = doc["streams"][stream_id]
    ups = _upstream_records(doc, s)
    if stage == "vera":
        reviewed_ref = s["ref"]
        _, head = worktrees.parse_branch_ref(reviewed_ref)
        self_rec = [{
            "id": stream_id,
            "edge": "review_target",
            "ref": reviewed_ref or "pending Felix ownership check",
            "diff_stat": worktrees.diff_stat(doc["repo"], doc["base"]["sha"], head) if head else "",
            "result_text": s.get("result_text"),
        }]
        active = s.get("active_session") or {}
        checkout = active.get("review_worktree") or s["worktree"]
        branch = s["branch"] if checkout == s["worktree"] else "detached"
        if checkout != s["worktree"] and active.get("review_candidate"):
            branch += " at " + active["review_candidate"]
        base_brief = (s.get("vera_brief") or s["brief"]) + (
            "\n\nRun the acceptance checks in %s and report commands and results. "
            "Use the reviewed stream REF and bare BASE %s in your verdict." % (checkout, doc["base"]["sha"]))
        ownership = s.get("ownership_evidence") or {}
        base_sha = doc["base"]["sha"]
        if ownership.get("ref") == reviewed_ref and ownership.get("base") == base_sha and ownership.get("checks"):
            base_brief += ("\n\n### Mechanical Ownership Evidence\n"
                           "Observed by the runtime for REF %s and BASE %s. Use these results for the ownership review."
                           % (reviewed_ref, base_sha))
            for check in ownership["checks"]:
                transcript = "%s\nExit status %d\n%s" % (shlex.join(check["argv"]), check["rc"], check["summary"])
                base_brief += "\n\n" + textwrap.indent(transcript, "    ")
        else:
            base_brief += "\n\nRuntime ownership evidence is unavailable for the reviewed REF and BASE."
        return notify.build_handoff_brief(
            stream_id, base_ref, owned=s["write"], read_paths=s["read"],
            upstream_records=self_rec + ups, base_brief=base_brief, stage="vera",
            checkout="%s (%s)" % (checkout, branch),
        )
    base_brief = s.get("brief") or ""
    if s.get("last_error"):
        base_brief = (base_brief + "\n\n### Prior Failure to Repair\n" + s["last_error"]).strip()
    return notify.build_handoff_brief(
        stream_id, base_ref, owned=s["write"], read_paths=s["read"],
        upstream_records=ups, base_brief=base_brief, stage="felix",
        checkout="%s (%s)" % (s["worktree"], s["branch"]),
    )


def _check_downstream_staleness(doc, tstore, updated_sid):
    """Compare each dependent's reviewed binding with the ownership-accepted upstream ref."""
    up = doc["streams"][updated_sid]
    repo, base = doc["repo"], doc["base"]["sha"]
    for sid in doc["order"]:
        ds = doc["streams"][sid]
        if ds["state"] != "verified" or updated_sid not in ds["depends"] + ds["read_depends"]:
            continue
        old_ref = ds["verified_against"].get(updated_sid)
        if _ref_matches(old_ref, up["branch"], up["head"], repo):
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


def _ownership_script(doc):
    return gates.find_script("check-ownership.sh", project=doc["project"], quintet_root=doc["quintet_root"])


def _check_stream_history(doc, stream, head):
    base = doc["base"]["sha"]
    script = _ownership_script(doc)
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


def _bound_stream_checkout(doc, stream):
    info = worktrees.check_stream_worktree(stream["worktree"], doc["base"], stream["branch"])
    gates.require_clean_checkout(_ownership_script(doc), info)
    if not _ref_matches(stream.get("ref"), info["branch"], info["head"], doc["repo"]):
        raise RuntimeError("stream %s checkout changed (expected %s, current %s)" % (
            stream["id"], stream.get("ref"), info["ref"]))
    return info


def _process_felix_completion(doc, tstore, sid, attempt, session_id, status, result_text):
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
        gates.require_clean_checkout(_ownership_script(doc), info)
        if info["head"] == base_sha:
            raise RuntimeError("no commits produced above BASE %s" % base_sha[:12])
        checks = _check_stream_history(doc, s, info["head"])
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
        s["verified_against"] = _verified_against_snapshot(doc, s)
        tstore.finish_recovery_pass(sid, attempt, "felix ownership PASS (verify=false)", session_id=session_id, ref=info["ref"])
    else:
        s["state"] = "felix_done"
        s["evidence_status"] = None
    s.pop("needs_felix", None)


def _process_vera_completion(doc, tstore, sid, attempt, session_id, status, result_text,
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
        info = _bound_stream_checkout(doc, s)
        _check_stream_history(doc, s, info["head"])
        if review_worktree and review_worktree != s["worktree"]:
            review = worktrees.check_review_trial(doc["base"], review_worktree, review_candidate)
            gates.require_clean_checkout(_ownership_script(doc), review)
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

    if (not _ref_matches(parsed["verdict_ref"], info["branch"], info["head"], doc["repo"])
            or not _sha_matches(parsed["verdict_base"], base_sha, doc["repo"])):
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
    if not _ref_maps_match(expected_va, parsed["verified_against"], doc["repo"]):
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
        gate = _graph_gate(doc, tstore.task_dir, "invalidate", sid=sid)
        if not gate["ok"]:
            s["state"] = "stale"
            s["evidence_status"] = "FAIL"
            s["last_error"] = gate["stderr"] or gate["stdout"]
            tstore.record_failure(sid, s["last_error"], ["invalidate"], session_id=session_id,
                                  ref=info["ref"], base_sha=base_sha)
            tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=s["last_error"])
            return
    tstore.finish_recovery_pass(sid, attempt, "vera PASS", session_id=session_id, ref=info["ref"])


def _graph_gate(doc, tdir, command, sid=None, verdict=None):
    script = gates.find_script("check-graph.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    ev_path = os.path.join(tdir, "evidence")
    gates.emit_evidence([doc["streams"][k] for k in doc["order"]], verdict, ev_path)
    integration = doc["integration"] if command == "join" else None
    return gates.run_check_graph(
        script, command, os.path.join(tdir, "plan"), doc["base"]["ref"], ev_path, doc["repo"], stream_id=sid,
        integration_ref=integration["ref"] if integration else None,
        integration_wt=integration["worktree"] if integration else None,
    )


def _reconcile_active_sessions(store, doc, tstore):
    """Reconcile any running runtime sessions and harvest completed/crashed results."""
    changed = False
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session")
        if not act or not act.get("session_id") or act.get("dispatch_pending"):
            continue
        sess_id = act["session_id"]
        if not os.path.isfile(store.path(sess_id, "session.json")):
            _fail_dispatch(doc, tstore, s, act, "missing session %s after dispatch" % sess_id, "session_missing")
            changed = True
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
                _process_felix_completion(doc, outcome, sid, act["attempt"], sess_id, status, rtext)
            else:
                _process_vera_completion(
                    doc, outcome, sid, act["attempt"], sess_id, status, rtext,
                    snap_path=act.get("snap_path"), review_worktree=act.get("review_worktree"),
                    review_candidate=act.get("review_candidate"),
                )
        changed = True
    return changed


def _publish_dispatch(doc, tstore, stream):
    act = stream["active_session"]
    del act["dispatch_pending"]
    if act["session_id"]:
        stream["sessions"].append(act["session_id"])
    else:
        stream["state"] = act["stage"] + "_awaiting_native"
    tstore.save_task(doc["tid"], doc)


def _upstream_ids(doc, stream):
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
    return all(doc["streams"][sid]["state"] == "verified" for sid in _upstream_ids(doc, stream))


def _entry(doc, sid):
    s = doc["streams"][sid]
    return {"id": sid, "head": s["head"]}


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
        s["pending_verified_against"] = _verified_against_snapshot(doc, s)
    tstore.save_task(doc["tid"], doc)
    return _continue_dispatch(store, cfg, doc, tstore, tdir, sid)


def _guard_task_checkout(store, doc, cwd, access):
    worktrees.validate_state_root(doc["repo"], store.root, worktree_root=doc["worktree_root"])
    if policy.inside(store.root, cwd):
        raise ValueError("runtime state is inside the worker checkout: %s" % cwd)
    config.guard_cwd(worktrees.project_root(doc["project"]), cwd, access)


def _new_worktree_root(doc):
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


def _claim_migrated_namespace(doc, tstore, root):
    if "worktree_root_explicit" in doc or root == doc["worktree_root"]:
        return
    placement = worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git)
    binding = {"state": os.path.realpath(tstore.task_dir), "root": root}
    authorized = [stream["worktree"] for stream in doc["streams"].values()]
    with placement.locked():
        placement.validate_root()
        if not placement.check_task(doc["tid"], binding, authorized, existing_task=True):
            placement.reserve_task(doc["tid"], binding)


def _bind_review_trial(doc, tstore, stream, attempt, had_candidate):
    active = stream["active_session"]
    base, tid, sid = doc["base"], doc["tid"], stream["id"]
    if active.get("review_worktree"):
        return
    root = _new_worktree_root(doc)
    saved_root = doc["worktree_root"]
    if had_candidate and saved_root != root:
        prior_path = worktrees.review_trial_path(base, saved_root, tid, sid, attempt)
        if worktrees.placement_rules.registration_at(doc["repo"], prior_path, worktrees.git):
            root = saved_root
    _claim_migrated_namespace(doc, tstore, root)
    active["review_root"] = root
    active["review_worktree"] = worktrees.review_trial_path(base, root, tid, sid, attempt)


def _continue_dispatch(store, cfg, doc, tstore, tdir, sid):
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
        _guard_task_checkout(store, doc, s["worktree"], config.ACCESS[stage])
        if stage == "vera" and act["snap_path"] is None:
            worktrees.pin_base(doc["repo"], doc["base"]["ref"])
            info = _bound_stream_checkout(doc, s)
            _check_stream_history(doc, s, info["head"])
            upstream = _upstream_ids(doc, s)
            cwd = s["worktree"]
            if upstream:
                _require_gate(_graph_gate(doc, tdir, "ready", sid=sid), "ready")
                entries = [_entry(doc, k) for k in doc["order"] if k in upstream or k == sid]
                if not _ref_maps_match(s["pending_verified_against"], _verified_against_snapshot(doc, s), doc["repo"]):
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
                gates.require_clean_checkout(_ownership_script(doc), info)
            act["review_worktree"] = cwd
            act["snap_path"] = _snapshot(doc, tdir, "%s-%d" % (sid, att), cwd)
            tstore.save_task(doc["tid"], doc)
        cwd = act["review_worktree"] or s["worktree"]
        if cwd != s["worktree"]:
            worktrees.check_review_trial(doc["base"], cwd, act.get("review_candidate"))
            _guard_task_checkout(store, doc, cwd, config.ACCESS[stage])
        if sess_id:
            failure = "dispatch_failed"
            operation = "%s/%s/%d" % (doc["tid"], sid, att)
            if not supervisor.adopt_session(store, sess_id, operation, stage, cwd, sid):
                if config.route(cfg, stage) != "runtime":
                    raise policy.Blocked("role %s has no runtime binding" % stage)
                owned = s["write"] if stage == "felix" else ()
                prompt = supervisor_prompt(doc["quintet_root"], stage, config.ACCESS[stage], sid, owned,
                                           _build_handoff(doc, sid, stage))
                supervisor.start_session(
                    store, stage, cfg["agents"][stage], cwd, prompt, stream=sid, timeout=doc["timeout"],
                    owned=owned, session_id=sess_id, operation=operation,
                )
    except (policy.Blocked, config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        _fail_dispatch(doc, tstore, s, act, str(exc), failure)
        return None
    _publish_dispatch(doc, tstore, s)
    return sess_id


def _snapshot(doc, tdir, label, cwd):
    script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    path = os.path.join(tdir, "snapshots", label + ".snap")
    result = gates.run_readonly_snapshot(script, cwd, path)
    if not result["ok"]:
        raise RuntimeError("check-readonly.sh snapshot failed: %s" % (result["stderr"] or result["stdout"]))
    return path


def _fail_dispatch(doc, tstore, stream, act, detail, failure):
    with tstore.publish(doc) as outcome:
        stream.update(active_session=None, state="blocked", last_error=detail)
        outcome.record_failure(stream["id"], detail, [failure], session_id=act["session_id"],
                               ref=stream["ref"], base_sha=doc["base"]["sha"])
        outcome.update_attempt(stream["id"], act["attempt"], "failed", detail=detail)


def supervisor_prompt(root, role, access, stream, owned, brief):
    prof = os.path.join(root, "agents", role + ".md")
    with open(prof, encoding="utf-8") as f:
        profile = f.read().strip()
    rule = ("write access, limited to the owned paths: " + (", ".join(owned) or "(none declared)")
            if access == "write" else "read-only: you must not modify any file")
    return ("# Quintet worker session\nRole: %s\nAccess: %s\nStream: %s\n"
            "You are a worker: do not delegate, spawn subagents, or run quintet-rt.\n\n"
            "## Role profile\n%s\n\n## Brief\n%s\n" % (role, rule, stream or "-", profile, brief))


def _next_stage(doc, stream, scopes, auto_retry):
    if not _dependencies_verified(doc, stream):
        return None
    status = stream["state"]
    retry = scopes.get(stream["id"], {})
    retry_ready = retry.get("state", "ready") == "ready"
    if status in ("pending", "ready"):
        return "felix"
    if status == "felix_done":
        return "vera"
    if status == "stale" and retry_ready:
        if stream.get("needs_felix") or not stream["verify"]:
            return "felix" if auto_retry else None
        return "vera"
    if auto_retry and retry_ready and status in ("failed", "ownership_failed"):
        return "felix"
    return None


def _native_handoffs(doc):
    handoffs = []
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session")
        if not act or act["session_id"] or act.get("dispatch_pending"):
            continue
        stage = act["stage"]
        handoffs.append({
            "stream": sid, "stage": stage, "worktree": act["review_worktree"] or s["worktree"],
            "branch": s["branch"], "ref": s["ref"], "base": doc["base"]["sha"], "owned": s["write"],
            "attempt": act["attempt"], "verified_against": s["pending_verified_against"],
            "brief": _build_handoff(doc, sid, stage),
        })
    return handoffs


def step_task(store, cfg, tid, wait=False, timeout=None, auto_retry=True):
    """Serialize advance, then wait without holding the task lock."""
    dispatched = []
    with _task_lock(store, tid):
        doc, tstore, tdir = _load(store, tid)
        dispatched.extend(_reconcile_task(store, doc, tstore, cfg=cfg, continue_dispatch=True))
        scopes = tstore.recovery_status(reuse=True)["scopes"]
        for sid in doc["order"]:
            s = doc["streams"][sid]
            stage = _next_stage(doc, s, scopes, auto_retry)
            if not stage:
                continue
            if doc["mode"] == "dag":
                gate = _graph_gate(doc, tdir, "ready", sid=sid)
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
        out = _save_summary(doc, tstore, auto_retry=auto_retry)
        active_ids = [act["session_id"] for s in doc["streams"].values()
                      for act in [s.get("active_session")] if act and act["session_id"] and not act.get("dispatch_pending")]
    if wait and active_ids:
        notify.wait_sessions(store, active_ids, any_mode=True, timeout=timeout, reconcile_fn=supervisor.reconcile_one)
        out = status_task(store, tid, auto_retry=auto_retry)
    out["dispatched"] = dispatched
    return out


def _refresh_task_status(doc, scopes=None, auto_retry=False):
    streams = list(doc["streams"].values())
    states = {s["state"] for s in streams}
    integration = doc.get("integration") or {}
    if states == {"verified"}:
        if integration.get("status") == "FAIL":
            ledger = (scopes or {}).get("integration", {})
            doc["status"] = "failed" if ledger.get("state") == "ready" else "blocked"
        else:
            doc["status"] = {"PASS": "landed", "prepared": "awaiting_combined",
                             "assembling": "assembling"}.get(integration.get("status"), "verified")
    elif states & {"felix_running", "vera_running"} or any(
        _next_stage(doc, s, scopes or {}, auto_retry) for s in streams
    ):
        doc["status"] = "running"
    elif states & {"felix_awaiting_native", "vera_awaiting_native"}:
        doc["status"] = "awaiting_native"
    elif states & {"blocked", "stale", "pending", "ready", "felix_done"}:
        doc["status"] = "blocked"
    else:
        doc["status"] = "failed"
    doc["approval_required_for_target_merge"] = doc["status"] == "landed"


def _save_summary(doc, tstore, auto_retry=False):
    recovery_status = tstore.recovery_status(reuse=True)
    _refresh_task_status(doc, recovery_status["scopes"], auto_retry=auto_retry)
    doc["updated_at"] = events.now()
    tstore.save_task(doc["tid"], doc)
    out = _summary_doc(doc, tstore, recovery_status=recovery_status)
    out["native_ready"] = _native_handoffs(doc)
    return out


def run_task(store, cfg, tid, timeout=None, land=False, auto_retry=True, cleanup=False):
    """Drive a task until all runtime work completes, blocks, or awaits native handoff."""
    end = time.monotonic() + timeout if timeout is not None else None
    while True:
        left = (end - time.monotonic()) if end is not None else None
        if left is not None and left <= 0:
            doc, tstore, _ = _load(store, tid)
            res = _summary_doc(doc, tstore)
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
    with _task_lock(store, tid):
        doc, tstore, _ = _load(store, tid)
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
            if ref and not _ref_matches(ref, info["branch"], info["head"], doc["repo"]):
                raise ValueError("native Felix REF does not match prepared worktree")
            observed_ref = info["ref"]
        attachment = {"session": session_id, "text": result_text or "", "ref": observed_ref}
        if act.get("attachment", attachment) != attachment:
            raise ValueError("a different native result is already being recorded for %s" % sid)
        act["attachment"] = attachment
        tstore.save_task(doc["tid"], doc)
        _accept_native_attachment(doc, tstore, s)
        _reconcile_integration(doc, tstore)
        return _save_summary(doc, tstore)


def _accept_native_attachment(doc, tstore, stream):
    act = stream["active_session"]
    attachment = act["attachment"]
    sid, attempt, session_id = stream["id"], act["attempt"], attachment["session"]
    with tstore.publish(doc) as outcome:
        if act["stage"] == "vera":
            _process_vera_completion(doc, outcome, sid, attempt, session_id, "completed", attachment["text"],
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
                _process_felix_completion(doc, outcome, sid, attempt, session_id or ("native-" + sid),
                                          "completed", attachment["text"])
        outcome.bind_native_session(sid, attempt, session_id)
        stream["active_session"] = None


def land_task(store, cfg, tid, integration_branch=None, combined_verdict_text=None,
              combined_verify=False, cleanup=False):
    """Prepare the dedicated checkout and accept a separately observed combined verdict."""
    if combined_verify and combined_verdict_text is not None:
        raise ValueError("choose --combined-verify or --combined-verdict-file")
    with _task_lock(store, tid):
        doc, tstore, tdir = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        return _land_locked(store, cfg, doc, tstore, tdir, integration_branch, combined_verdict_text,
                            combined_verify, cleanup)


def _land_locked(store, cfg, doc, tstore, tdir, integration_branch=None, verdict=None,
                 combined_verify=False, cleanup=False, retry_evidence=None):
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
            return _save_summary(doc, tstore)
        raise ValueError("prepare the current integration worktree with task land before providing a verdict")
    if not all(s["state"] == "verified" for s in doc["streams"].values()):
        if integration and integration["status"] == "FAIL":
            return dict(_save_summary(doc, tstore), status="blocked", reason="landing requires verified streams")
        raise RuntimeError("cannot land until every stream is verified")
    if integration and integration["status"] == "PASS":
        if cleanup and not dag_mode:
            _cleanup_fast_stream(doc, tstore)
        return _save_summary(doc, tstore)
    if not integration:
        root = _new_worktree_root(doc)
        _claim_migrated_namespace(doc, tstore, root)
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
            return _save_summary(doc, tstore)
        fingerprint = "invalidate"
        try:
            _validate_landing_inputs(doc, tstore)
            fingerprint = "assembly"
            info = _assemble_integration(doc, tstore)
            fingerprint = "integration_verification"
            _check_integration_binding(doc, info)
            _validate_landing_inputs(doc, tstore)
            if dag_mode:
                snap = _snapshot(doc, tdir, "integration-%d" % attempt, integration["worktree"])
                integration.update(status="prepared", snap_path=snap, last_error=None)
                integration.pop("assembly", None)
                _save_summary(doc, tstore)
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
            return _save_summary(doc, tstore)
    if combined_verify:
        verdict = _run_combined_vera(store, cfg, doc, tstore)
    elif verdict is not None:
        integration["pending_verdict"] = verdict
        tstore.save_task(doc["tid"], doc)
    if verdict is not None:
        _accept_combined(doc, tstore, verdict)
    return _save_summary(doc, tstore)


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
            lambda info: gates.require_clean_checkout(_ownership_script(doc), info))
        s.pop("cleanup_requested", None)
    tstore.save_task(doc["tid"], doc)


def _integration_inputs(doc):
    return {sid: doc["streams"][sid]["ref"] for sid in doc["order"]}


def _validate_landing_inputs(doc, tstore):
    if doc["mode"] == "dag":
        _require_gate(_graph_gate(doc, tstore.task_dir, "invalidate"), "invalidate")
        return
    s = doc["streams"][doc["order"][0]]
    if s.get("cleaned_up"):
        # Cleanup removes the source worktree. The branch and reviewed commit still bind the result.
        _, head, _ = worktrees.git(doc["repo"], "show-ref", "--hash", "--verify", "refs/heads/" + s["branch"])
        info = {"branch": s["branch"], "head": head.strip()}
        source = dict(s, worktree=doc["repo"])
    else:
        info = _bound_stream_checkout(doc, s)
        source = s
    if (s["state"] != "verified" or s["evidence_status"] != "PASS"
            or not _ref_matches(s["ref"], info["branch"], info["head"], doc["repo"])
            or not _ref_matches(s["verdict_ref"], info["branch"], info["head"], doc["repo"])
            or not _sha_matches(s["verdict_base"], doc["base"]["sha"], doc["repo"])
            or s["verified_against"]):
        raise RuntimeError("stream %s has stale or missing review bindings" % s["id"])
    _check_stream_history(doc, source, info["head"])


def _integration_checkout_info(doc):
    integration = doc["integration"]
    cwd = integration["worktree"]
    info = worktrees.check_stream_worktree(cwd, doc["base"], integration["branch"])
    if info["worktree"] != cwd:
        raise RuntimeError("integration path changed: %s" % cwd)
    return info


def _check_integration_checkout(doc):
    info = _integration_checkout_info(doc)
    gates.require_clean_checkout(_ownership_script(doc), info)
    return info


def _check_integration_binding(doc, info=None, *, check_tree=True):
    integration = doc["integration"]
    if info is None:
        info = _check_integration_checkout(doc) if check_tree else _integration_checkout_info(doc)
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


def _assemble_integration(doc, tstore):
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
        gates.require_clean_checkout(_ownership_script(doc), info)
        return info
    if "candidate" not in intent:
        if info["head"] != intent["from_head"]:
            unpublished = integration.get("unpublished_assembly")
            if unpublished and unpublished["inputs"] == intent["inputs"]:
                reconciled = _reconcile_assembly(doc, tstore, unpublished)
                if reconciled:
                    return reconciled
            raise RuntimeError("restore the recorded integration ref %s before retrying" % integration["ref"])
        integration.pop("unpublished_assembly", None)
        entries = [_entry(doc, sid) for sid in doc["order"]]
        reflogs = worktrees.assembly_reflogs(info["worktree"], info["branch"])
        candidate = worktrees.integration_candidate(doc["repo"], base, entries, intent["operation"],
                                                    intent["timestamp"])
        worktrees.check_integration_assembly(doc["repo"], base, candidate, [e["head"] for e in entries])
        worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git).check_commit(candidate)
        intent.update(candidate=candidate, from_reflogs=reflogs)
        integration.pop("assembly_inputs", None)
        tstore.save_task(doc["tid"], doc)
    reconciled = _reconcile_assembly(doc, tstore, intent)
    if reconciled:
        return reconciled
    _validate_landing_inputs(doc, tstore)
    placement = worktrees.placement_rules.Placement(doc["repo"], root, worktrees.git)
    with placement.locked():
        placement.prepare(info["worktree"], intent["from_head"], branch=integration["branch"], recover=True)
        placement.check_commit(intent["candidate"])
        worktrees.apply_integration_candidate(info["worktree"], intent["candidate"], intent["operation"],
                                              intent["from_head"], integration["branch"], intent["from_reflogs"])
    reconciled = _reconcile_assembly(doc, tstore, intent)
    if not reconciled:
        raise RuntimeError("Git did not install the integration candidate")
    return reconciled


def _reconcile_assembly(doc, tstore, intent):
    integration = doc["integration"]
    if intent["inputs"] != _integration_inputs(doc):
        raise RuntimeError("integration inputs changed during assembly")
    info = _check_integration_checkout(doc)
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


def _reconcile_integration(doc, tstore):
    integration = doc.get("integration")
    if not integration or integration["status"] == "FAIL":
        return
    try:
        if integration["status"] == "assembling":
            intent = integration.get("assembly") or {}
            if intent.get("candidate"):
                _validate_landing_inputs(doc, tstore)
                _reconcile_assembly(doc, tstore, intent)
            elif not intent and integration.get("head"):
                info = _check_integration_checkout(doc)
                _check_legacy_assembly(integration, info)
                if info["ref"] != integration["ref"]:
                    raise RuntimeError("integration ref changed before the candidate was recorded")
            return
        if integration["status"] == "PASS" and doc["mode"] == "dag":
            _verify_join(doc, tstore, integration.get("verdict"))
        else:
            if integration["status"] == "PASS" and doc["streams"][doc["order"][0]].get("cleanup_requested"):
                _check_integration_binding(doc)
                _cleanup_fast_stream(doc, tstore)
            _validate_landing_inputs(doc, tstore)
            _check_integration_binding(doc)
    except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
        _integration_failure(doc, tstore, str(exc), "stale_integration")


def _verify_join(doc, tstore, verdict):
    _check_integration_binding(doc, check_tree=False)
    _require_gate(_graph_gate(doc, tstore.task_dir, "join", verdict=verdict), "join")


def _require_gate(result, phase):
    if not result["ok"]:
        raise RuntimeError("check-graph.sh %s failed: %s" % (phase, result["stderr"] or result["stdout"]))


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
    _save_summary(doc, tstore)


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
        _guard_task_checkout(store, doc, cwd, "read")
        operation = "%s/integration/%d" % (doc["tid"], attempt)
        if not supervisor.adopt_session(store, sess, operation, "vera", cwd, "integration"):
            if config.route(cfg, "vera") != "runtime":
                raise policy.Blocked("combined reviewer has no runtime binding")
            prompt = supervisor_prompt(doc["quintet_root"], "vera", "read", "integration", (),
                                       _build_handoff(doc, None, "combined"))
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
        _ref_matches(observed["integration_ref"], integration["branch"], integration["head"], doc["repo"])
        and _sha_matches(observed["verdict_base"], base, doc["repo"])
        and _ref_maps_match(integration["input_refs"], observed["input_refs"], doc["repo"])
    ):
        _integration_failure(doc, tstore, "combined verdict bindings do not match the prepared worktree", "combined_binding")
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


def resume_task(store, cfg, tid, run=False, timeout=None):
    """Reconcile live sessions and finish durable dispatch or assembly intents."""
    with _task_lock(store, tid):
        doc, tstore, tdir = _load(store, tid)
        _reconcile_task(store, doc, tstore, cfg=cfg, continue_dispatch=True)
        integration = doc.get("integration") or {}
        if integration.get("status") == "assembling" and (integration.get("assembly") or "assembly_inputs" in integration):
            out = _land_locked(store, cfg, doc, tstore, tdir)
        else:
            out = _save_summary(doc, tstore)
    return run_task(store, cfg, tid, timeout=timeout) if run else out


def _reconcile_task(store, doc, tstore, cfg=None, continue_dispatch=False):
    tstore.flush_outbox(doc)
    integration = doc.get("integration") or {}
    dispatched = []
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session") or {}
        if not act.get("dispatch_pending"):
            continue
        if continue_dispatch:
            session = _continue_dispatch(store, cfg, doc, tstore, tstore.task_dir, sid)
            if session:
                dispatched.append({"stream": sid, "stage": act["stage"], "session": session})
        elif act["session_id"]:
            session, stage = act["session_id"], act["stage"]
            operation = "%s/%s/%d" % (doc["tid"], sid, act["attempt"])
            cwd = act["review_worktree"] or s["worktree"]
            if supervisor.adopt_session(store, session, operation, stage, cwd, sid):
                _publish_dispatch(doc, tstore, s)
    for s in doc["streams"].values():
        if (s.get("active_session") or {}).get("attachment"):
            _accept_native_attachment(doc, tstore, s)
    _reconcile_active_sessions(store, doc, tstore)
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

    if doc["mode"] == "fast" and doc["streams"][doc["order"][0]].get("cleanup_requested"):
        _reconcile_integration(doc, tstore)
    for s in doc["streams"].values():
        if s.get("cleaned_up") or s["state"] not in ("verified", "felix_done", "stale") or s.get("needs_felix"):
            continue
        try:
            if doc["mode"] == "fast":
                _bound_stream_checkout(doc, s)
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
    _reconcile_integration(doc, tstore)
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
            return dispatched
        supervisor.reconcile_one(store, session_id)
        status = store.read(session_id)["status"]
        if status == "completed":
            _accept_combined(doc, tstore, _combined_result(store, session_id))
        elif status in events.TERMINAL:
            _integration_failure(doc, tstore, "combined review ended with status %s" % status, "combined_session_failed")
    return dispatched


def status_task(store, tid, auto_retry=False):
    with _task_lock(store, tid):
        doc, tstore, _ = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        return _save_summary(doc, tstore, auto_retry=auto_retry)


def retry_task(store, tid, sid, evidence, brief=None, action="retry"):
    with _task_lock(store, tid):
        doc, tstore, _ = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        if sid == "integration":
            if action in ("strategy", "replan"):
                record = tstore.record_strategy_change if action == "strategy" else tstore.record_replan
                record(sid, evidence)
                return _save_summary(doc, tstore)
            if not doc.get("integration") or doc["integration"]["status"] != "FAIL":
                raise ValueError("integration retry requires a recorded integration failure")
            if brief is not None:
                raise ValueError("integration retry does not accept a Felix brief")
            return _land_locked(store, None, doc, tstore, tstore.task_dir, retry_evidence=evidence)
        if sid not in doc["streams"]:
            raise ValueError("unknown stream %s" % sid)
        s = doc["streams"][sid]
        if s.get("active_session") or s.get("cleaned_up"):
            raise ValueError("stream %s has a registered stage or was cleaned up" % sid)
        for other in doc["streams"].values():
            if other.get("active_session") and sid in _upstream_ids(doc, other):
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
        return _save_summary(doc, tstore)


def _summary_doc(doc, tstore, recovery_status=None):
    integration = doc.get("integration")
    if integration and "pending_verdict" in integration:
        integration = {key: value for key, value in integration.items() if key != "pending_verdict"}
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
                "blocked_by": [up for up in doc["order"] if up in _upstream_ids(doc, doc["streams"][sid])
                               and doc["streams"][up]["state"] != "verified"],
                "sessions": doc["streams"][sid]["sessions"],
            }
            for sid in doc["order"]
        },
        "recovery": tstore.recovery_status() if recovery_status is None else recovery_status,
        "approval_required_for_target_merge": doc.get("approval_required_for_target_merge", False),
    }
