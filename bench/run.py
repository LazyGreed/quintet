#!/usr/bin/env python3
"""Runtime-vs-direct benchmark for one harness (stdlib only, Python 3.8+).

    python3 -B bench/run.py --fake                      # offline, scripted fake adapter, no model, safe for CI
    QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]       # live: pi, 2*N real (tiny) sessions on the user's account

For each of N repeats it runs the same tiny read-only prompt twice, alternating to spread drift:
  runtime  `quintet-rt dispatch vera` (bwrap sandbox, scratch home, supervisor, normalized events), and
  direct   the harness started by hand with the same flags the adapter uses (no sandbox, no supervisor).
Measured per run (all by this script, nothing is estimated):
  latency_s       wall time from just before the dispatch/spawn to the observed terminal state
  sup_cpu_s       supervisor process CPU (utime+stime), runtime only; sup_rss_mb its peak RSS
  tree_cpu_s      sampled CPU of every process below the supervisor (runtime: bwrap + harness) or of the harness tree
                  including the harness itself (direct); tree_cpu_exact_s is the exact wait4 CPU of the direct run
  tree_rss_mb     peak summed RSS of that tree (shared pages are counted once per process, so it is an upper bound)
  cli_cpu_s       CPU of the `quintet-rt dispatch` process itself (RUSAGE_CHILDREN delta), runtime only
  events          normalized events (runtime) / raw protocol lines (direct); raw_lines is the runtime's raw log
  tokens          input+output from usage events / message usage; None when the harness reported none
  interventions   errors, retries, extension dialogs and any run that did not complete cleanly
CPU and RSS come from /proc sampled every ~50 ms, so each is a lower bound for CPU of short-lived processes (a
process that exits between samples keeps its last sampled value) and tiny runs are noisy. N=3 cannot separate
model-latency variance from runtime overhead; the table reports mean/min/max and does not assert significance.
The direct arm runs with the runtime's env allowlist and a temp HOME / harness config dir holding only the copied
credential file, but it is NOT sandboxed (the runtime arm is). The first pair is a cold start unless --warmup K.
Results go to bench/results/ (git-ignored). Without QUINTET_LIVE=1 and without --fake it prints NOT RUN, exit 0.
Exit code: 1 on FAIL, 3 on BLOCKED (auth/rate limit/quota/unavailable, a doctor that is not ready, dispatch exit 3),
else 0. The live run is gated on the doctor exactly like tests/live-rt-smoke.py. A fake PASS prints as
`PASS (fake: no live evidence)`. The direct arm enforces --timeout even when the harness is silent (it runs in its own
session and the whole process group is killed at the deadline).
"""
import argparse
import importlib.util
import json
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import queue
import signal
import threading
import time
import uuid

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("live_rt_common", os.path.join(os.path.dirname(HERE), "tests", "live-rt-common.py"))
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)
sys.path.insert(0, os.path.join(C.ROOT, "runtime"))

TICK = os.sysconf("SC_CLK_TCK")
PAGE = resource.getpagesize()
TERMINAL = ("completed", "failed", "cancelled", "timeout", "crashed")
LIVE_BRIEF = "Benchmark. Reply with exactly: READY"
FAKE_BRIEF = "@fake text hello\n@fake usage 120 7\n@fake sleep 0.6\n@fake text done\n@fake result READY"


# ---- /proc sampling --------------------------------------------------------------------------------------
def read_proc():
    """{pid: (ppid, cpu_ticks, rss_pages)} for every live process."""
    out = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name) as f:
                data = f.read()
            rest = data[data.rindex(")") + 2:].split()
            out[int(name)] = (int(rest[1]), int(rest[11]) + int(rest[12]), int(rest[21]))
        except (OSError, ValueError, IndexError):
            continue
    return out


