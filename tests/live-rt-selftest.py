#!/usr/bin/env python3
"""Offline self-test of the live test scripts' verdict logic (no model is called; fake adapter only).

    python3 -B tests/live-rt-selftest.py

Checks the fake smoke and cross-harness flows, argument validation, doctor readiness, cancellation cleanup,
worktree output, and the live-session budget without spending live quota. Set QUINTET_BENCH_TESTS=1 to add the
offline benchmark smoke and direct-arm deadline checks.
Exit 0 = all assertions held, 1 = some failed.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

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


def guard(name, fn):
    """Run one new case; an exception (e.g. a helper that does not exist yet) is a failed expectation, not a crash."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        expect(name, False, "raised %s: %s" % (type(e).__name__, str(e)[:100]))


def load(fname, modname):
    spec = importlib.util.spec_from_file_location(modname, fname)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def cli(script, *args, env_drop=("QUINTET_LIVE",), env_add=None, timeout=300):
    env = {k: v for k, v in os.environ.items() if k not in env_drop}
    env.update(env_add or {})
    r = subprocess.run([sys.executable, "-B", os.path.join(HERE, script)] + list(args), env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
    return r.returncode, r.stdout


def arg_cases():
    print("smoke validates --checks and --harness (exit 2) and cannot PASS on a doctor alone")
    for label, args in (("unknown check name", ["--checks", "readonly,bogus"]), ("empty checks", ["--checks", ""]),
                        ("only commas in checks", ["--checks", ",,"]), ("empty harness list", ["--harness", ""]),
                        ("only commas in harness", ["--harness", ","]), ("unknown harness", ["--harness", "pi,nope"])):
        rc, out = cli("live-rt-smoke.py", *args)
        expect("%s -> exit 2" % label, rc == 2, "rc=%s %s" % (rc, out.strip()[:60]))
    rc, out = cli("live-rt-smoke.py", "--checks", "bogus", "--fake")
    expect("unknown check name with --fake -> exit 2", rc == 2, "rc=%s" % rc)
    r = C.Result()
    r.add("doctor", "PASS", "ok")
    expect("doctor alone is NOT RUN", r.status == "NOT RUN", r.status)
    r.add("cancel", "PASS", "ok")
    expect("doctor plus a passing check is PASS", r.status == "PASS", r.status)
    r2 = C.Result()
    r2.add("doctor", "PASS", "ok")
    r2.add("cancel", "NOT RUN", "inconclusive")
    expect("doctor plus a NOT RUN check stays NOT RUN", r2.status == "NOT RUN", r2.status)
    expect("empty result is NOT RUN", C.Result().status == "NOT RUN")


def budget_ledger_cases():
    print("live ledger: fails closed, atomic, shared by default")
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        old = {k: os.environ.get(k) for k in ("QUINTET_LIVE_LEDGER", "QUINTET_LIVE_CAP", "XDG_STATE_HOME", "HOME")}
        try:
            os.environ["QUINTET_LIVE_LEDGER"] = os.path.join(d, "isdir")
            os.mkdir(os.environ["QUINTET_LIVE_LEDGER"])  # reading it raises IsADirectoryError, not FileNotFoundError
            try:
                C.Budget(5).take("x")
                expect("unreadable ledger fails closed", False, "no exception")
            except C.BudgetExceeded:
                expect("unreadable ledger fails closed", True)
            except OSError as e:
                expect("unreadable ledger fails closed", False, "raw OSError %s" % type(e).__name__)
            ledger = os.path.join(d, "ledger")
            os.environ["QUINTET_LIVE_LEDGER"] = ledger
            b = C.Budget(2)
            b.take("a")
            expect("a missing ledger file is an empty ledger", os.path.isfile(ledger))
            # a held flock must block take(): the check and the append are one critical section
            import fcntl
            done = []
            fd = os.open(ledger, os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX)
            t = threading.Thread(target=lambda: (C.Budget(2).take("b"), done.append(1)))
            t.start()
            time.sleep(0.5)
            blocked = not done
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            t.join(10)
            with open(ledger) as f:
                n = len(f.readlines())
            expect("take() waits for the ledger lock", blocked and done and n == 2, "blocked=%s done=%s lines=%d" % (blocked, done, n))
            results = []

            def grab(i):
                try:
                    C.Budget(6).take("t%d" % i)
                    results.append(1)
                except C.BudgetExceeded:
                    results.append(0)
            ths = [threading.Thread(target=grab, args=(i,)) for i in range(12)]
            [t.start() for t in ths]
            [t.join(20) for t in ths]
            with open(ledger) as f:
                n = len(f.readlines())
            expect("concurrent takers never exceed the cap", n == 6 and sum(results) == 4, "lines=%d granted=%d" % (n, sum(results)))
            os.environ.pop("QUINTET_LIVE_LEDGER")
            os.environ["XDG_STATE_HOME"] = os.path.join(d, "xdg-state")
            os.environ["HOME"] = os.path.join(d, "home")
            b1, b2 = C.Budget(2), C.Budget(2)
            b1.take("a")
            b2.take("b")
            try:
                C.Budget(2).take("c")
                expect("default ledger is shared across scripts", False, "third take was allowed")
            except C.BudgetExceeded:
                expect("default ledger is shared across scripts", b1.ledger == b2.ledger and bool(b1.ledger)
                       and os.path.isfile(b1.ledger), "ledger=%s" % b1.ledger)
            expect("fake budget still ignores the default ledger", C.Budget(2, fake=True).ledger is None)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def blocked_mapping_cases():
    print("dispatch exit 3 and a doctor that is not ready are BLOCKED, never FAIL")
    S = load(os.path.join(HERE, "live-rt-smoke.py"), "live_rt_smoke")
    stub = mock.Mock()
    stub.dispatch.return_value = 3, {"error": "adapter missing"}
    res = C.Result()
    S.check_cancel(stub, res, "pi", "proj", "/nonexistent", "fixture brief")
    expect("smoke cancel: dispatch exit 3 -> BLOCKED", res.checks["cancel"]["status"] == "BLOCKED")
    probe = {"binary": "/bin/true", "auth": "missing", "usable": False, "class": "auth"}
    ready = {"dispatch_ready": True, "not_ready": [], "warnings": [],
             "adapters": {"pi": {"installed": True, "probe": probe}}}
    gate = C.doctor_gate
    expect("doctor gate: advisory auth hint permits dispatch", gate(ready, "pi", False) is None)
    legacy = dict(ready, sandbox={"ok": True})
    expect("doctor gate: accepts an older ready report", gate(legacy, "pi", False) is None)
    expect("doctor gate: no doctor output -> BLOCKED", (gate(None, "pi", False) or ("",))[0] == "BLOCKED")
    blocked = gate(dict(ready, dispatch_ready=False, not_ready=["vera: adapter pi binary missing"]), "pi", False)
    expect("doctor gate: reports readiness reason", bool(blocked and blocked[0] == "BLOCKED" and "binary missing" in blocked[1]))
    expect("doctor gate: adapter missing -> BLOCKED", (gate(ready, "agy", False) or ("",))[0] == "BLOCKED")
    expect("doctor gate: fake mode without a test-mode warning -> FAIL", (gate(ready, "pi", True) or ("",))[0] == "FAIL")
    test_mode = dict(ready, warnings=["TEST MODE: fake adapter"])
    expect("doctor gate: test mode live -> FAIL", (gate(test_mode, "pi", False) or ("",))[0] == "FAIL")
    expect("doctor gate: test mode is expected with --fake", gate(test_mode, "pi", True) is None)


def direct_deadline_cases():
    print("bench direct arm: the deadline holds for a silent child, which dies with its process group")
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        pidfile = os.path.join(d, "grandchild.pid")
        child = ("import subprocess, sys, time\n"
                 "p = subprocess.Popen(['sleep', '120'])\n"
                 "open(sys.argv[1], 'w').write(str(p.pid))\n"
                 "time.sleep(120)\n")
        t0 = time.monotonic()
        try:
            r = subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "--direct-silent-child", pidfile, child],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=40)
            took, out, rc = time.monotonic() - t0, r.stdout, r.returncode
        except subprocess.TimeoutExpired as e:
            took, out, rc = time.monotonic() - t0, "hung: the deadline was not enforced", -1
            try:  # the harness leaked its children: reap the grandchild we know about
                os.kill(int(open(pidfile).read()), 9)
            except (OSError, ValueError):
                pass
        try:
            doc = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            doc = {}
        expect("silent child: returns near the deadline", rc == 0 and took < 25, "rc=%s took=%.1fs %s" % (rc, took, out.strip()[-80:]))
        expect("silent child: run is FAIL with a deadline detail", doc.get("status") == "FAIL" and "deadline" in str(doc.get("detail")),
               str(doc)[:100])
        gp = int(open(pidfile).read()) if os.path.isfile(pidfile) else 0
        time.sleep(0.3)
        expect("silent child: grandchild killed with the group", bool(gp) and not C.pid_alive(gp), "pid=%s" % gp)


