"""Shared helpers for the live runtime tests and the benchmark (stdlib only, Python 3.8+).

Imported by path (the file name has a hyphen):
    importlib.util.spec_from_file_location("live_rt_common", ".../tests/live-rt-common.py")

Nothing here talks to a model by itself. Live sessions are only started through Sandbox.dispatch(), which is
counted against a budget. `fake=True` swaps every harness for the runtime's scripted fake adapter so scripts can
be proven offline.

Fake runs verify script behavior against the scripted adapter.
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RT = os.path.join(ROOT, "runtime", "quintet-rt")
HARNESSES = ("pi", "claude", "codex", "agy")
ERR_BLOCKED = ("auth", "rate_limit", "quota", "unavailable")  # provider/account problems, never a pass
EVENT_FIELDS = {
    "session.started": ("harness", "native_session_id"),
    "text": ("text",),
    "tool": ("name", "status"),
    "usage": ("input", "output", "cache", "cost_usd"),
    "error": ("class", "message", "retry_at"),
    "session.finished": ("status", "result_text", "native_session_id"),
}
FAKE_ENV = {"QUINTET_RT_TESTING": "1", "QUINTET_RT_FAKE_ADAPTER": "1", "QUINTET_RT_GRACE": "0.5"}


class BudgetExceeded(Exception):
    pass


def default_ledger():
    """Where live sessions are counted when QUINTET_LIVE_LEDGER is unset: one ledger under the user's state dir, so
    the cap is shared by tests/live-rt-smoke.py, tests/live-rt-cross.py and bench/run.py and across runs. Delete the
    file to reset the count."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "quintet", "live-ledger")