def descendants(table, root):
    kids = {}
    for pid, (ppid, _, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out, todo = [], list(kids.get(root, []))
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


class Sampler(threading.Thread):
    """Samples `root` (self) and everything below it. Per pid the max CPU seen is kept, so exited processes still count."""

    def __init__(self, root, period=0.05):
        threading.Thread.__init__(self)
        self.daemon = True
        self.root, self.period, self.stop_ev = root, period, threading.Event()
        self.self_cpu = self.self_rss = self.tree_rss = 0
        self.tree_cpu = {}

    def run(self):
        while True:
            table = read_proc()
            if self.root in table:
                _, cpu, rss = table[self.root]
                self.self_cpu, self.self_rss = max(self.self_cpu, cpu), max(self.self_rss, rss)
            kids = descendants(table, self.root)
            for p in kids:
                self.tree_cpu[p] = max(self.tree_cpu.get(p, 0), table[p][1])
            self.tree_rss = max(self.tree_rss, sum(table[p][2] for p in kids))
            if self.stop_ev.is_set():
                return
            time.sleep(self.period)

    def finish(self):
        self.stop_ev.set()
        self.join(5)
        return {"self_cpu_s": self.self_cpu / float(TICK), "self_rss_mb": self.self_rss * PAGE / 1048576.0,
                "tree_cpu_s": sum(self.tree_cpu.values()) / float(TICK), "tree_rss_mb": self.tree_rss * PAGE / 1048576.0}


def rusage_children():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


# ---- one run each way ------------------------------------------------------------------------------------
def tokens_of(evs):
    u = [e for e in evs if e.get("type") == "usage"]
    return sum((e.get("input") or 0) + (e.get("output") or 0) for e in u) if u else None


def run_runtime(sbx, project, cwd, brief, fake, timeout):
    t0 = time.monotonic()
    c0 = rusage_children()
    rc, p = sbx.dispatch(project, "vera", cwd, brief, timeout=timeout, what="bench runtime")
    cli_cpu = rusage_children() - c0
    if rc == 3:  # the runtime's own BLOCKED exit (adapter missing, sandbox unavailable, auth gate ...)
        return {"mode": "runtime", "status": "BLOCKED", "detail": "dispatch exit 3: %s" % json.dumps(p)[:300]}
    if rc != 0 or "session" not in p:
        return {"mode": "runtime", "status": "FAIL", "detail": "dispatch exit %s: %s" % (rc, json.dumps(p)[:300])}
    sid = p["session"]
    sampler, meta = None, None
    try:
        while time.monotonic() - t0 < timeout + 30:
            meta = sbx.meta(sid)
            sup = (meta.get("supervisor") or {}).get("pid")
            if sampler is None and sup and meta["status"] not in TERMINAL:
                sampler = Sampler(sup)
                sampler.start()
            if meta["status"] in TERMINAL:
                break
            time.sleep(0.05)
    finally:
        s = sampler.finish() if sampler else {"self_cpu_s": None, "self_rss_mb": None, "tree_cpu_s": None, "tree_rss_mb": None}
    latency = time.monotonic() - t0
    meta, evs = sbx.meta(sid), sbx.events(sid)
    raw = sbx.raw_text(sid)
    cause = C.blocked_cause(evs)
    clean = meta["status"] == "completed" and not any(e["type"] == "error" for e in evs)
    return {"mode": "runtime", "session": sid, "status": "BLOCKED" if cause else ("PASS" if meta["status"] == "completed" else "FAIL"),
            "detail": cause or ("session %s" % meta["status"] if meta["status"] != "completed" else
                                ("" if sampler else "no CPU/RSS samples (supervisor was not observed running)")),
            "latency_s": latency, "sup_cpu_s": s["self_cpu_s"], "sup_rss_mb": s["self_rss_mb"],
            "tree_cpu_s": s["tree_cpu_s"], "tree_rss_mb": s["tree_rss_mb"], "cli_cpu_s": cli_cpu,
            "events": len(evs), "raw_lines": len(raw.splitlines()), "tokens": tokens_of(evs),
            "interventions": sum(1 for e in evs if e["type"] == "error" or str(e.get("name", "")).startswith("extension_ui"))
            + (0 if clean else 1)}


def direct_argv(fake, prompt):
    if fake:
        from quintet_rt.adapters import fake as fa
        return [sys.executable, "-I", "-B", "-c", fa.CHILD], {}, [json.dumps({"prompt": prompt, "resume_id": None}) + "\n"]
    from quintet_rt.adapters import pi as pa
    argv = [pa.BINARY, "--mode", "rpc"] + list(pa.LOCKDOWN_FLAGS) + ["--tools", ",".join(pa.READ_TOOLS),
                                                                       "--session-id", str(uuid.uuid4())]
    msgs = [json.dumps({"id": "b-prompt", "type": "prompt", "message": prompt}) + "\n",
            json.dumps({"id": "b-state", "type": "get_state"}) + "\n"]
    return argv, {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}, msgs


def direct_env(fake, scratch, extra):
    """The direct arm gets what the runtime's arm gets: the policy's env allowlist, HOME and the harness config dir
    pointing at a temp dir that holds only the credential files (so it reads no real settings and leaves no session
    files in the real config dir). Unlike the runtime arm it is NOT sandboxed (no bwrap, real filesystem)."""
    from quintet_rt import policy
    env = {k: os.environ[k] for k in policy.ENV_ALLOW if k in os.environ}
    home = os.path.join(scratch, "home")
    os.makedirs(home)
    if not fake:
        from quintet_rt.adapters import pi as pa
        cred = pa.Adapter().credential_spec()
        src = os.path.expanduser(os.environ.get(cred.env_var) or cred.default_dir)
        cfg = os.path.join(scratch, "agent")
        os.makedirs(cfg, mode=0o700)
        for name in cred.files:  # never printed or logged
            f = os.path.join(src, name)
            if os.path.isfile(f):
                shutil.copyfile(f, os.path.join(cfg, name))
                os.chmod(os.path.join(cfg, name), 0o600)
        env[cred.env_var] = cfg
    env["HOME"] = home
    env["QUINTET_WORKER"] = "1"  # same recursion guard as the runtime arm
    env.update(extra)
    return env


def run_direct(sbx, cwd, prompt, fake, timeout):
    if not prompt:
        return {"mode": "direct", "status": "FAIL", "detail": "no composed prompt from the runtime arm; pair not run"}
    argv, extra, msgs = direct_argv(fake, prompt)
    scratch = tempfile.mkdtemp(prefix="qrt-bench-direct-", dir=sbx.root)
    try:
        return _run_direct(sbx, cwd, argv, direct_env(fake, scratch, extra), msgs, fake, timeout)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _kill_group(proc):
    """SIGKILL the direct child's whole process group (it was started as its own session leader)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _pump(proc, msgs, q):
    """Feed stdin and forward stdout lines to `q` (None marks EOF); runs in threads so the caller can time out."""
    def feed():
        try:
            for m in msgs:
                proc.stdin.write(m)
            proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def read():
        try:
            for line in proc.stdout:
                q.put(line)
        except (OSError, ValueError):
            pass
        q.put(None)
    for fn in (feed, read):
        t = threading.Thread(target=fn)
        t.daemon = True
        t.start()


def _run_direct(sbx, cwd, argv, env, msgs, fake, timeout):
    sbx.budget.take("bench direct")
    c0 = rusage_children()
    t0 = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, universal_newlines=True, bufsize=1, start_new_session=True)
    sampler = Sampler(proc.pid)
    sampler.start()
    lines, usage, interventions, err, done, timed_out = 0, [], 0, None, False, False
    deadline = t0 + timeout
    q = queue.Queue()
    try:
        _pump(proc, msgs, q)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            try:
                line = q.get(timeout=min(left, 0.5))
            except queue.Empty:
                continue
            if line is None:
                break
            lines += 1
            try:
                m = json.loads(line)
            except ValueError:
                continue
            t = m.get("type") or m.get("k")
            if t == "usage":  # fake
                usage.append((m.get("input") or 0) + (m.get("output") or 0))
            elif t == "message_end" and (m.get("message") or {}).get("role") == "assistant":
                u = (m["message"].get("usage") or {})
                if u:
                    usage.append((u.get("input") or 0) + (u.get("output") or 0))
                if m["message"].get("stopReason") == "error":
                    err = str(m["message"].get("errorMessage") or "provider error")
            elif t in ("extension_ui_request", "auto_retry_start"):
                interventions += 1
            if t == "agent_settled" or t == "result":
                done = True
                break
        if timed_out:
            _kill_group(proc)
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.wait()
    finally:
        try:
            _kill_group(proc)  # also reaps stragglers (children of the harness) that outlived it
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        finally:
            s = sampler.finish()
    latency = time.monotonic() - t0
    exact_cpu = rusage_children() - c0
    cause = None
    if err:
        from quintet_rt.adapters import pi as pa
        cls = pa.classify(err)
        cause = "%s: %s" % (cls, err[:160]) if cls in C.ERR_BLOCKED else None
    ok = done and not err and not timed_out
    detail = ("deadline exceeded: no terminal event within %.0fs (process group killed)" % timeout) if timed_out else \
        "no terminal event" if not err else "provider error: %s" % err[:160]
    return {"mode": "direct", "status": "BLOCKED" if cause else ("PASS" if ok else "FAIL"),
            "detail": cause or ("" if ok else detail),
            "latency_s": latency, "tree_cpu_s": s["self_cpu_s"] + s["tree_cpu_s"], "tree_cpu_exact_s": exact_cpu,
            "tree_rss_mb": s["self_rss_mb"] + s["tree_rss_mb"], "events": lines,
            "tokens": sum(usage) if usage else None, "interventions": interventions + (0 if ok else 1)}


# ---- statistics and output -------------------------------------------------------------------------------
def stat(vals):
    v = [x for x in vals if x is not None]
    if not v:
        return None
    return {"mean": statistics.mean(v), "min": min(v), "max": max(v), "n": len(v)}


def summarize(runs):
    out = {}
    for mode in ("runtime", "direct"):
        meas = [r for r in runs if r["mode"] == mode and not r.get("warmup")]
        rs = [r for r in meas if r["status"] == "PASS"]
        out[mode] = {"runs": len(meas), "passed": len(rs)}
        for k in ("latency_s", "sup_cpu_s", "sup_rss_mb", "tree_cpu_s", "tree_rss_mb", "tree_cpu_exact_s", "cli_cpu_s", "events", "raw_lines",
                  "tokens", "interventions"):
            st = stat([r.get(k) for r in rs])
            if st:
                out[mode][k] = st
    return out


def fmt(st, nd=2):
    if not st:
        return "n/a"
    return "%.*f (%.*f-%.*f)" % (nd, st["mean"], nd, st["min"], nd, st["max"])


def markdown(meta, summ, runs):
    L = ["# quintet-rt benchmark: %s" % meta["label"], "",
         "- mode: %s; harness: %s; N=%d per path (+%d warm-up pair(s), excluded); date: %s" % (
             meta["mode"], meta["harness"], meta["n"], meta["warmup"], meta["date"]),
         "- cells are mean (min-max) over passing runs; CPU/RSS are /proc samples (lower bound for CPU), see bench/README.md",
         "", "| metric | runtime | direct |", "|---|---|---|"]
    rows = [("runs passed / run", None), ("latency (s)", "latency_s"), ("supervisor CPU (s)", "sup_cpu_s"),
            ("supervisor peak RSS (MB)", "sup_rss_mb"), ("harness tree CPU (s)", "tree_cpu_s"),
            ("harness tree peak RSS (MB)", "tree_rss_mb"), ("harness CPU, exact wait4 (direct only)", "tree_cpu_exact_s"), ("dispatch CLI CPU (s)", "cli_cpu_s"),
            ("events (normalized / raw lines)", "events"), ("runtime raw log lines", "raw_lines"),
            ("tokens (in+out)", "tokens"), ("interventions", "interventions")]
    for label, key in rows:
        if key is None:
            cells = ["%d / %d" % (summ[m]["passed"], summ[m]["runs"]) for m in ("runtime", "direct")]
        else:
            nd = 0 if key in ("events", "raw_lines", "tokens", "interventions") else 3 if "cpu" in key else 2
            cells = [fmt(summ[m].get(key), nd) for m in ("runtime", "direct")]
        L.append("| %s | %s | %s |" % (label, cells[0], cells[1]))
    L += ["", "## Runs", "", "| # | mode | status | latency s | detail |", "|---|---|---|---|---|"]
    for i, r in enumerate(runs, 1):
        L.append("| %d%s | %s | %s | %s | %s |" % (i, " (warm-up)" if r.get("warmup") else "", r["mode"], r["status"],
                                              "%.2f" % r["latency_s"] if "latency_s" in r else "n/a", r.get("detail", "")[:100]))
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fake", action="store_true", help="scripted fake adapter instead of a model (offline)")
    ap.add_argument("-n", type=int, default=3, help="repeats per path (default 3)")
    ap.add_argument("--warmup", type=int, default=0, help="extra leading pairs excluded from the statistics "
                    "(default 0: the first pair is a cold start and is included)")
    ap.add_argument("--harness", default="pi", choices=["pi"], help="live baseline is implemented for pi only")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if os.environ.get("QUINTET_LIVE") != "1" and not a.fake:
        print("NOT RUN: live benchmark is opt-in; set QUINTET_LIVE=1 (%d short pi sessions) or use --fake" % (2 * a.n))
        print(json.dumps({"suite": "bench", "status": "NOT RUN", "reason": "QUINTET_LIVE is not 1"}, sort_keys=True))
        return 0
    if a.n < 1 or a.warmup < 0:
        print("-n must be >= 1", file=sys.stderr)
        return 2
    print("MODE: FAKE (no model called)" if a.fake else "MODE: LIVE (real %s sessions on your account)" % a.harness, flush=True)
    try:
        sbx = C.Sandbox(fake=a.fake)
    except C.NoSafeTmp as e:
        print("BLOCKED: %s" % e)
        print(json.dumps({"suite": "bench", "status": "BLOCKED", "reason": str(e)}, sort_keys=True))
        return 3
    runs = []
    try:
        project = sbx.project("proj-bench", "claude", {"vera": a.harness})
        repo = sbx.repo("repo-bench", {"README.md": "bench\n"})
        rc, dj, _ = sbx.rt(project, "doctor", "--json")
        gate = C.doctor_gate(dj, a.harness, a.fake)  # same gate as tests/live-rt-smoke.py, before any session is spent
        if gate:
            runs.append({"mode": "runtime", "status": gate[0], "detail": gate[1]})
        brief = FAKE_BRIEF if a.fake else LIVE_BRIEF
        prompt = None
        stop = bool(runs)
        # pairs 1..warmup are warm-ups (flagged, excluded from the statistics); then n measured pairs
        for i in range(a.warmup + a.n):
            if stop:
                break
            warm = i < a.warmup
            order = ("runtime", "direct") if i % 2 == 0 else ("direct", "runtime")
            for mode in order:
                try:
                    if mode == "runtime":
                        r = run_runtime(sbx, project, repo, brief, a.fake, a.timeout)
                        if prompt is None and r.get("session"):
                            with open(os.path.join(sbx.sdir(r["session"]), "prompt.txt")) as f:
                                prompt = f.read()
                    else:
                        r = run_direct(sbx, repo, prompt, a.fake, a.timeout)  # no prompt -> the pair fails, no fallback
                except C.BudgetExceeded as e:
                    r = {"mode": mode, "status": "NOT RUN", "detail": str(e)}
                except KeyboardInterrupt:
                    r = {"mode": mode, "status": "FAIL", "detail": "KeyboardInterrupt"}
                    stop = True
                except Exception as e:  # keep writing the result files
                    r = {"mode": mode, "status": "FAIL", "detail": "%s: %s" % (type(e).__name__, str(e)[:300])}
                r["warmup"] = warm
                print("  %s %d %-7s %-8s %s" % ("warmup" if warm else "run", i + 1 - (0 if warm else a.warmup), mode, r["status"],
                                                ("%.2fs %s" % (r["latency_s"], r["detail"])) if "latency_s" in r else r.get("detail", "")),
                      flush=True)
                runs.append(r)
                if r["status"] != "PASS":
                    stop = True
                    break
    finally:
        if a.keep:
            sbx.cancel_all()
            print(sbx.keep_notice())
        else:
            sbx.cleanup()
    sts = [r["status"] for r in runs]
    status = "FAIL" if "FAIL" in sts else "BLOCKED" if "BLOCKED" in sts else "NOT RUN" if (not sts or "NOT RUN" in sts) else "PASS"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    meta = {"label": "%s %s" % ("fake adapter" if a.fake else "live", a.harness), "mode": "fake" if a.fake else "live",
            "harness": "fake (scripted)" if a.fake else a.harness, "n": a.n, "warmup": a.warmup, "date": stamp}
    summ = summarize(runs)
    doc = {"suite": "bench", "status": status, "meta": meta, "summary": summ, "runs": runs}
    os.makedirs(a.out, exist_ok=True)
    base = os.path.join(a.out, "bench-%s-%s" % (meta["mode"], stamp))
    with open(base + ".json", "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    with open(base + ".md", "w") as f:
        f.write(markdown(meta, summ, runs))
    print("--\nbench: %s; wrote %s.{json,md}" % (C.status_line(status, a.fake), base))
    print(markdown(meta, summ, runs))
    return 1 if status == "FAIL" else (3 if status == "BLOCKED" else 0)


if __name__ == "__main__":
    sys.exit(main())