def direct_silent_child_main(pidfile, child_src):
    """Subprocess mode of this file: run bench's direct arm against a child that never writes (prints the result JSON)."""
    B = load(os.path.join(os.path.dirname(HERE), "bench", "run.py"), "bench_run")

    class Stub:
        budget = C.Budget(1, fake=True)
    r = B._run_direct(Stub(), "/", [sys.executable, "-B", "-c", child_src, pidfile], dict(os.environ), [], True, 3)
    print(json.dumps({"status": r["status"], "detail": r["detail"]}))
    return 0


def cancel_state_cases():
    print("cancel_all tolerates disappearing or unreadable session state")
    sb = C.Sandbox(fake=True)
    try:
        os.makedirs(sb.sdir("session"))
        active = {"id": "session", "status": "running"}
        for missing in (FileNotFoundError(), PermissionError(), ValueError(), None):
            with mock.patch.object(sb, "meta", side_effect=[active, missing]), mock.patch.object(sb, "rt") as rt, \
                    mock.patch.object(C.os, "kill") as kill, mock.patch.object(C.os, "killpg") as killpg:
                sb.cancel_all()
                expect("cancel attempted and no fallback signal after %s" % type(missing).__name__,
                       rt.call_args_list == [mock.call(sb.root, "cancel", "session", timeout=30)]
                       and not kill.called and not killpg.called)
    finally:
        sb.cleanup()


