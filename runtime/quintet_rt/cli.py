"""quintet-rt command line. JSON on stdout (doctor: text unless --json).

Exit codes: 0 ok, 1 session failed, 2 usage/config error, 3 BLOCKED (policy/capability; doctor: sandbox
unavailable, or not dispatch_ready with --strict), 124 timeout.
"""
import argparse
import json
import os
import platform
import sys
import time

from . import adapters, config, events, policy, state, supervisor
from .policy import Blocked

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class UsageError(Exception):
    pass


def _parser():
    p = argparse.ArgumentParser(prog="quintet-rt", description="Quintet heterogeneous runtime")
    p.add_argument("--project", help="project dir (default: current dir)")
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
        s.add_argument("--timeout", type=float, default=3600)
    w = sub.add_parser("wait"); w.add_argument("ids", nargs="+"); w.add_argument("--timeout", type=float)
    g = w.add_mutually_exclusive_group(); g.add_argument("--any", action="store_true"); g.add_argument("--all", action="store_true")
    st = sub.add_parser("status"); st.add_argument("ids", nargs="*")
    ev = sub.add_parser("events"); ev.add_argument("id"); ev.add_argument("--follow", action="store_true")
    ev.add_argument("--after", type=int, default=0)
    for name in ("result", "cancel"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("reconcile")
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


def _timeout(a):
    """--timeout must be a positive, finite number of seconds (0 or negative used to mean 'no timeout' or expire
    instantly; neither is a deliberate request)."""
    t = a.timeout
    if t is None or not (t > 0) or t == float("inf"):
        raise UsageError("--timeout must be a positive number of seconds, got %r" % (t,))
    return t


def _plan(cfg, role, cwd, root):
    b = cfg["agents"][role] if cfg else None
    access = config.ACCESS[role]
    out = {"role": role, "access": access, "route": config.route(cfg, role), "git_policy": policy.GIT_POLICY}
    if out["route"] == "native":
        out["note"] = "same harness as main with no model/effort/account override: use the host's native subagent"
        return out
    adapter = adapters.get(b["harness"])
    from .adapters.base import RunSpec
    spec = RunSpec(role=role, access=access, cwd=cwd, prompt="", model=b["model"], effort=b["effort"],
                   scratch_home=policy.SCRATCH)
    argv, aenv = adapter.argv_env(spec)
    cred = adapter.credential_spec()
    bw = policy.find_bwrap()
    out.update(binding=b, argv=list(argv), prompt_delivery="adapter protocol (stdin); never argv",
               env_keys=sorted(policy.clean_env(cred, aenv)),
               effort_supported=(b["effort"] is None or b["effort"] in adapter.harness_effort_map()),
               sandbox_argv=None)
    if bw:
        private = {"refs": "<private-refs-copy>", "logs": "<private-logs-copy>"} if access == "write" else None
        try:
            out["sandbox_argv"] = policy.sandbox_argv(
                access, cwd, bw, root, "<scratch-home>", policy.git_dirs(cwd),
                policy.exposure(argv, adapter.readonly_paths(), policy.masked_dirs(),
                                policy.clean_env(cred, aenv).get("PATH")), private=private,
                accounts=config.account_dirs(cfg))
        except Blocked as e:  # a plan explains the refusal instead of failing
            out["blocked"] = str(e)
    return out


def _doctor(project, cfg, srcs, cfg_error):
    chk = policy.check()
    ad, matrix = {}, []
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
            h = cfg["agents"][role]["harness"]
            row = {"role": role, "harness": h, "route": config.route(cfg, role)}
            if ad[h].get("installed"):
                row.update(policy.restrictions(config.ACCESS[role], adapters.get(h), chk["ok"]))
            matrix.append(row)
    problems = [] if chk["ok"] else ["sandbox: %s" % chk["reason"]]
    if cfg_error:
        problems.append("config: %s" % cfg_error)
    for role in (config.ROLES if cfg else ()):
        h = cfg["agents"][role]["harness"]
        if config.route(cfg, role) == "native":
            continue  # served by the host's native subagent: no adapter involved
        a = ad[h]
        probe = a.get("probe") if isinstance(a.get("probe"), dict) else {}
        if not a.get("installed"):
            problems.append("%s: adapter %s missing (%s)" % (role, h, a.get("reason")))
        elif a.get("probe_error"):
            problems.append("%s: adapter %s probe failed (%s)" % (role, h, a["probe_error"]))
        elif probe.get("usable") is False:
            problems.append("%s: adapter %s not usable (%s%s)" % (
                role, h, probe.get("class") or "unknown", ": " + str(probe["reason"]) if probe.get("reason") else ""))
    return {"platform": platform.platform(), "python": platform.python_version(), "sandbox": chk,
            "config": {"sources": srcs, "error": cfg_error, "effective": cfg}, "adapters": ad, "matrix": matrix,
            "dispatch_ready": not problems, "not_ready": problems,
            "warnings": ["TEST MODE: QUINTET_RT_TESTING and QUINTET_RT_FAKE_ADAPTER are set; every harness is the "
                         "scripted fake, NOT a real model. Never use this for real work."]
            if adapters.fake_enabled() else [],
            "in_worker": policy.guard_marker() is not None}


def _doctor_text(r):
    L = ["WARNING: " + w for w in r["warnings"]]
    L += ["sandbox: %s%s" % ("ok" if r["sandbox"]["ok"] else "BLOCKED", "" if r["sandbox"]["ok"] else " - " + r["sandbox"]["reason"]),
         "config: %s" % (r["config"]["error"] or ", ".join(r["config"]["sources"]) or "none (native-only)")]
    for h, a in r["adapters"].items():
        L.append("adapter %s: %s" % (h, "installed, probe=%s" % json.dumps(a.get("probe")) if a["installed"] else a["reason"]))
    for m in r["matrix"]:
        L.append("%s/%s [%s] tool=%s fs=%s net=%s" % (m["role"], m["harness"], m["route"], m.get("tool_restriction"),
                                                       m.get("filesystem_restriction"), m.get("network_restriction")))
    L += ["not ready: " + p for p in r["not_ready"]]
    L.append("dispatch_ready: %s" % r["dispatch_ready"])
    return "\n".join(L)


def _guard_worker():
    """Mutating commands (dispatch, resume, cancel, reconcile) are refused inside a worker. Any non-empty value of a
    marker counts, including "0"; the markers are set by policy.clean_env for every sandboxed worker."""
    marker = policy.guard_marker()
    if marker:
        raise Blocked("recursion guard: %s is set; workers must not dispatch, resume or cancel workers" % marker)


def _launch(a, store, cfg, role, cwd, prompt, **kw):
    if config.route(cfg, role) == "native":
        raise UsageError("role %s routes native (same harness as main, no overrides); use the host's native subagent" % role)
    config.guard_cwd(os.path.realpath(a.project or os.getcwd()), cwd, config.ACCESS[role])
    meta = supervisor.start_session(store, role, cfg["agents"][role], cwd, prompt, timeout=_timeout(a),
                                    accounts=config.account_dirs(cfg), **kw)
    return {"session": meta["id"], "status": meta["status"], "role": role, "harness": meta["harness"],
            "route": "runtime"}


def run(a, out):
    """Returns (payload, exit_code)."""
    project = os.path.realpath(a.project or os.getcwd())
    root = os.path.realpath(a.quintet_root or ROOT_DEFAULT)
    if a.cmd == "doctor":
        try:
            cfg, srcs = config.load(project)
            err = None
        except config.ConfigError as e:
            cfg, srcs, err = None, [], str(e)
        r = _doctor(project, cfg, srcs, err)
        ok = r["dispatch_ready"] if a.strict else r["sandbox"]["ok"]
        return (r if a.json else _doctor_text(r)), 0 if ok else 3  # 3 = BLOCKED, like dispatch
    cfg, _ = config.load(project)
    if a.cmd == "plan":
        return _plan(cfg, a.role, _cwd(a.cwd or os.getcwd()), state.state_dir(project)), 0
    store = state.Store(state.state_dir(project))
    if a.cmd == "dispatch":
        _guard_worker()
        _timeout(a)
        cwd = _cwd(a.cwd)
        prompt = compose_prompt(root, a.role, config.ACCESS[a.role], a.stream, a.owned, _brief(a.brief))
        return _launch(a, store, cfg, a.role, cwd, prompt, stream=a.stream, owned=a.owned), 0
    if a.cmd == "resume":
        _guard_worker()
        _timeout(a)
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
        prompt = compose_prompt(root, old["role"], old["access"], old["stream"], old["owned_paths"], _brief(a.brief))
        res = _launch(a, store, cfg, old["role"], old["cwd"], prompt, stream=old["stream"],
                      owned=old["owned_paths"], resume_of=a.id, resume_id=old["native_session_id"])
        return res, 0
    if a.cmd == "wait":
        done, pending = supervisor.wait(store, a.ids, a.any, a.timeout)
        sessions = [_summary(store, s) for s in a.ids]
        bad = [s for s in sessions if s["id"] in done and s["status"] != "completed"]
        met = (not pending) or (a.any and done)
        return {"done": done, "pending": pending, "timed_out": not met, "sessions": sessions}, \
            124 if not met else (1 if bad else 0)
    if a.cmd == "status":
        supervisor.reconcile(store)
        return {"sessions": [_summary(store, s) for s in (a.ids or store.ids())]}, 0
    if a.cmd == "events":
        return None, _events(store, a, out)
    if a.cmd == "result":
        supervisor.reconcile_one(store, a.id)
        m = store.read(a.id)
        if m["status"] not in events.TERMINAL:
            raise UsageError("session %s is not finished (status %s)" % (a.id, m["status"]))
        evs = events.read_events(store.path(a.id, "events.jsonl"))
        fin = [e for e in evs if e["type"] == "session.finished"][-1]
        return {"id": a.id, "status": m["status"], "result_text": fin["result_text"],
                "native_session_id": fin["native_session_id"],
                "errors": [e for e in evs if e["type"] == "error"],
                "usage": [e for e in evs if e["type"] == "usage"]}, 0 if m["status"] == "completed" else 1
    if a.cmd == "cancel":
        _guard_worker()
        return {"id": a.id, "cancel": supervisor.cancel(store, a.id)}, 0
    if a.cmd == "reconcile":
        _guard_worker()
        return {"crashed": supervisor.reconcile(store)}, 0
    raise UsageError("unknown command")


def _events(store, a, out):
    seq = a.after
    while True:
        for e in events.read_events(store.path(a.id, "events.jsonl"), seq):
            out.write(json.dumps(e, separators=(",", ":")) + "\n")
            seq = e["seq"]
        out.flush()
        if not a.follow:
            return 0
        supervisor.reconcile_one(store, a.id)
        if store.read(a.id)["status"] in events.TERMINAL:
            if not events.read_events(store.path(a.id, "events.jsonl"), seq):
                return 0
            continue
        time.sleep(0.1)


def main(argv=None, out=None):
    out = out or sys.stdout
    try:
        a = _parser().parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    try:
        payload, code = run(a, out)
    except Blocked as e:
        payload, code = {"status": "blocked", "reason": str(e)}, 3
    except (config.ConfigError, UsageError, ValueError, OSError) as e:
        payload, code = {"status": "error", "error": str(e)}, 2
    if payload is not None:
        out.write((payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)) + "\n")
        out.flush()
    return code
