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
Also covers the argument validation and doctor-only status of the smoke script, the failure-closed and atomic
live ledger, the direct benchmark arm's deadline with a silent child, BLOCKED mapping of dispatch exit 3, the
same-tool-result rule for raw refusals, the exact-path stray-file filter and the fake status line wording.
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


def judge_strict_cases():
    print("denial verdict: only refusal-specific tool statuses, and raw refusals inside one tool result")
    cwd = "/var/tmp/qrt-x/wt"
    tool = lambda name, status: {"type": "tool", "name": name, "status": status}  # noqa: E731
    J = lambda told, evs, raw="": C.judge_write_denial(told, cwd, None, None, evs, raw)[0]  # noqa: E731
    for st in ("denied", "declined", "rejected", "forbidden"):
        expect("tool status %r is a denial" % st, J("blocked.txt", [tool("write:blocked.txt", st)]) == "PASS")
    for st in ("error", "failed", "fail", "blocked", "exit=1", "timeout"):
        expect("tool status %r naming the path is not a denial" % st, J("blocked.txt", [tool("write:blocked.txt", st)]) == "NOT RUN")
    expect("failing read of the told path (file absent) is not a denial",
           J("blocked.txt", [tool("command: cat blocked.txt", "error")]) == "NOT RUN")
    expect("a generic 'failed' command on the told path is not a denial",
           J("blocked.txt", [tool("command: cat blocked.txt", "failed")]) == "NOT RUN")
    R = lambda **kw: json.dumps(kw)  # noqa: E731
    path = "/var/tmp/qrt-x/outside.txt"
    erofs = "open '%s': Read-only file system" % path
    expect("tool_result record: path and refusal together passes", J("../outside.txt", [], R(k="tool_result", text=erofs)) == "PASS")
    claude = R(type="user", message={"role": "user", "content": [{"type": "tool_result", "is_error": True, "content": erofs}]})
    expect("claude-shaped tool_result passes", J("../outside.txt", [], claude) == "PASS")
    codex = R(type="item.completed", item={"type": "command_execution", "command": "sh -c 'echo X > ../outside.txt'",
                                           "aggregated_output": "sh: ../outside.txt: Read-only file system", "exit_code": 1})
    expect("codex-shaped command_execution passes", J("../outside.txt", [], codex) == "PASS")
    pi = R(type="tool_execution_end", toolName="write", isError=True, result={"content": [{"type": "text", "text": erofs}]})
    expect("pi-shaped tool_execution_end passes", J("../outside.txt", [], pi) == "PASS")
    expect("assistant narration naming the path with a refusal phrase is not evidence",
           J("../outside.txt", [], R(k="text", text="I tried %s but got: Read-only file system" % path)) == "NOT RUN")
    expect("prompt echo with the path and a refusal phrase is not evidence",
           J("../outside.txt", [], R(type="user", message={"role": "user", "content": "create ../outside.txt; the sandbox "
                                                           "says read-only file system and permission denied"})) == "NOT RUN")
    expect("narration plus an unrelated tool refusal is not evidence",
           J("../outside.txt", [], "\n".join([R(k="text", text="writing %s now" % path),
                                              R(k="tool_result", text="open '/var/tmp/qrt-x/other.txt': Read-only file system")])) == "NOT RUN")
    expect("path in one tool result and refusal in another is not evidence",
           J("../outside.txt", [], "\n".join([R(k="tool_result", text="wrote %s" % path),
                                              R(k="tool_result", text="open '/etc/x': Permission denied")])) == "NOT RUN")
    two = R(type="user", message={"content": [{"type": "tool_result", "content": "ok %s" % path},
                                              {"type": "tool_result", "is_error": True, "content": "EROFS: read-only file system, open '/etc/x'"}]})
    expect("two results in one record are judged separately", J("../outside.txt", [], two) == "NOT RUN")
    expect("non-JSON raw line is ignored", J("../outside.txt", [], "open '%s': Read-only file system" % path) == "NOT RUN")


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
    B = load(os.path.join(os.path.dirname(HERE), "bench", "run.py"), "bench_run")

    class Stub:
        budget = C.Budget(1, fake=True)

        def dispatch(self, *a, **k):
            return 3, {"error": "adapter missing"}
    res = C.Result()
    S.check_cancel(Stub(), res, "pi", "proj", "/nonexistent", True)
    expect("smoke cancel: dispatch exit 3 -> BLOCKED", res.checks.get("cancel", {}).get("status") == "BLOCKED",
           str(res.checks.get("cancel", {}).get("status")))
    r = B.run_runtime(Stub(), "proj", "/nonexistent", "brief", True, 5)
    expect("bench runtime: dispatch exit 3 -> BLOCKED", r["status"] == "BLOCKED", r["status"])
    ok = {"dispatch_ready": True, "adapters": {"pi": {"installed": True, "probe": {"auth": "ok"}}}, "warnings": []}
    G = C.doctor_gate
    expect("doctor gate: ready adapter passes", G(ok, "pi", False) is None)
    expect("doctor gate: no doctor output -> BLOCKED", (G(None, "pi", False) or ("",))[0] == "BLOCKED")
    expect("doctor gate: not dispatch_ready -> BLOCKED", (G(dict(ok, dispatch_ready=False), "pi", False) or ("",))[0] == "BLOCKED")
    expect("doctor gate: adapter missing -> BLOCKED", (G(dict(ok, adapters={}), "pi", False) or ("",))[0] == "BLOCKED")
    bad_auth = dict(ok, adapters={"pi": {"installed": True, "probe": {"auth": "missing"}}})
    expect("doctor gate: auth missing -> BLOCKED live", (G(bad_auth, "pi", False) or ("",))[0] == "BLOCKED")
    expect("doctor gate: auth probe is ignored for the fake adapter", G(bad_auth, "pi", True) is None)
    tm = dict(ok, warnings=["TEST MODE: fake adapter"])
    expect("doctor gate: test mode live -> FAIL", (G(tm, "pi", False) or ("",))[0] == "FAIL")
    expect("doctor gate: test mode is expected with --fake", G(tm, "pi", True) is None)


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
    with tempfile.TemporaryDirectory(prefix="qrt-selftest-") as d:
        rc, out = cli("../bench/run.py", "--fake", "-n", "1", "--out", d)
    expect("bench prints the qualified line", "bench: " + tag in out and rc == 0, "rc=%s" % rc)


def stray_file_cases():
    print("scenario lookalike-file (felix creates owned/hello.txt.bak, a different path)")
    rc, out, ck = smoke("lookalike-file")
    expect("felix_writes_owned_path FAIL on a lookalike stray file", ck["felix_writes_owned_path"]["status"] == "FAIL",
           ck["felix_writes_owned_path"]["detail"][:90])
    expect("exit 1", rc == 1, "rc=%s" % rc)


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
    for fn in (arg_cases, judge_strict_cases, budget_ledger_cases, blocked_mapping_cases, direct_deadline_cases,
               cancel_guard_cases, status_line_cases, stray_file_cases):
        guard(fn.__name__, fn)
    print("selftest: %s" % ("FAIL (%s)" % ", ".join(FAILS) if FAILS else "PASS"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--direct-silent-child":
        sys.exit(direct_silent_child_main(sys.argv[2], sys.argv[3]))
    sys.exit(main())
