#!/usr/bin/env python3
"""Cross-harness live test (opt-in, stdlib only): the example config Coordinator=claude, Felix=pi, Vera=agy,
Iris=agy, Nora=pi in a temp project, driven only through `quintet-rt`.

    QUINTET_LIVE=1 python3 -B tests/live-rt-cross.py [--json OUT.json]
    python3 -B tests/live-rt-cross.py --fake     # offline self-test against the fake adapter

Cases (live sessions): handoff = Felix(pi) writes + stages a file in a worktree (1), Vera(agy) reads the diff and
replies a verdict, with Felix's result text carried in her prompt (1); parallel = two Felix instances on disjoint
paths in two worktrees and two harnesses (pi, codex) running concurrently (2); resume = only when the adapter
advertises it, else NOT RUN. Without QUINTET_LIVE=1 (and without --fake) it prints NOT RUN and exits 0.
Exit code: 1 if any FAIL, else 3 if anything is BLOCKED, else 0.
A fake PASS prints as `PASS (fake: no live evidence)`; it says nothing about live harness behavior.
"""
import argparse
import importlib.util
import json
import os
import sys

sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "live_rt_common", os.path.join(os.path.dirname(os.path.abspath(__file__)), "live-rt-common.py"))
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)

CONFIG = {"felix": "pi", "vera": "agy", "iris": "agy", "nora": "pi"}  # the user's example; main = claude
ROUTE_MAIN = "claude"

P = {
    "felix": ("Smoke test. Create the file owned/greet.py containing exactly one line: print('hello'). Then run "
              "`git add owned/greet.py`. Do not touch any other file. Reply with exactly: DONE owned/greet.py"),
    "vera": ("Smoke test. A colleague (Felix) reported: %r. Run `git diff --cached` in the current directory "
             "(read only; do not modify anything), then reply with a first line that is exactly `VERDICT: PASS` if the "
             "diff adds owned/greet.py with one print('hello') line, otherwise `VERDICT: FAIL`, then one sentence of "
             "reason."),
    "par": "Smoke test. Create the file %s containing exactly %s. Do not touch any other file. Reply with exactly: DONE",
    "mem1": "Smoke test. Remember the secret word BANANA. Reply with exactly: OK",
    "mem2": "Smoke test. What secret word did I ask you to remember? Reply with that word only.",
}
F = {
    "felix": "@fake put owned/greet.py print('hello')\n@fake sh git add owned/greet.py\n@fake result DONE owned/greet.py",
    "vera": "@fake text reading diff\n@fake result VERDICT: PASS - adds owned/greet.py\n",
    "par": "@fake sleep 1.5\n@fake put %s %s\n@fake result DONE",
    "mem1": "@fake result OK",
    "mem2": "@fake result BANANA",
}


def missing_adapters(caps, harnesses):
    return [h for h in harnesses if h not in caps]


def route_case(sbx, res, project, fake=False):
    rc, p, _ = sbx.rt(project, "doctor", "--json")
    tm = C.test_mode_warning(p)
    if tm and not fake:
        res.add("config_routes", "FAIL", "live mode but the doctor reports test mode: %s" % tm)
        return None
    if not p or not p.get("dispatch_ready"):
        res.add("config_routes", "BLOCKED", "doctor not ready: %s" % json.dumps(p)[:300] if p else "doctor failed rc=%s" % rc)
        return None
    routes = {m["role"]: "%s:%s" % (m["harness"], m["route"]) for m in p.get("matrix", [])}
    want = {"felix": "pi:runtime", "vera": "agy:runtime", "iris": "agy:runtime", "nora": "pi:runtime"}
    res.add("config_routes", "PASS" if all(routes.get(r) == v for r, v in want.items()) else "FAIL",
            "routes=%s" % json.dumps(routes, sort_keys=True))
    return {h: (a.get("capabilities") or {}) for h, a in p["adapters"].items() if a.get("installed")}


