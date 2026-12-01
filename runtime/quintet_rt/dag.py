"""Event-driven DAG and single-stream fast-path task orchestrator (Python 3.8+ stdlib)."""
import math
import os
import re
import shlex
import textwrap
import time

from . import config, events, gates, notify, policy, recovery, state, supervisor, worktrees

_STREAM_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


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
        sid = raw.get("id")
        if (not isinstance(sid, str) or not _STREAM_ID_RE.fullmatch(sid)
                or sid in (".", "..", "_integration", "integration", ".review")):
            raise ValueError("invalid stream id %r" % (sid,))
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
    with state.file_guard(os.path.join(tdir, "advance.lock")):
        if os.path.isfile(os.path.join(tdir, "task.sqlite3")):
            raise ValueError("task %s already exists" % tid)
        return _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag)


def _submit_task(store, cfg, spec, project, quintet_root, tid, force_dag):
    streams, order = validate_spec(spec)
    repo = os.path.realpath(spec.get("repo") or project)
    base = worktrees.pin_base(repo, spec.get("base"))
    wt_root = os.path.realpath(spec.get("worktree_root") or worktrees.default_worktree_root(repo))
    if policy.inside(wt_root, repo) or policy.inside(wt_root, store.root):
        raise ValueError("worktree root must be outside the target checkout and runtime state")
    verify_default = spec.get("verify", True)
    if not isinstance(verify_default, bool):
        raise ValueError("verify must be a boolean")
    timeout = float(spec.get("timeout", 3600))
    if timeout <= 0 or not math.isfinite(timeout):
        raise ValueError("timeout must be positive and finite")
    retry_limit = int(spec.get("retry_limit", recovery.DEFAULT_LIMIT))
    if retry_limit < 1:
        raise ValueError("retry_limit must be positive")
    int_branch = spec.get("integration_branch") or ("integration/" + tid)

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

    stream_map = {}
    branches = {base["branch"], int_branch}
    for s in streams:
        rf, rv = _resolve_routes(cfg, s["route"], s["route_vera"])
        if s["branch"] in branches:
            raise ValueError("stream %s shares branch %s" % (s["id"], s["branch"]))
        if s["worktree"]:
            wt_info = worktrees.check_stream_worktree(s["worktree"], base, s["branch"])
        else:
            wt_info = worktrees.create_worktree(repo, wt_root, tid, s["id"], base["sha"], branch_name=s["branch"])
        if wt_info["branch"] in branches:
            raise ValueError("stream %s shares branch %s" % (s["id"], wt_info["branch"]))
        branches.add(wt_info["branch"])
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


