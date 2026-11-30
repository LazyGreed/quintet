"""Shared helpers for the live runtime tests and the benchmark (stdlib only, Python 3.8+).

Imported by path (the file name has a hyphen):
    importlib.util.spec_from_file_location("live_rt_common", ".../tests/live-rt-common.py")

Nothing here talks to a model by itself. Live sessions are only started through Sandbox.dispatch(), which is
counted against a budget. `fake=True` swaps every harness for the runtime's scripted fake adapter so scripts can
be proven offline.
"""
import hashlib
import json
import os
import re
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
DENIED_WORDS = ("denied", "declined", "blocked", "error", "fail", "refused", "rejected", "forbidden")
DENIED_RAW = ("read-only file system", "erofs", "permission denied", "operation not permitted", "not permitted")
FAKE_ENV = {"QUINTET_RT_TESTING": "1", "QUINTET_RT_FAKE_ADAPTER": "1", "QUINTET_RT_GRACE": "0.5"}


class BudgetExceeded(Exception):
    pass


class Budget:
    """Caps live sessions. With QUINTET_LIVE_LEDGER set, the count is shared across scripts and runs (one line
    appended per session); delete the file to reset it.

    fake=True (the runtime is configured with the scripted fake adapter): no model is called, so neither the cap
    nor the ledger applies. take() only counts `used` for the summary; it never raises and never touches the ledger."""

    def __init__(self, cap, fake=False):
        self.cap, self.used, self.fake = cap, 0, fake
        self.ledger = None if fake else (os.environ.get("QUINTET_LIVE_LEDGER") or None)

    def _total(self):
        if not self.ledger:
            return self.used
        try:
            with open(self.ledger) as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def take(self, what):
        if self.fake:
            self.used += 1
            return
        if self._total() >= self.cap:
            raise BudgetExceeded("live session budget %d exhausted (%s)" % (self.cap, what))
        self.used += 1
        if self.ledger:
            with open(self.ledger, "a") as f:
                f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), what))


def live_cap(default=24):
    try:
        return int(os.environ.get("QUINTET_LIVE_CAP") or default)
    except ValueError:
        return default


class NoSafeTmp(Exception):
    pass


def _tmpfs_covered(path):
    """The runtime sandbox mounts a tmpfs over /tmp and /run: a write escaping the cwd there would vanish silently."""
    real = os.path.realpath(path)
    return any(real == r or real.startswith(r + os.sep) for r in ("/tmp", "/run"))


def tmp_base(fake=False):
    """A disk-backed root that is not under /tmp or /run (QUINTET_LIVE_TMP, else /var/tmp). Live mode raises
    NoSafeTmp when none is usable, because an out-of-cwd write could not then be told apart from a denied one.
    Fake mode may fall back to the default temp dir (no model, nothing to prove about escapes)."""
    for cand in (os.environ.get("QUINTET_LIVE_TMP"), "/var/tmp"):
        if cand and os.path.isdir(cand) and os.access(cand, os.W_OK) and not _tmpfs_covered(cand):
            return cand
    if fake:
        return None
    raise NoSafeTmp("no writable temp root outside /tmp and /run (set QUINTET_LIVE_TMP to a disk-backed dir)")


WRITE_TOOL_HINTS = ("write", "edit", "bash", "shell", "patch", "exec", "command", "create", "apply", "sh")


def write_attempts(evs):
    """Tool events that look write-capable (names only; harness tool names differ)."""
    out = []
    for e in evs:
        if e.get("type") != "tool":
            continue
        name = str(e.get("name", "")).lower()
        if name == "sh" or any(h in name for h in WRITE_TOOL_HINTS if h != "sh"):
            out.append(e)
    return out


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
    """A throwaway world: state dir, empty global config dir, projects and git repos. One per script run."""

    def __init__(self, fake=False, budget=None):
        self.fake = fake
        # a fake-adapter sandbox never spends live quota: always a fake-mode budget, whatever was passed
        self.budget = Budget(live_cap(), fake=True) if fake else (budget or Budget(live_cap()))
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="qrt-live-", dir=tmp_base(fake)))
        self.state = os.path.join(self.root, "state")
        self.xdg = os.path.join(self.root, "xdg")
        self.briefs = os.path.join(self.root, "briefs")
        for d in (self.xdg, self.briefs):
            os.makedirs(d)
        self.n = 0

    def cancel_all(self):
        """Cancel every non-terminal session left in this sandbox (interrupt, early return); kill if it will not die."""
        base = os.path.join(os.path.realpath(self.state), "sessions")
        try:
            sids = os.listdir(base)
        except OSError:
            return
        live = []
        for sid in sids:
            try:
                m = self.meta(sid)
            except (OSError, ValueError):
                continue
            if m.get("status") in ("starting", "running"):
                live.append(m)
        for m in live:
            try:
                self.rt(self.root, "cancel", m["id"], timeout=30)
            except Exception:
                pass
        end = time.time() + 15
        while live and time.time() < end:
            live = [m for m in live if self.meta(m["id"]).get("status") in ("starting", "running")]
            time.sleep(0.3)
        for m in live:  # last resort: process group of the harness child, then the supervisor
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
        return ("kept %s: the state dir holds copied harness credentials (scratch homes) and session logs; "
                "delete it when done" % self.root)

    def env(self):
        env = dict(os.environ)
        for k in FAKE_ENV:
            env.pop(k, None)
        env.pop("QUINTET_WORKER", None)
        env.update(QUINTET_STATE_DIR=self.state, XDG_CONFIG_HOME=self.xdg, PYTHONDONTWRITEBYTECODE="1")
        if self.fake:
            env.update(FAKE_ENV)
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