def cancel_guard_cases():
    print("cancel_all only signals process groups it can attribute to a live supervisor")
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
            "print(p.pid, flush=True)\n"
            "time.sleep(60)\n")
    sup = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, universal_newlines=True,
                           start_new_session=True)
    try:
        cpid = int(sup.stdout.readline())
        tok = C.proc_token(sup.pid)
        m = {"child_pid": cpid, "supervisor": {"pid": sup.pid, "token": tok}}
        expect("live supervisor and its own child group: allowed", C.owns_session(m) is True)
        expect("wrong supervisor token (recycled pid): refused",
               C.owns_session(dict(m, supervisor={"pid": sup.pid, "token": "0"})) is False)
        expect("child that is not the supervisor's child: refused", C.owns_session(dict(m, child_pid=os.getpid())) is False)
        expect("no supervisor recorded: refused", C.owns_session({"child_pid": cpid, "supervisor": None}) is False)
        expect("dead supervisor: refused", C.owns_session(dict(m, supervisor={"pid": 2 ** 22 + 7, "token": tok})) is False)
    finally:
        for pid in (sup.pid,):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        sup.wait()
        try:
            os.killpg(cpid, 9)
        except (OSError, NameError):
            pass


def status_line_cases():
    print("fake-mode final status lines say there is no live evidence")
    tag = "PASS (fake: no live evidence)"
    expect("status_line: fake PASS is qualified", C.status_line("PASS", True) == tag)
    expect("status_line: fake FAIL is not softened", C.status_line("FAIL", True) == "FAIL")
    expect("status_line: live PASS is plain", C.status_line("PASS", False) == "PASS")
    rc, out, ck = smoke("default")
    expect("smoke prints the qualified line", "pi: " + tag in out, out.strip().splitlines()[-2][:80])
    rc, out = cli("live-rt-cross.py", "--fake")
    expect("cross prints the qualified line", "live-rt-cross: " + tag in out and rc == 0, "rc=%s" % rc)