def _task_lock(store, tid):
    tdir = _task_dir(store, tid)
    if not os.path.isfile(os.path.join(tdir, "task.sqlite3")):
        raise ValueError("unknown task %r" % tid)
    return state.file_guard(os.path.join(tdir, "advance.lock"))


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
        if not integration or not integration["input_refs"]:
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
        base_brief = s.get("vera_brief") or s.get("brief")
        active = s.get("active_session") or {}
        base_brief += ("\n\nRun the acceptance checks in %s and report commands and results. "
                       "Use the reviewed stream REF and bare BASE %s in your verdict."
                       % (active.get("review_worktree") or s["worktree"], doc["base"]["sha"]))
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
        )
    base_brief = s.get("brief") or ""
    if s.get("last_error"):
        base_brief = (base_brief + "\n\n### Prior Failure to Repair\n" + s["last_error"]).strip()
    return notify.build_handoff_brief(
        stream_id, base_ref, owned=s["write"], read_paths=s["read"],
        upstream_records=ups, base_brief=base_brief, stage="felix",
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


def _check_committed_ownership(script, stream, base, head, require_changes=False):
    result = gates.run_check_ownership(
        script, base, stream["write"], repo=stream["worktree"], head=head, require_changes=require_changes,
    )
    argv = ["bash", script, "--base", base, "--repo", stream["worktree"], "--head", head]
    if require_changes:
        argv.append("--require-changes")
    argv.extend(["--", *stream["write"]])
    observed = {"argv": argv, "rc": result["rc"], "summary": result["stdout"].partition("\n")[0]}
    return result, observed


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

    own_script = gates.find_script("check-ownership.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    if not info["clean"]:
        # Still run check-ownership --worktree so exact violations are captured before failing.
        own_wt = gates.run_check_ownership(own_script, base_sha, s["write"], worktree=s["worktree"])
        detail = "worktree dirty after felix exit"
        if not own_wt["ok"]:
            detail += ": " + (own_wt["stderr"] or own_wt["stdout"])
        s["state"] = "ownership_failed"
        s["last_error"] = detail
        tstore.record_failure(
            sid, detail, ["dirty_worktree" if own_wt["ok"] else "ownership_violation"],
            session_id=session_id, ref=info["ref"], base_sha=base_sha,
        )
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    if info["head"] == base_sha:
        detail = "no commits produced above BASE %s" % base_sha[:12]
        s["state"] = "ownership_failed"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["no_changes"], session_id=session_id, ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    own_res, observed = _check_committed_ownership(own_script, s, base_sha, info["head"], require_changes=True)
    checks = [observed]
    if not own_res["ok"]:
        detail = "ownership check failed: %s" % (own_res["stderr"] or own_res["stdout"])
        s["state"] = "ownership_failed"
        s["last_error"] = detail
        tstore.record_failure(
            sid, detail, ["ownership_violation"], session_id=session_id, ref=info["ref"], base_sha=base_sha
        )
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
        return

    # Also verify each commit in range in DAG mode (matching check-graph.sh check_owned_patch).
    rc, rev_out, _ = worktrees.git(s["worktree"], "rev-list", "--parents", "--topo-order",
                                   "%s..%s" % (base_sha, info["head"]), check=False)
    if rc != 0:
        raise RuntimeError("cannot list commits above BASE for %s" % sid)
    else:
        for row in rev_out.splitlines():
            parts = row.split()
            if len(parts) != 2:
                detail = "merge commits above BASE are disallowed in stream %s" % sid
                s["state"] = "ownership_failed"
                s["last_error"] = detail
                tstore.record_failure(sid, detail, ["merge_commit_disallowed"], session_id=session_id,
                                      ref=info["ref"], base_sha=base_sha)
                tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
                return
            csha, psha = parts
            if psha != base_sha or csha != info["head"]:
                cres, observed = _check_committed_ownership(own_script, s, psha, csha)
                if not cres["ok"]:
                    detail = "ownership check failed at commit %s: %s" % (csha[:12], cres["stderr"] or cres["stdout"])
                    s["state"] = "ownership_failed"
                    s["last_error"] = detail
                    tstore.record_failure(sid, detail, ["ownership_violation"], session_id=session_id,
                                          ref=info["ref"], base_sha=base_sha)
                    tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
                    return
                checks.append(observed)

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
                             snap_path=None, review_worktree=None):
    s = doc["streams"][sid]
    base_sha = doc["base"]["sha"]

    if not snap_path or not os.path.isfile(snap_path):
        raise RuntimeError("missing read-only snapshot for Vera on %s" % sid)
    ro_script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    ro_res = gates.run_readonly_verify(ro_script, snap_path, review_worktree or s["worktree"])
    if not ro_res["ok"]:
        detail = "readonly violation during vera: %s" % (ro_res["stderr"] or ro_res["stdout"])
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

    info = worktrees.checkout_info(s["worktree"])
    if not info["clean"] or info["ref"] != s.get("ref"):
        detail = "stream %s checkout mutated during or after vera (expected %s, got %s)" % (
            sid, s.get("ref"), info["ref"]
        )
        s["state"] = "failed"
        s["evidence_status"] = "FAIL"
        s["last_error"] = detail
        tstore.record_failure(sid, detail, ["stale_checkout"], session_id=session_id,
                              ref=info["ref"], base_sha=base_sha)
        tstore.update_attempt(sid, attempt, "failed", ref=info["ref"], detail=detail)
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
        if not act or not act.get("session_id"):
            continue
        sess_id = act["session_id"]
        if not os.path.isfile(store.path(sess_id, "session.json")):
            s["active_session"] = None
            s["state"] = "stale" if act["stage"] == "vera" else "failed"
            s["last_error"] = "interrupted before starting session %s" % sess_id
            tstore.abandon_recovery_attempt(sid, s["last_error"])
            tstore.update_attempt(sid, act["attempt"], "abandoned", detail=s["last_error"])
            changed = True
            continue
        supervisor.reconcile_one(store, sess_id)
        meta = store.read(sess_id)
        if meta["status"] not in events.TERMINAL:
            continue
        evs = events.read_events(store.path(sess_id, "events.jsonl"))
        fins = [e for e in evs if e["type"] == "session.finished"]
        rtext = fins[-1]["result_text"] if fins else ""
        s["active_session"] = None
        if act["stage"] == "felix":
            _process_felix_completion(doc, tstore, sid, act["attempt"], sess_id, meta["status"], rtext)
        else:
            _process_vera_completion(
                doc, tstore, sid, act["attempt"], sess_id, meta["status"], rtext,
                snap_path=act.get("snap_path"), review_worktree=act.get("review_worktree"),
            )
        changed = True
    return changed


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
    att, _ = tstore.begin_recovery_attempt(
        sid, "edit" if stage == "felix" else "recheck", "%s dispatch" % stage,
        session_id=sess_id, role=stage, stage=stage, ref=s.get("ref"), base_sha=doc["base"]["sha"],
    )
    act = {"session_id": sess_id, "role": stage, "stage": stage, "attempt": att,
           "snap_path": None, "review_worktree": None}
    if stage == "vera":
        try:
            s["pending_verified_against"] = _verified_against_snapshot(doc, s)
            upstream = _upstream_ids(doc, s)
            cwd = s["worktree"]
            if upstream:
                entries = [_entry(doc, k) for k in doc["order"] if k in upstream or k == sid]
                cwd = worktrees.create_review_trial(
                    doc["repo"], doc["worktree_root"], doc["tid"], sid, att, doc["base"]["sha"], entries,
                )
            act["review_worktree"] = cwd
            act["snap_path"] = _snapshot(doc, tdir, "%s-%d" % (sid, att), cwd)
        except (ValueError, RuntimeError, OSError) as exc:
            _fail_dispatch(doc, tstore, s, act, str(exc), "review_preparation")
            return None
    s["active_session"] = act
    s["state"] = stage + ("_awaiting_native" if native else "_running")
    if sess_id:
        s["sessions"].append(sess_id)
    tstore.save_task(doc["tid"], doc)
    if native:
        return None

    owned = s["write"] if stage == "felix" else ()
    brief = _build_handoff(doc, sid, stage)
    prompt = supervisor_prompt(doc["quintet_root"], stage, config.ACCESS[stage], sid, owned, brief)
    try:
        supervisor.start_session(
            store, stage, cfg["agents"][stage], act["review_worktree"] or s["worktree"], prompt,
            stream=sid, timeout=doc["timeout"], owned=owned, accounts=config.account_dirs(cfg), session_id=sess_id,
        )
    except (policy.Blocked, config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        _fail_dispatch(doc, tstore, s, act, str(exc), "dispatch_failed")
        return None
    return sess_id


def _snapshot(doc, tdir, label, cwd):
    script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    path = os.path.join(tdir, "snapshots", label + ".snap")
    result = gates.run_readonly_snapshot(script, cwd, path)
    if not result["ok"]:
        raise RuntimeError("check-readonly.sh snapshot failed: %s" % (result["stderr"] or result["stdout"]))
    return path


def _fail_dispatch(doc, tstore, stream, act, detail, failure):
    stream["active_session"] = None
    stream["state"] = "blocked"
    stream["last_error"] = detail
    if act["session_id"] in stream["sessions"]:
        stream["sessions"].remove(act["session_id"])
    tstore.record_failure(stream["id"], detail, [failure], session_id=act["session_id"],
                          ref=stream["ref"], base_sha=doc["base"]["sha"])
    tstore.update_attempt(stream["id"], act["attempt"], "failed", detail=detail)
    tstore.save_task(doc["tid"], doc)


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
        if not act or act["session_id"]:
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
        _reconcile_task(store, doc, tstore)
        scopes = tstore.recovery_status()["scopes"]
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
                      for act in [s.get("active_session")] if act and act["session_id"]]
    if wait and active_ids:
        notify.wait_sessions(store, active_ids, any_mode=True, timeout=timeout, reconcile_fn=supervisor.reconcile_one)
        out = status_task(store, tid, auto_retry=auto_retry)
    out["dispatched"] = dispatched
    return out


def _refresh_task_status(doc, scopes=None, auto_retry=False):
    streams = list(doc["streams"].values())
    states = {s["state"] for s in streams}
    if states == {"verified"}:
        integration = doc.get("integration") or {}
        doc["status"] = {"PASS": "landed", "prepared": "awaiting_combined"}.get(integration.get("status"), "verified")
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
    _refresh_task_status(doc, tstore.recovery_status()["scopes"], auto_retry=auto_retry)
    doc["updated_at"] = events.now()
    tstore.save_task(doc["tid"], doc)
    out = _summary_doc(doc, tstore)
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
        if res["status"] == "verified":
            if land:
                return land_task(store, cfg, tid, cleanup=cleanup)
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
        if stage == "vera":
            if verdict or ref or not gates.parse_stream_verdict(verdict_text, expected_stream=sid):
                raise ValueError("attach native Vera's complete STREAM verdict with --verdict-file")
            _process_vera_completion(
                doc, tstore, sid, act["attempt"], session_id, "completed", verdict_text,
                snap_path=act["snap_path"], review_worktree=expected_cwd,
            )
        else:
            if verdict or verdict_text:
                raise ValueError("attach a verdict only for Vera")
            if ref:
                info = worktrees.checkout_info(expected_cwd)
                if not _ref_matches(ref, info["branch"], info["head"], doc["repo"]):
                    raise ValueError("native Felix REF does not match prepared checkout")
            _process_felix_completion(doc, tstore, sid, act["attempt"], session_id or ("native-" + sid),
                                      "completed", result_text or "")
        tstore.bind_native_session(sid, act["attempt"], session_id)
        s["active_session"] = None
        _reconcile_integration(doc, tstore)
        return _save_summary(doc, tstore)


def land_task(store, cfg, tid, integration_branch=None, combined_verdict_text=None,
              combined_verify=False, cleanup=False):
    """Prepare the dedicated checkout and accept a separately observed combined verdict."""
    if combined_verify and combined_verdict_text is not None:
        raise ValueError("choose --combined-verify or --combined-verdict-file")
    with _task_lock(store, tid):
        doc, tstore, tdir = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        base = doc["base"]
        _save_summary(doc, tstore)
        worktrees.pin_base(doc["repo"], base["ref"])
        for s in doc["streams"].values():
            if s["state"] != "verified":
                raise RuntimeError("cannot land: %s is %s" % (s["id"], s["state"]))
        int_branch = integration_branch or doc["integration_branch"]
        if int_branch in {base["branch"]} | {s["branch"] for s in doc["streams"].values()}:
            raise ValueError("integration branch must differ from target and stream branches")
        dag_mode = doc["mode"] == "dag"
        if not dag_mode and (combined_verify or combined_verdict_text is not None):
            raise ValueError("combined verification is for DAG tasks")
        if dag_mode:
            _require_gate(_graph_gate(doc, tdir, "invalidate"), "invalidate")

        integration = doc["integration"]
        inputs = _integration_inputs(doc)
        if integration:
            if integration["branch"] != int_branch:
                raise ValueError("integration already prepared on %s" % integration["branch"])
            info = _check_integration_checkout(doc)
            if info["ref"] != integration["ref"]:
                raise RuntimeError("restore the recorded integration checkout before retrying: %s" % integration["ref"])
            sess = integration.get("session_id")
            if sess and integration["status"] != "prepared" and os.path.isfile(store.path(sess, "session.json")):
                supervisor.reconcile_one(store, sess)
                if store.read(sess)["status"] not in events.TERMINAL:
                    raise policy.Blocked("previous combined reviewer still active: %s" % sess)
            if integration["status"] == "PASS" and integration["input_refs"] == inputs and combined_verdict_text is None:
                if dag_mode:
                    try:
                        _require_gate(_graph_gate(doc, tdir, "join", verdict=integration["verdict"]), "join")
                    except RuntimeError as exc:
                        _integration_failure(doc, tstore, str(exc), "join")
                        raise
                return _save_summary(doc, tstore)
        if combined_verdict_text is not None and (
            not integration or integration["status"] != "prepared" or integration["input_refs"] != inputs
            or integration.get("session_id")
        ):
            raise ValueError("prepare the current integration checkout with task land before providing a verdict")

        if not integration:
            integration = worktrees.create_integration_worktree(
                doc["repo"], doc["worktree_root"], tid, base["sha"], int_branch,
            )
            integration.update(status="assembling", input_refs={})
            doc["integration_branch"] = int_branch
            doc["integration"] = integration
            tstore.save_task(tid, doc)
        if integration["input_refs"] != inputs:
            if integration["status"] in ("PASS", "prepared"):
                _integration_failure(doc, tstore, "assembly inputs changed", "stale_integration")
            integration["assembly_inputs"] = inputs
            tstore.save_task(tid, doc)
            entries = [_entry(doc, sid) for sid in doc["order"]]
            merged = worktrees.merge_streams(integration["worktree"], base["sha"], entries, integration["head"])
            if not merged["ok"]:
                raise RuntimeError(merged["error"])
            info = _check_integration_checkout(doc)
            if info["ref"] != merged["ref"]:
                raise RuntimeError("integration checkout changed during assembly: %s" % integration["worktree"])
            _accept_assembly(doc, tstore, info)

        if not dag_mode:
            attempt, _ = tstore.begin_recovery_attempt(
                "integration", "recheck", "check integration ownership", role="felix", stage="combined",
                ref=integration["ref"], base_sha=base["sha"],
            )
            integration["attempt"] = attempt
            s = doc["streams"][doc["order"][0]]
            script = gates.find_script("check-ownership.sh", project=doc["project"], quintet_root=doc["quintet_root"])
            result = gates.run_check_ownership(script, base["sha"], s["write"], repo=integration["worktree"],
                                               head=integration["head"], require_changes=True)
            if not result["ok"]:
                detail = "integration ownership failed: %s" % (result["stderr"] or result["stdout"])
                tstore.update_attempt("integration", attempt, "failed", detail=detail)
                _integration_failure(doc, tstore, detail, "integration_ownership")
                raise RuntimeError(detail)
            tstore.finish_recovery_pass("integration", attempt, "integration ownership PASS", ref=integration["ref"])
            integration.update(status="PASS", last_error=None)
            if cleanup:
                s["cleaned_up"], s["cleanup_error"] = worktrees.remove_worktree(doc["repo"], s["worktree"])
        else:
            if integration["status"] != "prepared":
                # Reserve a recovery recheck before handing the checkout to the combined reviewer.
                attempt, _ = tstore.begin_recovery_attempt(
                    "integration", "recheck", "prepare combined check", role="vera", stage="combined",
                    ref=integration["ref"], base_sha=base["sha"],
                )
                integration["attempt"] = attempt
                integration.pop("session_id", None)
                integration["snap_path"] = _snapshot(doc, tdir, "integration-%d" % attempt, integration["worktree"])
                integration.update(status="prepared", last_error=None)
                _save_summary(doc, tstore)
            if combined_verify:
                combined_verdict_text = _run_combined_vera(store, cfg, doc, tstore)
            if combined_verdict_text is None:
                return _save_summary(doc, tstore)
            _accept_combined(doc, tstore, tdir, combined_verdict_text)

        return _save_summary(doc, tstore)


def _integration_inputs(doc):
    return {sid: doc["streams"][sid]["ref"] for sid in doc["order"]}


def _check_integration_checkout(doc):
    integration = doc["integration"]
    cwd = integration["worktree"]
    info = worktrees.check_stream_worktree(cwd, doc["base"], integration["branch"])
    if not info["clean"]:
        raise RuntimeError("integration checkout is dirty: %s" % cwd)
    _, gitdir, _ = worktrees.git(cwd, "rev-parse", "--absolute-git-dir")
    if any(os.path.lexists(os.path.join(gitdir.strip(), marker)) for marker in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer",
    )):
        raise RuntimeError("integration checkout has a Git operation in progress: %s" % cwd)
    script = gates.find_script("check-ownership.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    result = gates.run_check_ownership(script, info["head"], (".",), worktree=cwd)
    if not result["ok"]:
        raise RuntimeError("integration checkout failed cleanliness check: %s" % (result["stderr"] or result["stdout"]))
    return info


def _accept_assembly(doc, tstore, info):
    integration = doc["integration"]
    inputs = integration["assembly_inputs"]
    tips = [worktrees.parse_branch_ref(ref)[1] for ref in inputs.values()]
    worktrees.check_integration_assembly(integration["worktree"], doc["base"]["sha"], info["head"], tips)
    integration.update(head=info["head"], ref=info["ref"], input_refs=inputs, status="assembling", last_error=None)
    del integration["assembly_inputs"]
    tstore.save_task(doc["tid"], doc)


def _reconcile_integration(doc, tstore):
    integration = doc.get("integration")
    if not integration or (integration["status"] == "FAIL" and not integration.get("assembly_inputs")):
        return
    try:
        worktrees.pin_base(doc["repo"], doc["base"]["ref"])
        info = _check_integration_checkout(doc)
        inputs = _integration_inputs(doc)
        if info["ref"] != integration["ref"]:
            if integration.get("assembly_inputs") != inputs or any(
                s["state"] != "verified" for s in doc["streams"].values()
            ):
                raise RuntimeError("integration ref changed (expected %s, current %s)" % (integration["ref"], info["ref"]))
            if doc["mode"] == "dag":
                _require_gate(_graph_gate(doc, tstore.task_dir, "invalidate"), "invalidate")
            _accept_assembly(doc, tstore, info)
        if integration["status"] in ("PASS", "prepared") and integration["input_refs"] != inputs:
            raise RuntimeError("integration inputs changed")
    except (RuntimeError, ValueError, OSError, policy.Blocked) as exc:
        if integration["status"] != "FAIL":
            _integration_failure(doc, tstore, str(exc), "stale_integration")


def _require_gate(result, phase):
    if not result["ok"]:
        raise RuntimeError("check-graph.sh %s failed: %s" % (phase, result["stderr"] or result["stdout"]))


def _integration_failure(doc, tstore, detail, fingerprint):
    integration = doc["integration"]
    tstore.record_failure("integration", detail, [fingerprint], ref=integration["ref"], base_sha=doc["base"]["sha"])
    if integration["status"] == "prepared" and integration.get("attempt"):
        tstore.update_attempt("integration", integration["attempt"], "failed", detail=detail)
    integration.update(status="FAIL", last_error=detail)
    _save_summary(doc, tstore)


def _run_combined_vera(store, cfg, doc, tstore):
    if config.route(cfg, "vera") != "runtime":
        raise ValueError("Vera is native. Use task handoff and provide --combined-verdict-file")
    integration = doc["integration"]
    sess = integration.get("session_id")
    if not sess:
        sess = state.new_id()
        integration["session_id"] = sess
        tstore.bind_native_session("integration", integration["attempt"], sess)
        tstore.save_task(doc["tid"], doc)
        prompt = supervisor_prompt(doc["quintet_root"], "vera", "read", "integration", (),
                                   _build_handoff(doc, None, "combined"))
        try:
            supervisor.start_session(store, "vera", cfg["agents"]["vera"], integration["worktree"], prompt,
                                     stream="integration", timeout=doc["timeout"], accounts=config.account_dirs(cfg),
                                     session_id=sess)
        except (policy.Blocked, config.ConfigError, OSError, ValueError, RuntimeError) as exc:
            _integration_failure(doc, tstore, str(exc), "combined_dispatch")
            raise
    if not os.path.isfile(store.path(sess, "session.json")):
        _integration_failure(doc, tstore, "combined review interrupted before dispatch", "combined_interrupted")
        raise RuntimeError(integration["last_error"])
    done, _ = notify.wait_sessions(store, [sess], timeout=doc["timeout"], reconcile_fn=supervisor.reconcile_one)
    if not done:
        raise policy.Blocked("combined review still running: %s" % sess)
    if store.read(sess)["status"] != "completed":
        _integration_failure(doc, tstore, "combined review did not complete: %s" % sess, "combined_session_failed")
        raise RuntimeError(integration["last_error"])
    return _combined_result(store, sess)


def _combined_result(store, sid):
    fins = [e for e in events.read_events(store.path(sid, "events.jsonl")) if e["type"] == "session.finished"]
    return (fins[-1]["result_text"] if fins else None) or ""


def _accept_combined(doc, tstore, tdir, verdict_text):
    integration = doc["integration"]
    observed = gates.parse_join_verdict(verdict_text)
    base = doc["base"]["sha"]
    if not observed or not (
        _ref_matches(observed["integration_ref"], integration["branch"], integration["head"], doc["repo"])
        and _sha_matches(observed["verdict_base"], base, doc["repo"])
        and _ref_maps_match(integration["input_refs"], observed["input_refs"], doc["repo"])
    ):
        _integration_failure(doc, tstore, "combined verdict bindings do not match the prepared checkout", "combined_binding")
        raise RuntimeError(integration["last_error"])
    script = gates.find_script("check-readonly.sh", project=doc["project"], quintet_root=doc["quintet_root"])
    result = gates.run_readonly_verify(script, integration["snap_path"], integration["worktree"])
    if not result["ok"] or observed["status"] != "PASS":
        detail = result["stderr"] or result["stdout"] if not result["ok"] else "combined verdict %s" % observed["status"]
        _integration_failure(doc, tstore, detail, "combined_readonly" if not result["ok"] else "combined_verdict")
        raise RuntimeError(integration["last_error"])
    try:
        _require_gate(_graph_gate(doc, tdir, "join", verdict=observed), "join")
    except RuntimeError as exc:
        _integration_failure(doc, tstore, str(exc), "join")
        raise
    integration.update(status="PASS", verdict=observed, last_error=None)
    tstore.finish_recovery_pass("integration", integration["attempt"], "combined join PASS", ref=integration["ref"])


def resume_task(store, cfg, tid, run=False, timeout=None):
    """Reconcile crashed/live supervisors, Git refs, and pending recovery attempts."""
    out = status_task(store, tid)
    return run_task(store, cfg, tid, timeout=timeout) if run else out


def _reconcile_task(store, doc, tstore):
    _reconcile_active_sessions(store, doc, tstore)
    integration = doc.get("integration") or {}
    for att in tstore.in_flight_attempts():
        sid = att["scope"]
        if sid == "integration":
            if integration.get("status") == "prepared" and integration.get("attempt") == att["attempt"]:
                continue
        elif (doc["streams"][sid].get("active_session") or {}).get("attempt") == att["attempt"]:
            continue
        detail = "interrupted while preparing %s dispatch" % att["stage"]
        tstore.abandon_recovery_attempt(sid, detail)
        tstore.update_attempt(sid, att["attempt"], "abandoned", detail=detail)

    for s in doc["streams"].values():
        if s.get("cleaned_up") or s["state"] not in ("verified", "felix_done", "stale") or s.get("needs_felix"):
            continue
        try:
            info = worktrees.check_stream_worktree(s["worktree"], doc["base"], s["branch"])
            if info["clean"] and info["ref"] == s["ref"]:
                continue
            detail = "checkout changed (expected %s, current %s)" % (s["ref"], info["ref"])
        except (RuntimeError, ValueError, policy.Blocked) as exc:
            detail = str(exc)
        s.update(state="stale", evidence_status="FAIL", needs_felix=True, last_error=detail)
        tstore.record_failure(s["id"], detail, ["stale_checkout"], ref=s["ref"], base_sha=doc["base"]["sha"])
    _reconcile_integration(doc, tstore)
    session_id = integration.get("session_id")
    if session_id and integration["status"] == "prepared":
        if not os.path.isfile(store.path(session_id, "session.json")):
            _integration_failure(doc, tstore, "combined review interrupted before dispatch", "combined_interrupted")
            return
        supervisor.reconcile_one(store, session_id)
        status = store.read(session_id)["status"]
        if status == "completed":
            try:
                _accept_combined(doc, tstore, tstore.task_dir, _combined_result(store, session_id))
            except RuntimeError:
                if integration["status"] != "FAIL":
                    raise
        elif status in events.TERMINAL:
            _integration_failure(doc, tstore, "combined review ended with status %s" % status, "combined_session_failed")


def status_task(store, tid, auto_retry=False):
    with _task_lock(store, tid):
        doc, tstore, _ = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        return _save_summary(doc, tstore, auto_retry=auto_retry)


def retry_task(store, tid, sid, evidence, brief=None, action="retry"):
    with _task_lock(store, tid):
        doc, tstore, _ = _load(store, tid)
        _reconcile_task(store, doc, tstore)
        if sid == "integration" and action in ("strategy", "replan"):
            record = tstore.record_strategy_change if action == "strategy" else tstore.record_replan
            record(sid, evidence)
            return _save_summary(doc, tstore)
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
        else:
            tstore.record_failure(sid, evidence, ["coordinator_retry"], ref=s["ref"], base_sha=doc["base"]["sha"])
        if brief is not None:
            s["brief"] = brief
        s.update(state="ready", evidence_status=None, last_error=evidence)
        return _save_summary(doc, tstore)


def _summary_doc(doc, tstore):
    return {
        "task_id": doc["tid"],
        "mode": doc["mode"],
        "status": doc["status"],
        "base": doc["base"],
        "integration_branch": doc["integration_branch"],
        "integration": doc.get("integration"),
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
                "last_error": doc["streams"][sid]["last_error"],
                "blocked_by": [up for up in doc["order"] if up in _upstream_ids(doc, doc["streams"][sid])
                               and doc["streams"][up]["state"] != "verified"],
                "sessions": doc["streams"][sid]["sessions"],
            }
            for sid in doc["order"]
        },
        "recovery": tstore.recovery_status(),
        "approval_required_for_target_merge": doc.get("approval_required_for_target_merge", False),
    }