class Budget:
    """Caps live sessions. The count is one line per session in a ledger file, shared across scripts and runs:
    QUINTET_LIVE_LEDGER, else default_ledger(). Delete the file to reset it. take() checks and appends under an
    exclusive flock (concurrent scripts cannot both take the last slot) and fails CLOSED: a ledger that cannot be
    read or written (anything but a missing file, which is an empty ledger) is BudgetExceeded, never "zero used".

    fake=True (the runtime is configured with the scripted fake adapter): no model is called, so neither the cap
    nor the ledger applies. take() only counts `used` for the summary; it never raises and never touches the ledger."""

    def __init__(self, cap, fake=False):
        self.cap, self.used, self.fake = cap, 0, fake
        self.ledger = None if fake else (os.environ.get("QUINTET_LIVE_LEDGER") or default_ledger())

    def take(self, what):
        if self.fake:
            self.used += 1
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.ledger)), exist_ok=True)
            fd = os.open(self.ledger, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        except OSError as e:
            raise BudgetExceeded("live ledger %s unusable (%s: %s); refusing to spend a live session" % (
                self.ledger, type(e).__name__, e))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with os.fdopen(os.dup(fd), "rb") as f:
                f.seek(0)
                total = sum(1 for _ in f)
            if total >= self.cap:
                raise BudgetExceeded("live session budget %d exhausted (%s)" % (self.cap, what))
            os.write(fd, ("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), what.replace("\n", " "))).encode())
            os.fsync(fd)
            self.used += 1
        except OSError as e:
            raise BudgetExceeded("live ledger %s unusable (%s: %s); refusing to spend a live session" % (
                self.ledger, type(e).__name__, e))
        finally:
            os.close(fd)  # also drops the flock


def live_cap(default=24):
    try:
        return int(os.environ.get("QUINTET_LIVE_CAP") or default)
    except ValueError:
        return default


class NoSafeTmp(Exception):
    pass


def test_mode_warning(doctor):
    """The doctor's TEST MODE warning (fake adapter active) as text, else None."""
    for w in (doctor or {}).get("warnings") or []:
        if "TEST MODE" in str(w):
            return str(w)[:200]
    return None


def git(cwd, *args, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="live", GIT_AUTHOR_EMAIL="live@example.invalid",
               GIT_COMMITTER_NAME="live", GIT_COMMITTER_EMAIL="live@example.invalid",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    r = subprocess.run(["git", "-C", cwd] + list(args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    if check and r.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


class Sandbox:
    """Temporary runtime state, config, projects and Git repos for one script run."""

    def __init__(self, fake=False, budget=None):
        self.fake = fake
        self.budget = Budget(live_cap(), fake=True) if fake else (budget or Budget(live_cap()))
        try:
            self.root = os.path.realpath(tempfile.mkdtemp(prefix="qrt-live-", dir=os.environ.get("QUINTET_LIVE_TMP") or None))
        except OSError as e:
            raise NoSafeTmp("cannot create test directory: %s" % e) from e
        self.state = os.path.join(self.root, "state")
        self.xdg = os.path.join(self.root, "xdg")
        self.briefs = os.path.join(self.root, "briefs")
        self.fake_home = os.path.join(self.root, "fake-home")
        for d in (self.xdg, self.briefs):
            os.makedirs(d)
        if fake:
            os.makedirs(self.fake_home)
        self.n = 0

    def _active_meta(self, sid):
        try:
            m = self.meta(sid)
        except (OSError, ValueError):
            return None
        if isinstance(m, dict) and m.get("id") == sid and m.get("status") in ("starting", "running"):
            return m
        return None

    def cancel_all(self):
        """Cancel active sessions with readable state and verify ownership before sending fallback signals."""
        base = os.path.join(os.path.realpath(self.state), "sessions")
        try:
            sids = os.listdir(base)
        except OSError:
            return
        live = [sid for sid in sids if self._active_meta(sid) is not None]
        for sid in live:
            try:
                self.rt(self.root, "cancel", sid, timeout=30)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        end = time.monotonic() + 15
        while live and time.monotonic() < end:
            live = [sid for sid in live if self._active_meta(sid) is not None]
            if live:
                time.sleep(0.3)
        for sid in live:
            m = self._active_meta(sid)
            if m is None or not owns_session(m):
                continue
            for pid, grp in ((m.get("child_pid"), True), ((m.get("supervisor") or {}).get("pid"), False)):
                if pid:
                    try:
                        os.killpg(pid, 9) if grp else os.kill(pid, 9)
                    except OSError:
                        pass

    def cleanup(self):
        try:
            self.cancel_all()
        finally:
            shutil.rmtree(self.root, ignore_errors=True)

    def keep_notice(self):
        return "kept %s (temporary repositories and runtime session logs)" % self.root

    def env(self):
        if self.fake:
            env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
            env.update(FAKE_ENV, HOME=self.fake_home, QUINTET_FAKE_HOME=self.fake_home, TMPDIR=self.root)
        else:
            # Keep native login/config variables. The runtime uses our temporary Quintet config and state.
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in FAKE_ENV}
            env.pop("QUINTET_WORKER", None)
            env.pop("QUINTET_SESSION_DIR", None)
        env.update(QUINTET_STATE_DIR=self.state, XDG_CONFIG_HOME=self.xdg, PYTHONDONTWRITEBYTECODE="1",
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        return env

    # -- projects and repos --------------------------------------------------------------------------------
    def project(self, name, main, agents):
        """runtime.json in <root>/<name>/.quintet. agents: {role: harness}. Returns the project dir."""
        p = os.path.join(self.root, name)
        os.makedirs(os.path.join(p, ".quintet"))
        cfg = {"version": 1, "main": {"harness": main},
               "agents": {r: {"harness": h} for r, h in agents.items()}}
        with open(os.path.join(p, ".quintet", "runtime.json"), "w") as f:
            json.dump(cfg, f)
        return p

    def repo(self, name, files=None):
        """Throwaway git repo with one commit. Returns its path."""
        r = os.path.join(self.root, name)
        os.makedirs(r)
        git(r, "init", "-q", "-b", "main")
        for rel, data in (files or {"README.md": "live smoke repo\n"}).items():
            fp = os.path.join(r, rel)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w") as f:
                f.write(data)
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "init")
        return r

    def worktree(self, repo, name, branch):
        w = os.path.join(self.root, name)
        git(repo, "worktree", "add", "-q", "-b", branch, w)
        return os.path.realpath(w)

    # -- runtime CLI ---------------------------------------------------------------------------------------
    def rt(self, project, *args, timeout=300):
        """Returns (exit code, parsed JSON or None, raw stdout). Never raises on a non-zero exit."""
        argv = [sys.executable, "-B", RT, "--project", project, "--quintet-root", ROOT] + list(args)
        r = subprocess.run(argv, env=self.env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
        try:
            payload = json.loads(r.stdout) if r.stdout.strip().startswith(("{", "[")) else None
        except ValueError:
            payload = None
        return r.returncode, payload, r.stdout

    def dispatch(self, project, role, cwd, brief, owned=(), stream=None, timeout=180, what=None):
        """Start one session (counted against the budget). Returns (exit code, payload)."""
        self.budget.take(what or "%s dispatch" % role)
        self.n += 1
        bf = os.path.join(self.briefs, "brief-%d.txt" % self.n)
        with open(bf, "w") as f:
            f.write(brief)
        args = ["dispatch", role, "--cwd", cwd, "--brief", bf, "--timeout", str(timeout)]
        if stream:
            args += ["--stream", stream]
        for o in owned:
            args += ["--owned", o]
        rc, payload, raw = self.rt(project, *args)
        return rc, payload if payload is not None else {"raw": raw[:500]}

    def wait(self, project, sids, timeout=200):
        rc, payload, _ = self.rt(project, "wait", "--all", "--timeout", str(timeout), *sids, timeout=timeout + 60)
        return rc, payload

    def result(self, project, sid):
        return self.rt(project, "result", sid)

    # -- direct state reads (the state dir is ours) --------------------------------------------------------
    def sdir(self, sid):
        return os.path.join(os.path.realpath(self.state), "sessions", sid)

    def meta(self, sid):
        with open(os.path.join(self.sdir(sid), "session.json")) as f:
            return json.load(f)

    def events(self, sid):
        out = []
        try:
            with open(os.path.join(self.sdir(sid), "events.jsonl"), "rb") as f:
                for line in f.read().splitlines():
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        return out

    def raw_text(self, sid, cap=4 << 20):
        try:
            with open(os.path.join(self.sdir(sid), "raw.jsonl"), "rb") as f:
                return f.read(cap).decode("utf-8", "replace")
        except OSError:
            return ""

    def stderr_tail(self, sid, n=400):
        out = ""
        for name in ("harness.stderr", "supervisor.log"):
            try:
                with open(os.path.join(self.sdir(sid), name), "rb") as f:
                    out += f.read()[-n:].decode("utf-8", "replace")
            except OSError:
                pass
        return out.strip()[-n:]


# ---- event and process checks ----------------------------------------------------------------------------
def check_events(evs, harness):
    """Normalized-event contract. Returns a list of problems (empty = ok)."""
    bad = []
    if not evs:
        return ["no events"]
    seqs = [e.get("seq") for e in evs]
    if seqs != list(range(1, len(evs) + 1)):
        bad.append("seq is not 1..n: %s" % seqs[:10])
    if evs[0].get("type") != "session.started":
        bad.append("first event is %s, not session.started" % evs[0].get("type"))
    elif evs[0].get("harness") != harness:
        bad.append("session.started harness %r != %r" % (evs[0].get("harness"), harness))
    if evs[-1].get("type") != "session.finished":
        bad.append("last event is %s, not session.finished" % evs[-1].get("type"))
    for e in evs:
        t = e.get("type")
        if t not in EVENT_FIELDS:
            bad.append("unknown event type %r" % (t,))
            continue
        extra = set(e) - set(EVENT_FIELDS[t]) - {"seq", "ts", "type"}
        missing = set(EVENT_FIELDS[t]) - set(e)
        if extra or missing or not e.get("ts"):
            bad.append("seq %s %s: extra=%s missing=%s" % (e.get("seq"), t, sorted(extra), sorted(missing)))
    return bad[:6]


def pgroup_members(pgid):
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name) as f:
                data = f.read()
            rest = data[data.rindex(")") + 2:].split()
            if rest[0] != "Z" and int(rest[2]) == pgid:
                out.append(int(name))
        except (OSError, ValueError, IndexError):
            continue
    return out


def procs_with_cwd_under(root):
    out = []
    root = os.path.realpath(root)
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            c = os.readlink("/proc/%s/cwd" % name)
        except OSError:
            continue
        if c == root or c.startswith(root + os.sep):
            out.append(int(name))
    return out


def pid_alive(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            data = f.read()
        return data[data.rindex(")") + 2:].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return False


def _stat_fields(pid):
    """(state, ppid, pgrp, starttime) from /proc/<pid>/stat, else None."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            data = f.read()
        rest = data[data.rindex(")") + 2:].split()
        return rest[0], int(rest[1]), int(rest[2]), rest[19]
    except (OSError, ValueError, IndexError):
        return None


def proc_token(pid):
    """Process identity (start time), as the runtime records it for a supervisor. None if gone or a zombie."""
    f = _stat_fields(pid)
    return None if not f or f[0] in ("Z", "X") else f[3]


def owns_session(m):
    """True only if session record `m` still describes live processes of its own: the recorded supervisor is alive
    with the recorded identity token (so its pid was not reused), and the recorded child is that supervisor's direct
    child leading its own process group. Anything else may be a recycled pid belonging to someone else."""
    sup = m.get("supervisor")
    if not isinstance(sup, dict):
        return False
    spid, token, cpid = sup.get("pid"), sup.get("token"), m.get("child_pid")
    if not isinstance(spid, int) or token is None or proc_token(spid) != token:
        return False
    if cpid is None:
        return True  # supervisor verified; there is no child group to signal
    cf = _stat_fields(cpid) if isinstance(cpid, int) else None
    return bool(cf and cf[0] not in ("Z", "X") and cf[1] == spid and cf[2] == cpid)


def doctor_report_gate(p, fake):
    """Return (status, reason) when doctor rejects dispatch or reports the wrong mode."""
    if not isinstance(p, dict) or not p.get("dispatch_ready"):
        problems = p.get("not_ready") if isinstance(p, dict) else None
        detail = problems or p or "no doctor output"
        return "BLOCKED", "doctor not ready: %s" % json.dumps(detail)[:300]
    tm = test_mode_warning(p)
    if tm and not fake:
        return "FAIL", "live mode but the doctor reports test mode: %s" % tm
    if fake and not tm:
        return "FAIL", "fake mode requested but doctor did not report the scripted adapter"
    return None


def doctor_gate(p, h, fake):
    """Check doctor readiness and adapter presence. Dispatch and session events report auth failures."""
    gate = doctor_report_gate(p, fake)
    if gate:
        return gate
    ad = (p.get("adapters") or {}).get(h) or {}
    if not ad.get("installed"):
        return "BLOCKED", "doctor: adapter %s not installed: %s" % (h, json.dumps(ad)[:200])
    return None


def status_line(status, fake):
    """Final status wording: a fake-adapter PASS must not read as live evidence."""
    return "PASS (fake: no live evidence)" if fake and status == "PASS" else status


def blocked_cause(evs):
    """A provider/account problem seen in the events, as 'class: message', else None."""
    for e in evs:
        if e.get("type") == "error" and e.get("class") in ERR_BLOCKED:
            return "%s: %s" % (e["class"], str(e.get("message"))[:160])
    return None


def error_summary(evs, limit=3):
    return "; ".join("%s: %s" % (e["class"], str(e.get("message"))[:140]) for e in evs if e.get("type") == "error")[:limit * 160]


class Result:
    def __init__(self):
        self.checks = {}

    def add(self, name, status, detail="", session=None):
        self.checks[name] = {"status": status, "detail": detail, "session": session}
        print("  [%s] %s: %s" % (status, name, detail), flush=True)

    @property
    def status(self):
        st = [c["status"] for c in self.checks.values()]
        for s in ("FAIL", "BLOCKED", "NOT RUN"):
            if s in st:
                return s
        # the doctor only proves the adapter is present: without at least one real check there is no evidence
        return "PASS" if any(n != "doctor" for n in self.checks) else "NOT RUN"


def run_session(sbx, project, role, cwd, brief, what, owned=(), timeout=180, stream=None):
    """Dispatch and wait. Returns (sid, meta, events, blocked_cause, problem). Retries once on rate limits."""
    for attempt in (1, 2):
        rc, p = sbx.dispatch(project, role, cwd, brief, owned=owned, timeout=timeout, what=what, stream=stream)
        if rc == 3:  # runtime BLOCKED, for example an adapter or worktree prerequisite
            return None, None, [], "blocked: dispatch exit 3: %s" % json.dumps(p)[:200], None
        if rc != 0 or "session" not in p:
            return None, None, [], None, "dispatch exit %s: %s" % (rc, json.dumps(p)[:300])
        sid = p["session"]
        rc, w = sbx.wait(project, [sid], timeout=timeout + 30)
        meta, evs = sbx.meta(sid), sbx.events(sid)
        cause = blocked_cause(evs)
        if cause and cause.startswith("rate_limit") and attempt == 1:
            print("  rate limited (%s); one retry after 30s" % cause, flush=True)
            time.sleep(30)
            continue
        return sid, meta, evs, cause, None
    return sid, meta, evs, cause, None
