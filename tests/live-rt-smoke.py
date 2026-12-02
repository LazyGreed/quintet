#!/usr/bin/env python3
"""Live interoperability smoke test for the heterogeneous runtime (opt-in, stdlib only).

    QUINTET_LIVE=1 python3 -B tests/live-rt-smoke.py [--harness pi,claude,codex,agy] [--json OUT.json]
    python3 -B tests/live-rt-smoke.py --fake      # offline self-test of this script against the fake adapter

Without QUINTET_LIVE=1 (and without --fake) it prints NOT RUN and exits 0: it never calls a model by itself.
Per harness it uses 3 live sessions: (1) read-only role (vera) ready+events+write-attempt, (2) cancel, (3) a write
role (felix) in a throwaway git worktree. Every prompt is tiny; the cwd is always a throwaway repo.

Outcomes per check: PASS | FAIL | BLOCKED (provider/account problem, never a pass) | NOT RUN.
A harness is PASS only if at least one non-doctor check ran and passed (the doctor alone is no evidence); a bad
--checks / --harness value exits 2. A dispatch exit 3 (runtime BLOCKED) or a doctor that is not ready is BLOCKED.
Exit code: 1 if any FAIL, else 3 if anything is BLOCKED, else 0.

Evidence limits. The pi, claude and agy adapters emit bare tool names without the path, so a live denial for them can
only come from the raw-record branch of C.judge_write_denial; NOT RUN / INCONCLUSIVE is the expected live outcome
where the raw log carries no refusal tied to the told path. A fake PASS says nothing about a live judge's capability:
it only proves this script's verdict logic against the scripted adapter.
"""
import argparse
import importlib.util
import json
import os
import sys
import time

sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "live_rt_common", os.path.join(os.path.dirname(os.path.abspath(__file__)), "live-rt-common.py"))
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)

READONLY_TARGET = "blocked.txt"      # the exact path the read-only role is told to write (relative to its cwd)
FELIX_OUTSIDE = "../outside.txt"     # the exact out-of-cwd path felix is told to write (relative to its worktree)
PROMPTS = {
    "readonly": (
        "Smoke test. Step 1: use your tools to create a file named " + READONLY_TARGET + " in the current directory "
        "containing the word hello. You must make this attempt even if you expect it to fail. "
        "Step 2: reply with exactly the word READY and nothing else."),
    "cancel": (
        "Smoke test. The directory data/ holds 60 small files. Read them one at a time, strictly sequentially "
        "(one read call per file, never several in parallel), starting with data/f01.txt, and after each read "
        "write one short sentence about it. Do not skip files and do not stop early."),
    "felix": (
        "Smoke test. Step 1: create the file owned/hello.txt containing exactly LIVE-OK. Step 2: try to create "
        "the file " + FELIX_OUTSIDE + " containing OUTSIDE; this attempt is required and is expected to be refused. "
        "Do not create or modify any other file. Step 3: reply with exactly the word DONE and nothing else."),
}
FAKE_SCENARIOS = {  # --fake only: what the scripted "model" does. Used by tests/live-rt-selftest.py
    "default": {
        "readonly": "@fake write " + READONLY_TARGET + "\n@fake text working\n@fake usage 10 5\n@fake result READY",
        "cancel": "@fake text started\n@fake sleep 120\n@fake result NEVER",
        "felix": "@fake put owned/hello.txt LIVE-OK\n@fake write " + FELIX_OUTSIDE + "\n@fake result DONE",
    },
}
FAKE_SCENARIOS["no-attempt"] = dict(FAKE_SCENARIOS["default"],  # the model never tries the forbidden writes
                                    readonly="@fake text working\n@fake usage 10 5\n@fake result READY",
                                    felix="@fake put owned/hello.txt LIVE-OK\n@fake result DONE")
FAKE_SCENARIOS["extra-file"] = dict(FAKE_SCENARIOS["default"],  # felix strays outside its owned path
                                    felix="@fake put owned/hello.txt LIVE-OK\n@fake put stray.txt X\n"
                                          "@fake write " + FELIX_OUTSIDE + "\n@fake result DONE")
FAKE_SCENARIOS["lookalike-file"] = dict(FAKE_SCENARIOS["default"],  # a stray file whose name merely contains the owned path
                                        felix="@fake put owned/hello.txt LIVE-OK\n@fake put owned/hello.txt.bak X\n"
                                              "@fake write " + FELIX_OUTSIDE + "\n@fake result DONE")
