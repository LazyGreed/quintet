#!/usr/bin/env python3
"""Offline self-test of the live test scripts' verdict logic (no model is called; fake adapter only).

    python3 -B tests/live-rt-selftest.py

Proves that the live checks cannot PASS on absence of evidence: a fake run where the scripted model never attempts
the forbidden writes must give NOT RUN (not PASS) for readonly_write_blocked and felix_denied_outside_cwd; a stray
file in the Felix worktree must FAIL felix_writes_owned_path; the default scenario passes. Also unit-checks the
temp-root rule (never under /tmp, which the sandbox masks with a tmpfs) and the tool-name heuristic.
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
    print("selftest: %s" % ("FAIL (%s)" % ", ".join(FAILS) if FAILS else "PASS"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