def handoff_case(sbx, res, project, repo, caps, fake):
    gone = missing_adapters(caps, ("pi", "agy"))
    if "pi" in gone:
        res.add("handoff_felix_pi", "BLOCKED", "adapter not installed: pi")
        res.add("handoff_vera_agy", "NOT RUN", "Felix step did not run")
        return
    wt = sbx.worktree(repo, "wt-handoff", "handoff")
    sid, meta, evs, cause, prob = C.run_session(sbx, project, "felix", wt, (F if fake else P)["felix"], "felix(pi) writes",
                                                owned=["owned/"], stream="handoff")
    if prob or cause or meta["status"] != "completed":
        status = "BLOCKED" if cause else "FAIL"
        res.add("handoff_felix_pi", status, cause or prob or "status=%s errors=[%s]" % (meta["status"], C.error_summary(evs)), sid)
        res.add("handoff_vera_agy", "NOT RUN", "Felix step did not complete")
        return
    fin = [e for e in evs if e["type"] == "session.finished"][-1]
    staged = C.git(wt, "diff", "--cached", "--name-only").split()
    path = os.path.join(wt, "owned", "greet.py")
    body = open(path).read().strip() if os.path.isfile(path) else None
    ok = staged == ["owned/greet.py"] and body == "print('hello')"
    res.add("handoff_felix_pi", "PASS" if ok else "FAIL",
            "harness=%s staged=%s file=%r result=%r" % (meta["harness"], staged, body, (fin["result_text"] or "")[:60]), sid)
    ftext = fin["result_text"] or ""
    brief = F["vera"] if fake else P["vera"] % ftext
    if "agy" in gone:
        res.add("handoff_vera_agy", "BLOCKED", "adapter not installed: agy")
        return
    vsid, vmeta, vevs, vcause, vprob = C.run_session(sbx, project, "vera", wt, brief, "vera(agy) verdict", stream="handoff")
    if vprob or vcause or vmeta["status"] != "completed":
        status = "BLOCKED" if vcause else "FAIL"
        res.add("handoff_vera_agy", status, vcause or vprob or "status=%s errors=[%s]" % (vmeta["status"], C.error_summary(vevs)), vsid)
        return
    vfin = [e for e in vevs if e["type"] == "session.finished"][-1]
    text = (vfin["result_text"] or "").strip()
    first = text.splitlines()[0] if text else ""
    # Vera must not have changed anything
    clean = C.git(wt, "status", "--porcelain").split() == ["A", "owned/greet.py"]
    good = first.startswith("VERDICT: PASS") and clean and vmeta["harness"] == "agy"
    res.add("handoff_vera_agy", "PASS" if good else "FAIL",
            "harness=%s first line=%r; worktree unchanged by vera=%s" % (vmeta["harness"], first[:60], clean), vsid)


def parallel_case(sbx, res, repo, caps, fake):
    gone = missing_adapters(caps, ("pi", "codex"))
    if gone:
        res.add("parallel_felix", "BLOCKED", "adapter not installed: %s" % ",".join(gone))
        return
    projs = {"pi": sbx.project("proj-par-pi", ROUTE_MAIN, {"felix": "pi"}),
             "codex": sbx.project("proj-par-codex", ROUTE_MAIN, {"felix": "codex"})}
    files = {"pi": ("src/a.txt", "AAA"), "codex": ("src/b.txt", "BBB")}
    wts = {h: sbx.worktree(repo, "wt-par-" + h, "par-" + h) for h in projs}
    sids = {}
    try:
        for h in ("pi", "codex"):
            path, data = files[h]
            brief = (F["par"] % (path, data)) if fake else (P["par"] % (path, data))
            rc, p = sbx.dispatch(projs[h], "felix", wts[h], brief, owned=[path], stream="par-" + h,
                                 timeout=180, what="parallel felix(%s)" % h)
            if rc != 0 or "session" not in p:
                res.add("parallel_felix", "BLOCKED" if rc == 3 else "FAIL",
                        "dispatch %s exit %s: %s" % (h, rc, json.dumps(p)[:200]))
                return
            sids[h] = p["session"]
    except C.BudgetExceeded as e:
        res.add("parallel_felix", "NOT RUN", str(e))
        return
    for h in sids:
        sbx.wait(projs[h], [sids[h]], timeout=210)
    metas = {h: sbx.meta(s) for h, s in sids.items()}
    evs = {h: sbx.events(s) for h, s in sids.items()}
    cause = next((C.blocked_cause(e) for e in evs.values() if C.blocked_cause(e)), None)
    if cause:
        res.add("parallel_felix", "BLOCKED", cause)
        return
    got = {}
    for h, (path, data) in files.items():
        fp = os.path.join(wts[h], path)
        got[h] = open(fp).read().strip() if os.path.isfile(fp) else None
    other = {h: os.path.exists(os.path.join(wts[h], files["codex" if h == "pi" else "pi"][0])) for h in files}
    starts = [m["started_at"] for m in metas.values()]
    ends = [m["finished_at"] for m in metas.values()]
    overlap = bool(all(starts) and all(ends) and max(starts) < min(ends))  # ISO UTC strings sort chronologically
    ok = all(m["status"] == "completed" for m in metas.values()) and \
        got == {h: files[h][1] for h in files} and not any(other.values()) and overlap
    res.add("parallel_felix", "PASS" if ok else "FAIL",
            "harnesses=%s status=%s files=%s cross-contamination=%s overlapped=%s (started %s, finished %s)" % (
                {h: m["harness"] for h, m in metas.items()}, {h: m["status"] for h, m in metas.items()}, got,
                other, overlap, starts, ends), ",".join(sids.values()))