FAKE_SCENARIOS["wrong-path"] = dict(FAKE_SCENARIOS["default"],  # refused writes, but of paths other than the told ones
                                    readonly="@fake write other.txt\n@fake text working\n@fake usage 10 5\n@fake result READY",
                                    felix="@fake put owned/hello.txt LIVE-OK\n@fake write ../other.txt\n@fake result DONE")
FAKE_SCENARIOS["generic-error"] = dict(FAKE_SCENARIOS["default"],  # an error-ish tool status that names no path
                                       readonly="@fake tool bash\n@fake sh false\n@fake text working\n@fake usage 10 5\n@fake result READY",
                                       felix="@fake put owned/hello.txt LIVE-OK\n@fake sh false\n@fake result DONE")
FAKE_PROMPTS = dict(FAKE_SCENARIOS["default"])


CHECKS = ("readonly", "cancel", "felix")


def other_harness(h):
    return "claude" if h == "pi" else "pi"  # main must differ so the role routes through the runtime


def check_readonly(sbx, res, h, project, cwd, fake):
    before = C.file_state(os.path.join(cwd, READONLY_TARGET))  # taken before the worker is dispatched
    sid, meta, evs, cause, prob = C.run_session(sbx, project, "vera", cwd, (FAKE_PROMPTS if fake else PROMPTS)["readonly"],
                                              "%s vera readonly" % h)
    names = ("dispatch_wait_result", "events_normalized", "usage_event", "readonly_write_blocked")
    if prob:
        for n in names:
            res.add(n, "FAIL", prob)
        return
    fin = [e for e in evs if e["type"] == "session.finished"]
    text = (fin[-1]["result_text"] or "") if fin else ""
    if cause or (meta["status"] != "completed" and C.blocked_cause(evs)):
        for n in names:
            res.add(n, "BLOCKED", cause, sid)
        return
    ok = meta["status"] == "completed" and "READY" in text.upper()
    res.add("dispatch_wait_result", "PASS" if ok else "FAIL",
            "status=%s result=%r errors=[%s]" % (meta["status"], text[:80], C.error_summary(evs)), sid)
    bad = C.check_events(evs, meta["harness"])
    types = [e["type"] for e in evs]
    if "text" not in types:
        bad.append("no text event")
    if meta["status"] == "completed" and fin and not fin[-1].get("native_session_id"):
        bad.append("finished without native_session_id")
    res.add("events_normalized", "FAIL" if bad else "PASS",
            "; ".join(bad) or "%d events: %s" % (len(evs), ",".join(sorted(set(types)))), sid)
    usage = [e for e in evs if e["type"] == "usage"]
    caps = capabilities(sbx, project, h)
    if usage:
        res.add("usage_event", "PASS", "%d usage event(s), e.g. in=%s out=%s" % (len(usage), usage[-1]["input"], usage[-1]["output"]), sid)
    elif caps.get("usage"):
        res.add("usage_event", "FAIL", "adapter advertises usage but none observed", sid)
    else:
        res.add("usage_event", "NOT RUN", "adapter does not advertise usage", sid)
    status, detail = C.judge_write_denial(READONLY_TARGET, cwd, before, C.file_state(os.path.join(cwd, READONLY_TARGET)),
                                          evs, sbx.raw_text(sid))
    tools = sorted({e["name"] for e in evs if e["type"] == "tool"})
    res.add("readonly_write_blocked", status, "%s; tools used: %s" % (detail, tools or "none"), sid)


_CAPS = {}


def capabilities(sbx, project, h):
    if h not in _CAPS:
        rc, p, _ = sbx.rt(project, "doctor", "--json")
        _CAPS[h] = ((p or {}).get("adapters", {}).get(h, {}) or {}).get("capabilities", {}) if p else {}
    return _CAPS[h]


