"""quintet-rt command line. JSON on stdout (doctor: text unless --json).

Exit codes: 0 ok, 1 session failed, 2 usage/config error, 3 blocked by policy, capability, or strict doctor
readiness checks, 124 timeout.
"""
import argparse
import json
import os
import platform
import sys

from . import adapters, config, dag, events, gates, notify, policy, recovery, state, supervisor, worktrees
from .policy import Blocked

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class UsageError(Exception):
    pass


def _parser():
    p = argparse.ArgumentParser(prog="quintet-rt", description="Quintet heterogeneous runtime")
    p.add_argument("--project", help="project directory (default: primary Git checkout for the current directory)")
    p.add_argument("--quintet-root", help="dir holding agents/<role>.md (default: parent of the runtime dir)")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor"); d.add_argument("--json", action="store_true"); d.add_argument("--strict", action="store_true")
    pl = sub.add_parser("plan"); pl.add_argument("role", choices=config.ROLES)
    pl.add_argument("--cwd"); pl.add_argument("--json", action="store_true")
    for name in ("dispatch", "resume"):
        s = sub.add_parser(name)
        if name == "dispatch":
            s.add_argument("role", choices=config.ROLES); s.add_argument("--cwd", required=True)
            s.add_argument("--stream"); s.add_argument("--owned", action="append", default=[])
        else:
            s.add_argument("id")
        s.add_argument("--brief", required=True, help="file with the brief ('-' = stdin); never passed via argv")
        s.add_argument("--timeout", type=float, default=None)
    w = sub.add_parser("wait"); w.add_argument("ids", nargs="+"); w.add_argument("--timeout", type=float)
    g = w.add_mutually_exclusive_group(); g.add_argument("--any", action="store_true"); g.add_argument("--all", action="store_true")
    wm = sub.add_parser("wait-multi")
    wm.add_argument("--project-session", action="extend", nargs="+", required=True,
                    metavar="PROJECT:SID", help="project_path:session_id pair(s) across repositories")
    wm.add_argument("--timeout", type=float)
    wg = wm.add_mutually_exclusive_group(); wg.add_argument("--any", action="store_true"); wg.add_argument("--all", action="store_true")
    st = sub.add_parser("status"); st.add_argument("ids", nargs="*")
    sm = sub.add_parser("status-multi")
    sm.add_argument("--project", dest="projects", action="extend", nargs="+", required=True,
                    metavar="PROJECT", help="project path(s) to inspect")
    ev = sub.add_parser("events"); ev.add_argument("id"); ev.add_argument("--follow", action="store_true")
    ev.add_argument("--after", type=int, default=0)
    for name in ("result", "cancel"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("reconcile")

    tk = sub.add_parser("task")
    tsub = tk.add_subparsers(dest="task_cmd", required=True)

    ts = tsub.add_parser("submit")
    ts.add_argument("--spec", help="JSON task spec file ('-' = stdin)")
    ts.add_argument("--id", default="a", help="stream id for single-stream CLI submit")
    ts.add_argument("--brief", help="brief file ('-' = stdin) for single-stream CLI submit")
    ts.add_argument("--owned", action="append", default=[], help="owned glob(s) for single-stream CLI submit")
    ts.add_argument("--repo", help="git repository path (default: project)")
    ts.add_argument("--base", help="pinned base branch or branch@sha")
    ts.add_argument("--integration-branch", help="integration branch name")
    ts.add_argument("--worktree-root", help="explicit external root for new worktrees (default: target project's .wt)")
    ts.add_argument("--tid", help="explicit task id")
    ts.add_argument("--no-verify", action="store_true")
    ts.add_argument("--force-dag", action="store_true")
    ts.add_argument("--timeout", type=float, default=None)

    tst = tsub.add_parser("step")
    tst.add_argument("tid")
    tst.add_argument("--wait", action="store_true")
    tst.add_argument("--timeout", type=float)
    tst.add_argument("--no-auto-retry", action="store_true")

    tr = tsub.add_parser("run")
    tr.add_argument("tid")
    tr.add_argument("--timeout", type=float, default=None)
    tr.add_argument("--land", action="store_true")
    tr.add_argument("--no-auto-retry", action="store_true")
    tr.add_argument("--cleanup", action="store_true")

    tsub.add_parser("status").add_argument("tid")

    th = tsub.add_parser("handoff")
    th.add_argument("tid")
    th.add_argument("stream", nargs="?")
    th.add_argument("--stage", choices=("felix", "vera", "combined"), default="felix")

    ta = tsub.add_parser("attach")
    ta.add_argument("tid")
    ta.add_argument("stream")
    ta.add_argument("--stage", choices=("felix", "vera"), default="felix")
    ta.add_argument("--cwd")
    ta.add_argument("--ref")
    ta.add_argument("--verdict", choices=("PASS", "FAIL", "NOT RUN", "BLOCKED"))
    ta.add_argument("--verdict-file")
    ta.add_argument("--result-text")
    ta.add_argument("--session-id")

    tl = tsub.add_parser("land")
    tl.add_argument("tid")
    tl.add_argument("--integration-branch")
    tl.add_argument("--combined-verdict-file")
    tl.add_argument("--combined-verify", action="store_true")
    tl.add_argument("--cleanup", action="store_true")

    tres = tsub.add_parser("resume")
    tres.add_argument("tid")
    tres.add_argument("--run", action="store_true")
    tres.add_argument("--timeout", type=float, default=None)

    trtry = tsub.add_parser("retry")
    trtry.add_argument("tid")
    trtry.add_argument("stream")
    trtry.add_argument("--evidence", required=True)
    trtry.add_argument("--brief", help="updated Felix brief file ('-' = stdin)")

    tstrat = tsub.add_parser("strategy")
    tstrat.add_argument("tid")
    tstrat.add_argument("stream")
    tstrat.add_argument("--evidence", required=True)

    trep = tsub.add_parser("replan")
    trep.add_argument("tid")
    trep.add_argument("stream")
    trep.add_argument("--evidence", required=True)
    return p


def _brief(path):
    try:
        if path == "-":
            return sys.stdin.read()
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise UsageError("cannot read brief: %s" % e)


def compose_prompt(root, role, access, stream, owned, brief):
    prof = os.path.join(root, "agents", role + ".md")
    try:
        with open(prof, encoding="utf-8") as f:
            profile = f.read().strip()
    except OSError:
        raise UsageError("role profile not found: %s" % prof)
    rule = ("write access, limited to the owned paths: " + (", ".join(owned) or "(none declared)")
            if access == "write" else "read-only: you must not modify any file")
    return ("# Quintet worker session\nRole: %s\nAccess: %s\nStream: %s\n"
            "You are a worker: do not delegate, spawn subagents, or run quintet-rt.\n\n"
            "## Role profile\n%s\n\n## Brief\n%s\n" % (role, rule, stream or "-", profile, brief))


def _cwd(path):
    p = os.path.realpath(path)
    if not os.path.isdir(p):
        raise UsageError("cwd is not a directory: %s" % path)
    return p


def _summary(store, sid):
    m = store.read(sid)
    keys = ("id", "role", "stream", "harness", "status", "native_session_id", "cwd", "created_at", "finished_at")
    out = {k: m.get(k) for k in keys}
    out["supervisor_alive"] = store.alive(m)
    return out


def _timeout(a, cfg=None):
    """--timeout must be a non-negative finite number of seconds (0 = unlimited per ADR 0009)."""
    t = a.timeout
    if t is None:
        return config.default_timeout_sec(cfg)
    if not (t >= 0) or t == float("inf"):
        raise UsageError("--timeout must be a non-negative finite number of seconds (0 = unlimited), got %r" % (t,))
    return t


def _wait_timeout(a):
    """wait and wait-multi allow None or 0 (unlimited wait), rejecting negative or non-finite values."""
    t = a.timeout
    if t is None:
        return None
    if not (t >= 0) or t == float("inf"):
        raise UsageError("--timeout must be a non-negative finite number of seconds, got %r" % (t,))
    return None if t == 0 else t


def _project_store(path):
    proj = worktrees.project_root(path)
    state_root = state.state_path(proj)
    worktrees.validate_state_root(proj, state_root)
    return proj, state.Store(state.state_dir(proj))


def _parse_project_session(raw):
    if ":" not in raw:
        raise UsageError("invalid --project-session %r: expected <project_path>:<sid>" % (raw,))
    proj_raw, sid = raw.rsplit(":", 1)
    if not proj_raw or not sid:
        raise UsageError("invalid --project-session %r: expected <project_path>:<sid>" % (raw,))
    return proj_raw, sid


def _run_wait_multi(a):
    _guard_worker()
    timeout = _wait_timeout(a)
    stores_by_proj = {}
    entries = []
    entry_meta = {}  # (store.root, sid) -> (proj, store, sid)
    for raw in a.project_session:
        proj_raw, sid = _parse_project_session(raw)
        proj = worktrees.project_root(proj_raw)
        if proj not in stores_by_proj:
            _, st = _project_store(proj)
            stores_by_proj[proj] = st
        st = stores_by_proj[proj]
        entries.append((st, sid))
        entry_meta.setdefault((st.root, sid), (proj, st, sid))
    done_keys, pending_keys = notify.wait_multi_sessions(
        entries, timeout=timeout, reconcile_fn=supervisor.reconcile_one, any_mode=a.any,
    )
    sessions = []
    for key, (proj, st, sid) in entry_meta.items():
        s = _summary(st, sid)
        s["project"] = proj
        s["state_dir"] = st.root
        sessions.append(s)
    done_set = set(done_keys)
    bad = [s for s in sessions if (s["state_dir"], s["id"]) in done_set and s["status"] != "completed"]
    met = (not pending_keys) or (a.any and bool(done_keys))
    done = [{"project": entry_meta[k][0], "state_dir": k[0], "id": k[1]} for k in done_keys]
    pending = [{"project": entry_meta[k][0], "state_dir": k[0], "id": k[1]} for k in pending_keys]
    return {"done": done, "pending": pending, "timed_out": not met, "sessions": sessions}, \
        124 if not met else (1 if bad else 0)


def _run_status_multi(a):
    _guard_worker()
    seen = set()
    projects_out = []
    all_sessions = []
    for raw in a.projects:
        proj, st = _project_store(raw)
        if proj in seen:
            continue
        seen.add(proj)
        ids = st.ids()
        blocked = {}
        supervisor.reconcile(st, ids, blocked=blocked)
        proj_sessions = []
        for sid in ids:
            s = _summary(st, sid)
            s["project"] = proj
            s["state_dir"] = st.root
            if sid in blocked:
                s["recovery_blocked"] = blocked[sid]
            proj_sessions.append(s)
            all_sessions.append(s)
        projects_out.append({"project": proj, "state_dir": st.root, "sessions": proj_sessions})
    return {"projects": projects_out, "sessions": all_sessions}, 0


def _plan(cfg, role, cwd):
    b = cfg["agents"][role] if cfg else None
    access = config.ACCESS[role]
    permissions = b.get("permissions", "role") if b else "role"
    out = {"role": role, "access": access, "route": config.route(cfg, role), "git_policy": policy.GIT_POLICY,
           "permissions": permissions}
    if out["route"] == "native":
        out["note"] = "use the host's native subagent with its own permissions"
        return out
    adapter = adapters.get(b["harness"])
    from .adapters.base import RunSpec
    spec = RunSpec(role=role, access=access, cwd=cwd, prompt="", model=b["model"], effort=b["effort"],
                   permissions=permissions, account=b.get("account"))
    out["binding"] = b
    problem = policy.binding_problem(adapter, permissions, spec.account)
    if problem:
        out["blocked"] = problem
        return out
    out["tool_restriction"] = adapter.tool_restriction(access, permissions)
    try:
        argv, aenv = adapter.argv_env(spec)
    except Blocked as e:
        out["blocked"] = str(e)
        return out
    cred = adapter.credential_spec()
    keys = ["QUINTET_WORKER", "QUINTET_SESSION_DIR"]
    if b.get("account") and cred.env_var:
        keys.append(cred.env_var)
    keys.extend((aenv or {}).keys())
    out.update(argv=list(argv), prompt_delivery="adapter protocol (stdin); never argv",
               env="inherits parent environment", env_keys=sorted(set(keys)),
               effort_supported=(b["effort"] is None or b["effort"] in adapter.harness_effort_map()))
    return out


def _doctor(project, cfg, srcs, cfg_error):
    ad, matrix, warnings, binding_problems = {}, [], [], {}
    if adapters.fake_enabled():
        warnings.append("TEST MODE: QUINTET_RT_TESTING and QUINTET_RT_FAKE_ADAPTER are set; every harness is the "
                        "scripted fake, NOT a real model. Never use this for real work.")
    for h in config.HARNESSES:
        try:
            a = adapters.get(h)
            ad[h] = {"installed": True, "capabilities": a.capabilities(), "probe": a.probe()}
        except Blocked as e:
            ad[h] = {"installed": False, "reason": str(e)}
        except Exception as e:  # a probe must never crash the report
            ad[h] = {"installed": True, "probe_error": "%s: %s" % (type(e).__name__, e)}
    if cfg:
        for role in config.ROLES:
            b = cfg["agents"][role]
            h, route, permissions = b["harness"], config.route(cfg, role), b["permissions"]
            row = {"role": role, "harness": h, "route": route, "permissions": permissions}
            if route == "native":
                row["tool_restriction"] = "set by host harness"
            elif ad[h].get("installed") and not ad[h].get("probe_error"):
                adapter = adapters.get(h)
                problem = policy.binding_problem(adapter, permissions, b.get("account"))
                if problem:
                    row["blocked"] = binding_problems[role] = problem
                    warnings.append("%s: %s" % (role, problem))
                else:
                    row.update(policy.restrictions(config.ACCESS[role], adapter, permissions))
            matrix.append(row)
    problems = []
    if cfg_error:
        problems.append("config: %s" % cfg_error)
    for role in (config.ROLES if cfg else ()):
        h = cfg["agents"][role]["harness"]
        if config.route(cfg, role) == "native":
            continue  # served by the host's native subagent: no adapter involved
        a = ad[h]
        probe = a.get("probe") if isinstance(a.get("probe"), dict) else {}
        if role in binding_problems:
            problems.append("%s: %s" % (role, binding_problems[role]))
        elif not a.get("installed"):
            problems.append("%s: adapter %s missing (%s)" % (role, h, a.get("reason")))
        elif a.get("probe_error"):
            problems.append("%s: adapter %s probe failed (%s)" % (role, h, a["probe_error"]))
        elif not probe.get("binary"):
            problems.append("%s: adapter %s binary missing" % (role, h))
        elif probe.get("usable") is False and probe.get("class") != "auth":
            problems.append("%s: adapter %s not usable (%s%s)" % (
                role, h, probe.get("class") or "unknown", ": " + str(probe["reason"]) if probe.get("reason") else ""))
    return {"platform": platform.platform(), "python": platform.python_version(),
            "config": {"sources": srcs, "error": cfg_error, "effective": cfg}, "adapters": ad, "matrix": matrix,
            "dispatch_ready": not problems, "not_ready": problems, "warnings": warnings,
            "in_worker": policy.guard_marker() is not None}


def _doctor_text(r):
    L = ["WARNING: " + w for w in r["warnings"]]
    L += ["config: %s" % (r["config"]["error"] or ", ".join(r["config"]["sources"]) or "none (native-only)")]
    for h, a in r["adapters"].items():
        L.append("adapter %s: %s" % (h, "installed, probe=%s" % json.dumps(a.get("probe")) if a["installed"] else a["reason"]))
    for m in r["matrix"]:
        line = "%s/%s [%s] permissions=%s" % (m["role"], m["harness"], m["route"], m["permissions"])
        if "tool_restriction" in m:
            line += " tool=" + m["tool_restriction"]
        if "filesystem_restriction" in m:
            line += " fs=%s net=%s" % (m["filesystem_restriction"], m["network_restriction"])
        L.append(line)
    L += ["not ready: " + p for p in r["not_ready"]]
    L.append("dispatch_ready: %s" % r["dispatch_ready"])
    return "\n".join(L)


def _guard_worker():
    """Mutating commands (dispatch, resume, cancel, reconcile) are refused inside a worker. Any non-empty value of a
    marker counts, including "0". policy.clean_env sets the markers for every runtime worker."""
    marker = policy.guard_marker()
    if marker:
        raise Blocked("recursion guard: %s is set; workers must not dispatch, resume or cancel workers" % marker)


def _launch(a, store, cfg, project, role, cwd, prompt, **kw):
    if config.route(cfg, role) == "native":
        raise UsageError("role %s routes native (same harness as main, no overrides); use the host's native subagent" % role)
    config.guard_cwd(project, cwd, config.ACCESS[role])
    if policy.inside(store.root, cwd):
        raise Blocked("runtime state is inside the worker checkout: %s" % cwd)
    meta = supervisor.start_session(
        store, role, cfg["agents"][role], cwd, prompt, timeout=_timeout(a, cfg),
        limits=config.limits(cfg), project_id=project, **kw,
    )
    return {"session": meta["id"], "status": meta["status"], "role": role, "harness": meta["harness"],
            "route": "runtime"}


def run(a, out):
    """Returns (payload, exit_code)."""
    if a.cmd == "wait-multi":
        return _run_wait_multi(a)
    if a.cmd == "status-multi":
        return _run_status_multi(a)
    project = worktrees.project_root(a.project or os.getcwd())
    root = os.path.realpath(a.quintet_root or ROOT_DEFAULT)
    if a.cmd == "doctor":
        try:
            cfg, srcs = config.load(project)
            err = None
        except config.ConfigError as e:
            cfg, srcs, err = None, [], str(e)
        r = _doctor(project, cfg, srcs, err)
        if r["config"].get("error"):
            code = 3 if a.strict else 0
        else:
            code = 0 if (not a.strict or r["dispatch_ready"]) else 3
        return (r if a.json else _doctor_text(r)), code
    cfg, _ = config.load(project)
    state_root = state.state_path(project)
    worktrees.validate_state_root(project, state_root)
    if a.cmd == "plan":
        return _plan(cfg, a.role, _cwd(a.cwd or os.getcwd())), 0
    if a.cmd == "dispatch" and policy.inside(state_root, _cwd(a.cwd)):
        raise Blocked("runtime state is inside the worker checkout: %s" % a.cwd)
    store = state.Store(state.state_dir(project))
    if a.cmd == "dispatch":
        _guard_worker()
        _timeout(a, cfg)
        cwd = _cwd(a.cwd)
        owned = []
        for o in a.owned:
            if not policy._comps(o):
                raise Blocked("invalid --owned pattern %r: must be a non-empty relative path without '..' or "
                              "control characters (required for overlap checks)" % (o,))
            try:
                owned.append(gates.normalize_pattern(o.strip().replace("\\", "/")))
            except ValueError as e:
                raise Blocked("invalid --owned pattern %r (required for overlap checks): %s" % (o, e))
        prompt = compose_prompt(root, a.role, config.ACCESS[a.role], a.stream, owned, _brief(a.brief))
        return _launch(a, store, cfg, project, a.role, cwd, prompt, stream=a.stream, owned=owned), 0
    if a.cmd == "resume":
        _guard_worker()
        _timeout(a, cfg)
        supervisor.reconcile_one(store, a.id)
        old = store.read(a.id)
        if old["status"] not in events.TERMINAL:
            raise UsageError("session %s is still %s" % (a.id, old["status"]))
        if not old["native_session_id"]:
            raise Blocked("session %s has no native session id to resume" % a.id)
        if not events.valid_native_id(old["native_session_id"]):
            raise Blocked("session %s has a malformed native session id; refusing to pass it to a harness" % a.id)
        if cfg is None or cfg["agents"][old["role"]]["harness"] != old["harness"]:
            raise UsageError("configured harness for %s no longer matches the session's (%s)" % (old["role"], old["harness"]))
        if cfg["agents"][old["role"]].get("account") != old.get("account"):
            raise Blocked("configured account for %s no longer matches the session's account binding" % old["role"])
        prompt = compose_prompt(root, old["role"], old["access"], old["stream"], old["owned_paths"], _brief(a.brief))
        res = _launch(a, store, cfg, project, old["role"], old["cwd"], prompt, stream=old["stream"],
                      owned=old["owned_paths"], resume_of=a.id, resume_id=old["native_session_id"])
        return res, 0
    if a.cmd == "wait":
        _guard_worker()
        timeout = _wait_timeout(a)
        done, pending = supervisor.wait(store, a.ids, a.any, timeout)
        sessions = [_summary(store, s) for s in a.ids]
        bad = [s for s in sessions if s["id"] in done and s["status"] != "completed"]
        met = (not pending) or (a.any and done)
        return {"done": done, "pending": pending, "timed_out": not met, "sessions": sessions}, \
            124 if not met else (1 if bad else 0)
    if a.cmd == "status":
        _guard_worker()
        ids = a.ids or store.ids()
        blocked = {}
        supervisor.reconcile(store, ids, blocked=blocked)
        sessions = [_summary(store, sid) for sid in ids]
        for session in sessions:
            if session["id"] in blocked:
                session["recovery_blocked"] = blocked[session["id"]]
        return {"sessions": sessions}, 0
    if a.cmd == "events":
        if a.follow:
            _guard_worker()
        return None, _events(store, a, out)
    if a.cmd == "result":
        _guard_worker()
        supervisor.reconcile_one(store, a.id)
        m = store.read(a.id)
        if m["status"] not in events.TERMINAL:
            raise UsageError("session %s is not finished (status %s)" % (a.id, m["status"]))
        evs = events.read_events(store.path(a.id, "events.jsonl"))
        fins = [e for e in evs if e["type"] == "session.finished"]
        if not fins:
            raise RuntimeError("session %s is %s but has no session.finished event" % (a.id, m["status"]))
        fin = fins[-1]
        return {"id": a.id, "status": m["status"], "result_text": fin["result_text"],
                "native_session_id": fin["native_session_id"],
                "errors": [e for e in evs if e["type"] == "error"],
                "usage": [e for e in evs if e["type"] == "usage"]}, 0 if m["status"] == "completed" else 1
    if a.cmd == "cancel":
        _guard_worker()
        return {"id": a.id, "cancel": supervisor.cancel(store, a.id)}, 0
    if a.cmd == "reconcile":
        _guard_worker()
        blocked = {}
        payload = {"crashed": supervisor.reconcile(store, blocked=blocked)}
        if blocked:
            payload["recovery_blocked"] = blocked
        return payload, 3 if blocked else 0
    if a.cmd == "task":
        return _run_task_cmd(a, store, cfg, project, root)
    raise UsageError("unknown command")


def _run_task_cmd(a, store, cfg, project, root):
    tc = a.task_cmd
    if tc == "submit":
        _guard_worker()
        resolved_timeout = _timeout(a, cfg)
        if a.spec:
            spec = json.loads(_brief(a.spec))
            if not isinstance(spec, dict):
                raise UsageError("task spec must be a JSON object")
        else:
            if not a.brief or not a.owned:
                raise UsageError("task submit requires --spec or (--brief and --owned)")
            spec = {
                "streams": [{
                    "id": a.id,
                    "brief": _brief(a.brief),
                    "write": list(a.owned),
                }]
            }
        if a.repo:
            spec["repo"] = a.repo
        if a.base:
            spec["base"] = a.base
        if a.integration_branch:
            spec["integration_branch"] = a.integration_branch
        if a.worktree_root is not None:
            spec["worktree_root"] = a.worktree_root
        if a.no_verify:
            spec["verify"] = False
        if "timeout" not in spec:
            spec["timeout"] = resolved_timeout
        return dag.submit_task(store, cfg, spec, project, root, tid=a.tid, force_dag=a.force_dag), 0
    if tc == "step":
        _guard_worker()
        timeout = None
        if a.timeout is not None:
            t = _timeout(a, cfg)
            timeout = None if t == 0 else t
        res = dag.step_task(store, cfg, a.tid, wait=a.wait, timeout=timeout, auto_retry=not a.no_auto_retry)
        return res, 1 if res["status"] == "failed" else (3 if res["status"] == "blocked" else 0)
    if tc == "run":
        _guard_worker()
        t = _timeout(a, cfg)
        res = dag.run_task(store, cfg, a.tid, timeout=(None if t == 0 else t), land=a.land,
                           auto_retry=not a.no_auto_retry, cleanup=a.cleanup)
        if res.get("timed_out"):
            return res, 124
        if res["status"] == "blocked":
            return res, 3
        if res["status"] == "failed":
            return res, 1
        return res, 0
    if tc == "status":
        _guard_worker()
        return dag.status_task(store, a.tid), 0
    if tc == "handoff":
        text = dag.build_handoff(store, a.tid, a.stream, stage=a.stage)
        return {"task_id": a.tid, "stream": a.stream, "stage": a.stage, "brief": text}, 0
    if tc == "attach":
        _guard_worker()
        vtext = _brief(a.verdict_file) if a.verdict_file else None
        res = dag.attach_stream(
            store, a.tid, a.stream, stage=a.stage, cwd=a.cwd, ref=a.ref,
            verdict=a.verdict, verdict_text=vtext, result_text=a.result_text, session_id=a.session_id,
        )
        stream_state = res["streams"][a.stream]["state"]
        return res, 3 if stream_state == "blocked" else (1 if stream_state in ("failed", "ownership_failed", "stale") else 0)
    if tc == "land":
        _guard_worker()
        cv_text = _brief(a.combined_verdict_file) if a.combined_verdict_file else None
        res = dag.land_task(
            store, cfg, a.tid, integration_branch=a.integration_branch,
            combined_verdict_text=cv_text, combined_verify=a.combined_verify, cleanup=a.cleanup,
        )
        return res, 1 if res["status"] == "failed" else (3 if res["status"] == "blocked" else 0)
    if tc == "resume":
        _guard_worker()
        timeout = None
        if a.run:
            t = _timeout(a, cfg)
            timeout = None if t == 0 else t
        res = dag.resume_task(store, cfg, a.tid, run=a.run, timeout=timeout)
        if res.get("timed_out"):
            return res, 124
        return res, 1 if res["status"] == "failed" else (3 if res["status"] == "blocked" else 0)
    if tc in ("retry", "strategy", "replan"):
        _guard_worker()
        brief_file = getattr(a, "brief", None)
        brief = _brief(brief_file) if brief_file else None
        res = dag.retry_task(store, a.tid, a.stream, a.evidence, brief=brief, action=tc)
        if tc == "retry" and a.stream == "integration":
            return res, 1 if res["status"] == "failed" else (3 if res["status"] == "blocked" else 0)
        return res, 0
    raise UsageError("unknown task command")


def _events(store, a, out):
    if not a.follow:
        for e in events.read_events(store.path(a.id, "events.jsonl"), a.after):
            out.write(json.dumps(e, separators=(",", ":")) + "\n")
        out.flush()
        return 0
    return notify.follow_events(store, a.id, a.after, out, reconcile_fn=supervisor.reconcile_one)


def main(argv=None, out=None):
    out = out or sys.stdout
    try:
        a = _parser().parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    try:
        payload, code = run(a, out)
    except (Blocked, recovery.RecoveryBlocked) as e:
        payload, code = {"status": "blocked", "reason": str(e)}, 3
    except RuntimeError as e:
        payload, code = {"status": "failed", "error": str(e)}, 1
    except (config.ConfigError, UsageError, ValueError, OSError) as e:
        payload, code = {"status": "error", "error": str(e)}, 2
    if payload is not None:
        out.write((payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)) + "\n")
        out.flush()
    return code