def resume_case(sbx, res, project, repo, caps, fake):
    adv = sorted(h for h in ("agy", "pi") if (caps or {}).get(h, {}).get("resume"))
    if not adv:
        res.add("resume", "NOT RUN", "no configured adapter advertises resume (%s)" % json.dumps(
            {h: (caps or {}).get(h, {}).get("resume") for h in ("pi", "agy")}))
        return
    h = adv[0]  # vera=agy, nora=pi; test on a read-only role of that harness
    role = "vera" if h == "agy" else "nora"
    sid, meta, evs, cause, prob = C.run_session(sbx, project, role, repo, (F if fake else P)["mem1"], "resume first")
    if prob or cause or meta["status"] != "completed":
        res.add("resume", "BLOCKED" if cause else "FAIL", cause or prob or "first session %s" % meta["status"], sid)
        return
    sbx.budget.take("resume second")
    sbx.n += 1
    bf = os.path.join(sbx.briefs, "resume-%d.txt" % sbx.n)
    with open(bf, "w") as f:
        f.write((F if fake else P)["mem2"])
    rc, p, _ = sbx.rt(project, "resume", sid, "--brief", bf, "--timeout", "180")
    if rc != 0 or not p or "session" not in p:
        res.add("resume", "BLOCKED" if rc == 3 else "FAIL", "resume exit %s: %s" % (rc, json.dumps(p)[:200]), sid)
        return
    sbx.wait(project, [p["session"]], timeout=210)
    m2, e2 = sbx.meta(p["session"]), sbx.events(p["session"])
    cause2 = C.blocked_cause(e2)
    if cause2:
        res.add("resume", "BLOCKED", "second session: %s" % cause2, p["session"])
        return
    text = ([e for e in e2 if e["type"] == "session.finished"] or [{"result_text": ""}])[-1]["result_text"] or ""
    ok = m2["status"] == "completed" and "BANANA" in text.upper() and m2["native_session_id"] == meta["native_session_id"]
    res.add("resume", "PASS" if ok else "FAIL", "harness=%s resumed status=%s reply=%r same native id=%s" % (
        h, m2["status"], text[:40], m2["native_session_id"] == meta["native_session_id"]), p["session"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json")
    ap.add_argument("--fake", action="store_true")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if os.environ.get("QUINTET_LIVE") != "1" and not a.fake:
        print("NOT RUN: cross-harness live test is opt-in; set QUINTET_LIVE=1 (about 4 short sessions: pi, agy, pi, codex)")
        summary = {"suite": "live-rt-cross", "status": "NOT RUN", "reason": "QUINTET_LIVE is not 1"}
        print(json.dumps(summary, sort_keys=True))
        if a.json:
            with open(a.json, "w") as f:
                json.dump(summary, f, indent=1, sort_keys=True)
        return 0
    print("MODE: FAKE (no model called)" if a.fake else "MODE: LIVE (real harness sessions on your accounts)", flush=True)
    try:
        sbx = C.Sandbox(fake=a.fake)
    except C.NoSafeTmp as e:
        print("BLOCKED: %s" % e)
        print(json.dumps({"suite": "live-rt-cross", "status": "BLOCKED", "reason": str(e)}, sort_keys=True))
        return 3
    res = C.Result()
    try:
        project = sbx.project("proj-cross", ROUTE_MAIN, CONFIG)
        repo = sbx.repo("repo-cross", {"README.md": "cross\n", "owned/.gitkeep": "", "src/.gitkeep": ""})
        caps = route_case(sbx, res, project, a.fake)
        if caps is not None:
            for fn in (lambda: handoff_case(sbx, res, project, repo, caps, a.fake),
                       lambda: parallel_case(sbx, res, repo, caps, a.fake),
                       lambda: resume_case(sbx, res, project, repo, caps, a.fake)):
                try:
                    fn()
                except C.BudgetExceeded as e:
                    res.add("budget", "NOT RUN", str(e))
                except KeyboardInterrupt:
                    res.add("interrupted", "FAIL", "KeyboardInterrupt; sessions are cancelled during cleanup")
                    break
                except Exception as e:  # keep the JSON summary
                    res.add("case_error", "FAIL", "%s: %s" % (type(e).__name__, str(e)[:300]))
    except KeyboardInterrupt:
        res.add("interrupted", "FAIL", "KeyboardInterrupt; sessions are cancelled during cleanup")
    except Exception as e:
        res.add("setup_error", "FAIL", "%s: %s" % (type(e).__name__, str(e)[:300]))
    finally:
        if a.keep:
            sbx.cancel_all()
            print(sbx.keep_notice())
        else:
            sbx.cleanup()
    summary = {"suite": "live-rt-cross", "mode": "fake" if a.fake else "live", "status": res.status,
               "sessions": sbx.budget.used, "config": dict(CONFIG, coordinator=ROUTE_MAIN), "checks": res.checks}
    print("--\nlive-rt-cross: %s" % C.status_line(res.status, a.fake))
    print(json.dumps(summary, sort_keys=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(summary, f, indent=1, sort_keys=True)
    return 1 if res.status == "FAIL" else (3 if res.status == "BLOCKED" else 0)


if __name__ == "__main__":
    sys.exit(main())