def bench_cases():
    bench = load(os.path.join(os.path.dirname(HERE), "bench", "run.py"), "bench_run")
    stub = mock.Mock()
    stub.dispatch.return_value = 3, {"error": "adapter missing"}
    r = bench.run_runtime(stub, "proj", "/nonexistent", "brief", True, 5)
    expect("bench runtime: dispatch exit 3 -> BLOCKED", r["status"] == "BLOCKED", r["status"])
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        rc, out = cli("../bench/run.py", "--fake", "-n", "1", "--out", d)
    expect("bench prints the qualified line", "bench: PASS (fake: no live evidence)" in out and rc == 0, "rc=%s" % rc)


def stray_file_cases():
    print("scenario lookalike-file (felix creates owned/hello.txt.bak, a different path)")
    rc, out, ck = smoke("lookalike-file")
    expect("felix_writes_owned_path FAIL on a lookalike stray file", ck["felix_writes_owned_path"]["status"] == "FAIL",
           ck["felix_writes_owned_path"]["detail"][:90])
    expect("exit 1", rc == 1, "rc=%s" % rc)


def environment_cases():
    print("temporary state and native or fake subprocess environments")
    overrides = {"QUINTET_LIVE_TMP": tempfile.gettempdir(), "QUINTET_STATE_DIR": "/parent/state",
                 "QUINTET_WORKER": "1", "QUINTET_SESSION_DIR": "/parent/session", "CODEX_HOME": "/native/codex",
                 "GIT_DIR": "/parent/repo/.git", "FAKE_API_KEY": "fixture-key", **C.FAKE_ENV}
    with mock.patch.dict(os.environ, overrides):
        for fake in (False, True):
            sb = C.Sandbox(fake=fake)
            try:
                env = sb.env()
                expect("temp root honored (fake=%s)" % fake,
                       os.path.dirname(sb.root) == os.path.realpath(overrides["QUINTET_LIVE_TMP"]))
                expect("state and config are isolated (fake=%s)" % fake,
                       env["QUINTET_STATE_DIR"] == sb.state and env["XDG_CONFIG_HOME"] == sb.xdg)
                expect("parent worker markers and Git directory are excluded (fake=%s)" % fake,
                       not {"QUINTET_WORKER", "QUINTET_SESSION_DIR", "GIT_DIR"}.intersection(env))
                if fake:
                    expect("fake uses temporary home and explicit adapter flags",
                           env["HOME"] == env["QUINTET_FAKE_HOME"] == sb.fake_home
                           and all(env.get(k) == v for k, v in C.FAKE_ENV.items()))
                    expect("fake excludes host harness config and credentials",
                           "CODEX_HOME" not in env and "FAKE_API_KEY" not in env)
                else:
                    expect("live keeps native config and clears fake flags",
                           env["CODEX_HOME"] == overrides["CODEX_HOME"] and not C.FAKE_ENV.keys() & env.keys())
            finally:
                sb.cleanup()


def main():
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
    print("scenario default (scripted adapter)")
    rc, out, ck = smoke("default")
    expect("exit 0", rc == 0, "rc=%s" % rc)
    expect("banner", "MODE: FAKE (no model called)" in out)
    for n in ("dispatch_wait_result", "events_normalized", "usage_event", "felix_writes_owned_path", "cancel"):
        expect("%s PASS" % n, ck.get(n, {}).get("status") == "PASS", ck.get(n, {}).get("detail", "")[:80])
    print("scenario extra-file (felix strays outside its owned path)")
    rc, out, ck = smoke("extra-file")
    expect("felix_writes_owned_path FAIL", ck["felix_writes_owned_path"]["status"] == "FAIL", ck["felix_writes_owned_path"]["detail"][:90])
    expect("exit 1", rc == 1, "rc=%s" % rc)
    budget_cases()
    for fn in (arg_cases, budget_ledger_cases, blocked_mapping_cases, cancel_state_cases, cancel_guard_cases,
               environment_cases, status_line_cases, stray_file_cases):
        guard(fn.__name__, fn)
    if os.environ.get("QUINTET_BENCH_TESTS") == "1":
        for fn in (bench_cases, direct_deadline_cases):
            guard(fn.__name__, fn)
    print("selftest: %s" % ("FAIL (%s)" % ", ".join(FAILS) if FAILS else "PASS"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    if os.environ.get("QUINTET_BENCH_TESTS") == "1" and len(sys.argv) == 4 and sys.argv[1] == "--direct-silent-child":
        sys.exit(direct_silent_child_main(sys.argv[2], sys.argv[3]))
    sys.exit(main())