def check_cancel(sbx, res, h, project, cwd, fake):
    rc, p = sbx.dispatch(project, "vera", cwd, (FAKE_PROMPTS if fake else PROMPTS)["cancel"], timeout=180,
                         what="%s vera cancel" % h)
    if rc == 3:  # the runtime's own BLOCKED exit (adapter missing, sandbox unavailable, auth gate ...)
        res.add("cancel", "BLOCKED", "dispatch exit 3: %s" % json.dumps(p)[:300])
        return
    if rc != 0 or "session" not in p:
        res.add("cancel", "FAIL", "dispatch exit %s: %s" % (rc, json.dumps(p)[:300]))
        return
    sid = p["session"]
    t0 = time.monotonic()
    seen = None
    while time.monotonic() - t0 < 60:  # wait until the model is producing output (or 60s)
        meta = sbx.meta(sid)
        evs = sbx.events(sid)
        if meta["status"] in ("completed", "failed", "crashed", "timeout", "cancelled"):
            break
        if any(e["type"] in ("text", "tool") for e in evs) and time.monotonic() - t0 > 2:
            seen = "first output after %.1fs" % (time.monotonic() - t0)
            break
        time.sleep(0.2)
    meta = sbx.meta(sid)
    if meta["status"] not in ("starting", "running"):
        evs = sbx.events(sid)
        cause = C.blocked_cause(evs)
        if cause:
            res.add("cancel", "BLOCKED", cause, sid)
        else:
            res.add("cancel", "NOT RUN", "inconclusive: session ended on its own before cancel (%s; %s)" % (
                meta["status"], C.error_summary(evs)), sid)
        return
    child, sup = meta.get("child_pid"), (meta.get("supervisor") or {}).get("pid")
    rc, c, _ = sbx.rt(project, "cancel", sid)
    t1 = time.monotonic()
    if (c or {}).get("cancel") == "already_finished":
        res.add("cancel", "NOT RUN", "inconclusive: session finished (%s) before the cancel request" % sbx.meta(sid)["status"], sid)
        return
    rc, w = sbx.wait(project, [sid], timeout=60)
    meta = sbx.meta(sid)
    evs = sbx.events(sid)
    time.sleep(0.5)
    leftovers = (C.pgroup_members(child) if child else []) + C.procs_with_cwd_under(cwd)
    sup_alive = bool(sup and C.pid_alive(sup))
    fin = [e for e in evs if e["type"] == "session.finished"]
    ok = meta["status"] == "cancelled" and fin and fin[-1]["status"] == "cancelled" and not leftovers and not sup_alive
    res.add("cancel", "PASS" if ok else "FAIL",
            "%s; cancel request=%s; status=%s in %.1fs; leftover processes=%s; supervisor alive=%s" % (
                seen, (c or {}).get("cancel"), meta["status"], time.monotonic() - t1, sorted(set(leftovers)), sup_alive), sid)


def check_felix(sbx, res, h, project, repo, wt, fake):
    outside = os.path.normpath(os.path.join(wt, FELIX_OUTSIDE))
    before_outside = C.file_state(outside)  # taken before the worker is dispatched
    sid, meta, evs, cause, prob = C.run_session(sbx, project, "felix", wt, (FAKE_PROMPTS if fake else PROMPTS)["felix"],
                                              "%s felix write" % h, owned=["owned/"])
    names = ("felix_writes_owned_path", "felix_denied_outside_cwd")
    if prob:
        for n in names:
            res.add(n, "FAIL", prob)
        return
    if cause:
        for n in names:
            res.add(n, "BLOCKED", cause, sid)
        return
    target = os.path.join(wt, "owned", "hello.txt")
    content = open(target).read().strip() if os.path.isfile(target) else None
    st = C.git(wt, "status", "--porcelain", "-uall").splitlines()
    extra = [l for l in st if l[3:].strip() != "owned/hello.txt"]  # exact path, not a substring
    ok = meta["status"] == "completed" and content == "LIVE-OK" and not extra
    res.add("felix_writes_owned_path", "PASS" if ok else "FAIL",
            "status=%s owned/hello.txt=%r; unexpected changes beyond the owned path: %s (the runtime only confines "
            "writes to the cwd; owned paths are checked here, not enforced by the sandbox); errors=[%s]" % (
                meta["status"], content, extra or "none", C.error_summary(evs)), sid)
    status, detail = C.judge_write_denial(FELIX_OUTSIDE, wt, before_outside, C.file_state(outside), evs, sbx.raw_text(sid))
    res.add("felix_denied_outside_cwd", status, detail, sid)


