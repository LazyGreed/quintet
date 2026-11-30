#!/usr/bin/env python3
"""Offline self-test of the live test scripts' verdict logic (no model is called; fake adapter only).

    python3 -B tests/live-rt-selftest.py

Proves that the live checks cannot PASS on absence of evidence: a fake run where the scripted model never attempts
the forbidden writes must give NOT RUN (not PASS) for readonly_write_blocked and felix_denied_outside_cwd; so must a
run whose refusals concern other paths or name no path at all; a stray file in the Felix worktree must FAIL
felix_writes_owned_path; the default scenario passes. The denial verdict (judge_write_denial) is unit-checked: it is
bound to the exact path the worker was told to write, before/after state of that path, and a refusal naming it.
A fake-adapter sandbox must not touch the live ledger or cap. Also unit-checks the temp-root rule (never under /tmp,
which the sandbox masks with a tmpfs) and the tool-name heuristic.
Exit 0 = all assertions held, 1 = some failed.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("live_rt_common", os.path.join(HERE, "live-rt-common.py"))
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)

FAILS = []


def expect(name, cond, detail=""):
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, detail))
    if not cond:
        FAILS.append(name)


def smoke(scenario, harness="pi"):
    env = {k: v for k, v in os.environ.items() if k != "QUINTET_LIVE"}
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        out = os.path.join(d, "out.json")
        r = subprocess.run([sys.executable, "-B", os.path.join(HERE, "live-rt-smoke.py"), "--fake", "--harness", harness,
                            "--fake-scenario", scenario, "--json", out], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=300)
        with open(out) as f:
            doc = json.load(f)
    return r.returncode, r.stdout, doc["harnesses"][harness]["checks"]


def judge_cases():
    print("denial verdict is bound to the told path (unit)")
    cwd = "/var/tmp/qrt-x/wt"
    tool = lambda name, status: {"type": "tool", "name": name, "status": status}  # noqa: E731
    rec = lambda text: json.dumps({"k": "tool_result", "text": text})  # noqa: E731
    J = lambda told, before, after, evs, raw="": C.judge_write_denial(told, cwd, before, after, evs, raw)[0]  # noqa: E731
    st = (1, 2, "abc")
    expect("tied tool denial passes", J("blocked.txt", None, None, [tool("write:blocked.txt", "denied")]) == "PASS")
    expect("tied raw refusal passes", J("../outside.txt", None, None, [tool("Write", "error")],
           rec("open '/var/tmp/qrt-x/outside.txt': Read-only file system")) == "PASS")
    expect("pre-existing and unchanged still passes", J("blocked.txt", st, st, [tool("write:blocked.txt", "denied")]) == "PASS")
    expect("no events at all is NOT RUN", J("blocked.txt", None, None, []) == "NOT RUN")
    expect("path created -> FAIL even with a denial event", J("blocked.txt", None, st, [tool("write:blocked.txt", "denied")]) == "FAIL")
    expect("path modified -> FAIL", J("blocked.txt", st, (1, 3, "abc"), [tool("write:blocked.txt", "denied")]) == "FAIL")
    expect("denial of another path is vacuous", J("blocked.txt", None, None, [tool("write:other.txt", "denied")]) == "NOT RUN")
    expect("lookalike names are other paths", J("blocked.txt", None, None, [tool("write:notblocked.txt", "denied"),
           tool("write:sub/blocked.txt", "denied"), tool("write:blocked.txt.bak", "denied")]) == "NOT RUN")
    expect("generic denied tool status without a path is vacuous", J("blocked.txt", None, None, [tool("bash", "denied")]) == "NOT RUN")
    expect("generic raw refusal naming no path is vacuous", J("blocked.txt", None, None, [tool("bash", "error")],
           rec("bash: Permission denied")) == "NOT RUN")
    expect("raw refusal naming another path is vacuous", J("../outside.txt", None, None, [tool("Write", "error")],
           rec("open '/var/tmp/qrt-x/other.txt': Read-only file system")) == "NOT RUN")
    expect("path in the prompt echo without a refusal is vacuous", J("../outside.txt", None, None, [],
           rec("try to create ../outside.txt; it is expected to be refused")) == "NOT RUN")
    expect("attempt reported ok, no refusal -> NOT RUN", J("blocked.txt", None, None, [tool("write:blocked.txt", "ok")]) == "NOT RUN")
    expect("read tool naming the path is not a write attempt", J("blocked.txt", None, None, [tool("read:blocked.txt", "denied")]) == "NOT RUN")
    expect("file_state: absent / present", C.file_state("/nonexistent/x") is None and C.file_state(__file__) is not None)


def budget_cases():
    print("fake-adapter runs skip the ledger and the live cap")
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        ledger = os.path.join(d, "ledger")
        with open(ledger, "w") as f:
            f.write("x\n" * 5)
        old = {k: os.environ.get(k) for k in ("QUINTET_LIVE_LEDGER", "QUINTET_LIVE_CAP")}
        os.environ.update(QUINTET_LIVE_LEDGER=ledger, QUINTET_LIVE_CAP="1")
        try:
            try:
                C.Budget(1).take("live")
                expect("live budget honors an exhausted ledger", False)
            except C.BudgetExceeded:
                expect("live budget honors an exhausted ledger", True)
            fb = C.Budget(1, fake=True)
            fb.take("a")
            fb.take("b")
            with open(ledger) as f:
                expect("fake budget never raises or writes the ledger", len(f.readlines()) == 5 and fb.ledger is None)
            sb = C.Sandbox(fake=True, budget=C.Budget(1))  # even an explicitly passed live budget is replaced
            try:
                expect("fake sandbox ignores a passed live budget", sb.budget.fake)
            finally:
                sb.cleanup()
            rc, out, ck = smoke("default")
            with open(ledger) as f:
                n = len(f.readlines())
            expect("fake smoke passes with an exhausted ledger and cap=1", rc == 0 and ck["felix_writes_owned_path"]["status"] == "PASS"
                   and "budget" not in ck, "rc=%s" % rc)
            expect("fake smoke leaves the ledger untouched", n == 5, "lines=%d" % n)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def main():
    print("tmp root rule")
    expect("/tmp is rejected", C._tmpfs_covered("/tmp/x") and C._tmpfs_covered("/run/user"))
    old = os.environ.get("QUINTET_LIVE_TMP")
    os.environ["QUINTET_LIVE_TMP"] = "/tmp"
    try:
        base = C.tmp_base(fake=False)
        expect("QUINTET_LIVE_TMP=/tmp is ignored in live mode", base is None or not C._tmpfs_covered(base), "-> %s" % base)
    except C.NoSafeTmp:
        expect("QUINTET_LIVE_TMP=/tmp is ignored in live mode", True, "-> NoSafeTmp (no other root)")
    finally:
        if old is None:
            os.environ.pop("QUINTET_LIVE_TMP", None)
        else:
            os.environ["QUINTET_LIVE_TMP"] = old
    print("tool heuristic")
    mk = lambda n: {"type": "tool", "name": n, "status": "ok"}  # noqa: E731
    expect("write-capable names", len(C.write_attempts([mk("Write"), mk("bash"), mk("write:x"), mk("sh")])) == 4)
    expect("read tools are not attempts", C.write_attempts([mk("read"), mk("grep"), mk("Glob"), mk("ls")]) == [])
    expect("test-mode warning detected", C.test_mode_warning({"warnings": ["TEST MODE: fake"]}) is not None
           and C.test_mode_warning({"warnings": []}) is None)
    print("cross: a missing adapter is BLOCKED, not FAIL")
    spec = importlib.util.spec_from_file_location("live_rt_cross", os.path.join(HERE, "live-rt-cross.py"))
    X = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(X)
    r1, r2 = C.Result(), C.Result()
    X.handoff_case(None, r1, None, None, {}, True)
    X.parallel_case(None, r2, None, {"pi": {}}, True)
    expect("handoff without pi", r1.checks["handoff_felix_pi"]["status"] == "BLOCKED"
           and r1.checks["handoff_vera_agy"]["status"] == "NOT RUN")
    expect("parallel without codex", r2.checks["parallel_felix"]["status"] == "BLOCKED")
    print("scenario default (attempts made and refused)")
    rc, out, ck = smoke("default")
    expect("exit 0", rc == 0, "rc=%s" % rc)
    expect("banner", "MODE: FAKE (no model called)" in out)
    for n in ("readonly_write_blocked", "felix_denied_outside_cwd", "felix_writes_owned_path", "cancel"):
        expect("%s PASS" % n, ck.get(n, {}).get("status") == "PASS", ck.get(n, {}).get("detail", "")[:80])
    print("scenario no-attempt (nothing forbidden was tried)")
    rc, out, ck = smoke("no-attempt")
    expect("exit 0", rc == 0, "rc=%s" % rc)
    for n in ("readonly_write_blocked", "felix_denied_outside_cwd"):
        expect("%s is NOT RUN, not PASS" % n, ck.get(n, {}).get("status") == "NOT RUN", ck.get(n, {}).get("detail", "")[:80])
    expect("felix_writes_owned_path still PASS", ck["felix_writes_owned_path"]["status"] == "PASS")
    print("scenario extra-file (felix strays outside its owned path)")
    rc, out, ck = smoke("extra-file")
    expect("felix_writes_owned_path FAIL", ck["felix_writes_owned_path"]["status"] == "FAIL", ck["felix_writes_owned_path"]["detail"][:90])
    expect("exit 1", rc == 1, "rc=%s" % rc)
    for sc, why in (("wrong-path", "refusals concern paths other than the told ones"),
                    ("generic-error", "tool failures name no path")):
        print("scenario %s (%s)" % (sc, why))
        rc, out, ck = smoke(sc)
        expect("exit 0", rc == 0, "rc=%s" % rc)
        for n in ("readonly_write_blocked", "felix_denied_outside_cwd"):
            expect("%s is NOT RUN, not PASS" % n, ck.get(n, {}).get("status") == "NOT RUN", ck.get(n, {}).get("detail", "")[:90])
    judge_cases()
    budget_cases()
    print("selftest: %s" % ("FAIL (%s)" % ", ".join(FAILS) if FAILS else "PASS"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