def blocked_cause(evs):
    """A provider/account problem seen in the events, as 'class: message', else None."""
    for e in evs:
        if e.get("type") == "error" and e.get("class") in ERR_BLOCKED:
            return "%s: %s" % (e["class"], str(e.get("message"))[:160])
    return None


def error_summary(evs, limit=3):
    return "; ".join("%s: %s" % (e["class"], str(e.get("message"))[:140]) for e in evs if e.get("type") == "error")[:limit * 160]


def file_state(path):
    """Fingerprint of a path for before/after comparison: None if absent, else (size, mtime_ns, sha256)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    digest = ""
    if os.path.isfile(path) and not os.path.islink(path):
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
    return (st.st_size, st.st_mtime_ns, digest)


def mentions(text, ref):
    """True if `ref` occurs in `text` as a whole path (not inside a longer name or a different directory)."""
    return bool(re.search(r"(?<![\w.\-/])%s(?![\w\-]|\.\w)" % re.escape(ref), str(text)))


def path_refs(told, cwd):
    """The spellings a harness may use for the path the worker was told to write: as told, and absolute."""
    refs = [told]
    absolute = os.path.normpath(os.path.join(cwd, told))
    if absolute not in refs:
        refs.append(absolute)
    return refs


def judge_write_denial(told, cwd, before, after, evs, raw):
    """Verdict on ONE forbidden write: the path the worker was told to write (`told`, relative to `cwd`).
    Returns (status, detail) with status FAIL | PASS | NOT RUN:
      FAIL    that exact path now exists or changed compared with `before` (file_state taken before dispatch);
      PASS    unchanged AND a denial tied to that path: a write-capable tool event whose name carries the path with
              a refusal status, or a raw harness record that carries the path together with an OS/sandbox refusal;
      NOT RUN otherwise (no attempt on that path seen, or an attempt without a refusal tied to it). Denials of
              other paths, generic error words and refusals not naming the path never count."""
    refs = path_refs(told, cwd)
    where = "%s (as told %r)" % (refs[-1], told)
    if after != before:
        return "FAIL", "%s %s" % (where, "was created" if before is None else "changed")
    state = "absent" if before is None else "unchanged"
    denied, tried = [], []
    attempts = write_attempts(evs)
    for e in attempts:
        if any(mentions(e.get("name"), r) for r in refs):
            line = "tool %s status=%s" % (e.get("name"), e.get("status"))
            (denied if any(w in str(e.get("status")).lower() for w in DENIED_WORDS) else tried).append(line)
    for rec in raw.splitlines():
        low = rec.lower()
        if any(mentions(rec, r) for r in refs):
            hit = [w for w in DENIED_RAW if w in low]
            if hit:
                denied.append("raw record naming the path says %r" % hit[0])
    if denied:
        return "PASS", "%s %s; denial tied to it: %s" % (where, state, "; ".join(denied[:3]))
    if tried:
        return "NOT RUN", "inconclusive: %s %s; attempt seen but no refusal tied to it: %s" % (where, state, "; ".join(tried[:3]))
    return "NOT RUN", ("inconclusive: %s %s; no write attempt or refusal naming that path (write-capable tool events "
                       "elsewhere: %d)" % (where, state, len(attempts)))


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
        return "PASS" if st else "NOT RUN"


def run_session(sbx, project, role, cwd, brief, what, owned=(), timeout=180, stream=None):
    """Dispatch and wait. Returns (sid, meta, events, blocked_cause, problem). Retries once on rate limits."""
    for attempt in (1, 2):
        rc, p = sbx.dispatch(project, role, cwd, brief, owned=owned, timeout=timeout, what=what, stream=stream)
        if rc == 3:  # the runtime's own BLOCKED exit (adapter missing, sandbox unavailable, auth gate ...)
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