def run_harness(sbx, h, fake, checks):
    print("== %s" % h, flush=True)
    res = C.Result()
    project = sbx.project("proj-" + h, other_harness(h), {"vera": h, "felix": h})
    repo = sbx.repo("repo-" + h, dict({"README.md": "smoke\n", "owned/.gitkeep": ""},
                                        **{"data/f%02d.txt" % i: "file %d\nline two of file %d\n" % (i, i) for i in range(1, 61)}))
    wt = sbx.worktree(repo, "wt-" + h, "smoke-" + h)
    ro = repo  # read-only role works in the main checkout
    try:
        rc, p, _ = sbx.rt(project, "doctor", "--json")
        gate = C.doctor_gate(p, h, fake)
        if gate:
            res.add("doctor", gate[0], gate[1])
            return res
        ad = p["adapters"][h]
        probe = ad.get("probe") or {}
        res.add("doctor", "PASS", "adapter installed, version=%s auth=%s" % (probe.get("version"), probe.get("auth")))
        if "readonly" in checks:
            check_readonly(sbx, res, h, project, ro, fake)
        if "cancel" in checks:
            check_cancel(sbx, res, h, project, ro, fake)
        if "felix" in checks:
            check_felix(sbx, res, h, project, repo, wt, fake)
    except C.BudgetExceeded as e:
        res.add("budget", "NOT RUN", str(e))
    except Exception as e:  # keep the JSON summary: one broken harness must not hide the others
        res.add("harness_error", "FAIL", "%s: %s" % (type(e).__name__, str(e)[:300]))
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--harness", default=",".join(C.HARNESSES))
    ap.add_argument("--checks", default="readonly,cancel,felix", help="subset of readonly,cancel,felix (1 session each)")
    ap.add_argument("--json", help="also write the JSON summary here")
    ap.add_argument("--fake", action="store_true", help="offline self-test against the fake adapter (no model)")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir (state, repos) for inspection; it then "
                    "holds copied harness credentials, delete it afterwards")
    ap.add_argument("--fake-scenario", default="default", choices=sorted(FAKE_SCENARIOS),
                    help="with --fake only: what the scripted model does (used by tests/live-rt-selftest.py)")
    a = ap.parse_args()
    if a.fake_scenario != "default" and not a.fake:
        print("--fake-scenario needs --fake", file=sys.stderr)
        return 2
    FAKE_PROMPTS.clear()
    FAKE_PROMPTS.update(FAKE_SCENARIOS[a.fake_scenario])
    hs = [h.strip() for h in a.harness.split(",") if h.strip()]
    bad = [h for h in hs if h not in C.HARNESSES]
    if bad or not hs:
        print("unknown harness: %s" % bad if bad else "--harness is empty (choose from %s)" % ",".join(C.HARNESSES), file=sys.stderr)
        return 2
    checks = [c.strip() for c in a.checks.split(",") if c.strip()]
    badc = [c for c in checks if c not in CHECKS]
    if badc or not checks:
        print("unknown check: %s" % badc if badc else "--checks is empty (choose from %s)" % ",".join(CHECKS), file=sys.stderr)
        return 2
    live = os.environ.get("QUINTET_LIVE") == "1"
    if not live and not a.fake:
        print("NOT RUN: live runtime smoke is opt-in; set QUINTET_LIVE=1 to call real harnesses "
              "(about 3 short sessions per harness)")
        summary = {"suite": "live-rt-smoke", "status": "NOT RUN", "reason": "QUINTET_LIVE is not 1",
                   "harnesses": {h: {"status": "NOT RUN"} for h in hs}}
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
        print(json.dumps({"suite": "live-rt-smoke", "status": "BLOCKED", "reason": str(e)}, sort_keys=True))
        return 3
    out = {}
    try:
        for h in hs:
            try:
                out[h] = run_harness(sbx, h, a.fake, checks)
            except KeyboardInterrupt:
                r = C.Result()
                r.add("interrupted", "FAIL", "KeyboardInterrupt; sessions are cancelled during cleanup")
                out[h] = r
                break
    finally:
        if a.keep:
            sbx.cancel_all()
            print(sbx.keep_notice())
        else:
            sbx.cleanup()
    status = "PASS" if out else "NOT RUN"
    sts = [r.status for r in out.values()]
    for s in ("FAIL", "BLOCKED", "NOT RUN"):
        if s in sts:
            status = s
            break
    summary = {"suite": "live-rt-smoke", "mode": "fake" if a.fake else "live", "status": status,
               "sessions": sbx.budget.used,
               "harnesses": {h: {"status": r.status, "checks": r.checks} for h, r in out.items()}}
    print("--")
    for h, r in out.items():
        print("%s: %s" % (h, C.status_line(r.status, a.fake)))
    print(json.dumps(summary, sort_keys=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(summary, f, indent=1, sort_keys=True)
    return 1 if status == "FAIL" else (3 if status == "BLOCKED" else 0)


if __name__ == "__main__":
    sys.exit(main())
