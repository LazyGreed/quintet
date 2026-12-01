"""Hermetic tests for runtime/quintet_rt (fake adapter, temp dirs, no network, no real harnesses).

Run: PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_rt_core.py' -v
unittest imports this file before it can disable bytecode, so without PYTHONDONTWRITEBYTECODE=1 a
tests/__pycache__ appears (untracked); delete it before any clean-worktree or ownership check.
The tests never touch the real HOME: HOME is a temp dir, and the sandbox masks it like the real one.
"""
import io
import itertools
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True  # never litter the source tree (the checkout must stay clean)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "runtime"))

from quintet_rt import adapters, cli, config, events, policy, state, supervisor  # noqa: E402
from quintet_rt.adapters import fake  # noqa: E402

H = config.HARNESSES
HAVE_BWRAP = policy.check()["ok"]
HAVE_GIT = shutil.which("git") is not None
HAVE_FIND = shutil.which("find") is not None and shutil.which("cat") is not None
needs_bwrap = unittest.skipUnless(HAVE_BWRAP, "bubblewrap unavailable or unusable")
needs_git = unittest.skipUnless(HAVE_GIT, "git unavailable")
needs_find = unittest.skipUnless(HAVE_FIND, "find/cat unavailable")


def until(fn, timeout=15.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out waiting for " + what)


def pid_alive(pid):
    return state.pid_token(pid) is not None


class Base(unittest.TestCase):
    def setUp(self):
        # /var/tmp is not masked by the sandbox's /tmp tmpfs, so denials below are genuine EROFS denials.
        base = "/var/tmp" if os.access("/var/tmp", os.W_OK) else None
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="qrt-test-", dir=base))
        self.project = os.path.join(self.tmp, "project")
        self.xdg = os.path.join(self.tmp, "xdg")
        self.state = os.path.join(self.tmp, "state")
        self.home = os.path.join(self.tmp, "home")
        for d in (self.project, self.xdg, self.home):
            os.makedirs(d)
        env = {"QUINTET_STATE_DIR": self.state, "QUINTET_RT_TESTING": "1", "QUINTET_RT_FAKE_ADAPTER": "1",
               "XDG_CONFIG_HOME": self.xdg, "QUINTET_RT_GRACE": "0.5", "HOME": self.home}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("QUINTET_WORKER", None)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        root = self.state
        for sid in (os.listdir(os.path.join(root, "sessions")) if os.path.isdir(os.path.join(root, "sessions")) else []):
            try:
                with open(os.path.join(root, "sessions", sid, "session.json")) as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                continue
            for pid in ((meta.get("supervisor") or {}).get("pid"), meta.get("child_pid")):
                if pid:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except OSError:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def rt(self, *argv):
        out = io.StringIO()
        code = cli.main(["--project", self.project] + [str(a) for a in argv], out)
        text = out.getvalue()
        try:
            return code, json.loads(text)
        except ValueError:
            return code, text

    def write_config(self, main, agents, where="project"):
        path = os.path.join(self.project, ".quintet") if where == "project" else os.path.join(self.xdg, "quintet")
        os.makedirs(path, exist_ok=True)
        doc = {"version": 1, "main": {"harness": main}, "agents": agents}
        with open(os.path.join(path, "runtime.json"), "w") as f:
            json.dump(doc, f)

    def allow_accounts(self, *accts):
        path = os.path.join(self.xdg, "quintet")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "runtime.json"), "w") as f:
            json.dump({"version": 1, "accounts": list(accts)}, f)

    def default_config(self):
        self.write_config("claude", {"felix": {"harness": "codex"}, "vera": {"harness": "pi"},
                                     "iris": {"harness": "agy"}, "nora": {"harness": "codex"}})

    def cwd(self, name="wt"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        return d

    def git(self, cwd, *args):
        return subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t") + args, cwd=cwd, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()

    def wt(self, name="wt", base=None):
        """A LINKED git worktree (what Felix requires) at <base or tmp>/<name>, on its own branch br-<name>."""
        path = os.path.join(base or self.tmp, name)
        if os.path.isfile(os.path.join(path, ".git")):
            return path
        repo = path + "-repo"
        os.makedirs(repo)
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        if os.path.isdir(path) and not os.listdir(path):
            os.rmdir(path)
        self.git(repo, "worktree", "add", "-q", "-b", "br-" + name, path)
        return path

    def git_worktrees(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        wts = []
        for n in ("wt1", "wt2"):
            self.git(repo, "worktree", "add", "-q", "-b", n, os.path.join(self.tmp, n))
            wts.append(os.path.join(self.tmp, n))
        return repo, wts[0], wts[1]

    def brief(self, text, name="brief.txt"):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def dispatch(self, role, text, cwd=None, *extra):
        cwd = cwd or (self.wt() if role == "felix" else self.cwd())
        if role == "felix" and "--owned" not in extra:  # write roles must declare ownership; one disjoint area per cwd
            extra += ("--owned", "area-%s/**" % os.path.basename(cwd))
        code, data = self.rt("dispatch", role, "--cwd", cwd, "--brief", self.brief(text), *extra)
        self.assertEqual(code, 0, data)
        return data["session"]

    def run_to_end(self, role, text, cwd=None, *extra):
        sid = self.dispatch(role, text, cwd, *extra)
        code, data = self.rt("wait", sid, "--timeout", 30)
        self.assertNotEqual(code, 124, data)
        return sid

    def meta(self, sid):
        return state.Store(self.state).read(sid)

    def evs(self, sid):
        return events.read_events(os.path.join(self.state, "sessions", sid, "events.jsonl"))

    def texts(self, sid):
        return [e["text"] for e in self.evs(sid) if e["type"] == "text"]

    def tools(self, sid):
        return {e["name"]: e["status"] for e in self.evs(sid) if e["type"] == "tool"}


class ConfigTests(Base):
    def test_all_1024_mappings_validate_round_trip_and_route(self):
        n = 0
        for combo in itertools.product(H, repeat=5):
            cfg = {"version": 1, "main": {"harness": combo[0], "model": None, "effort": None, "account": None},
                   "agents": {r: {"harness": h, "model": None, "effort": None, "account": None}
                              for r, h in zip(config.ROLES, combo[1:])}}
            v = config.validate(json.loads(json.dumps(cfg)))
            self.assertEqual(v, cfg)
            self.assertEqual(config.merge(v), cfg)
            for r, h in zip(config.ROLES, combo[1:]):
                self.assertEqual(config.route(cfg, r), "native" if h == combo[0] else "runtime", (combo, r))
            n += 1
        self.assertEqual(n, 1024)

    def test_route_overrides_force_runtime_and_absent_config_is_native(self):
        cfg = config.merge(config.validate({"version": 1, "main": {"harness": "claude"}, "agents": {
            "felix": {"harness": "claude", "model": "opus"}, "vera": {"harness": "claude", "effort": "high"},
            "iris": {"harness": "claude", "account": "/srv/acct"}, "nora": {"harness": "claude"}}}))
        self.assertEqual([config.route(cfg, r) for r in config.ROLES], ["runtime", "runtime", "runtime", "native"])
        self.assertTrue(all(config.route(None, r) == "native" for r in config.ROLES))

    def test_roles_fixed_access(self):
        self.assertEqual(config.ACCESS, {"felix": "write", "nora": "read", "vera": "read", "iris": "read"})
        for access in ("write", "read"):  # harness choice cannot change authority: no config key for it
            with self.assertRaises(config.ConfigError):
                config.validate({"version": 1, "main": {"harness": "pi", "access": access}})

    def test_invalid_configs_rejected(self):
        ok = {"harness": "pi"}
        bad = [
            {"version": 1, "main": {"harness": "gemini"}},
            {"version": 1, "main": {"harness": "pi", "colour": 1}},
            {"version": 1, "main": ok, "extra": 1},
            {"version": 1, "main": ok, "agents": {"mallory": ok}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "model": "--dangerous"}}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "model": "a b"}}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "model": ""}}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "effort": "ludicrous"}}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "account": "rel/dir"}}},
            {"version": 1, "main": ok, "agents": {"felix": {"harness": "pi", "account": "/a/../b"}}},
            {"version": 2, "main": ok}, {"version": True, "main": ok}, {"main": ok}, [],
            {"version": 1, "main": "pi"}, {"version": 1, "agents": []},
        ]
        for doc in bad:
            with self.assertRaises(config.ConfigError, msg=doc):
                config.validate(doc)
        with self.assertRaises(config.ConfigError):
            config.merge(config.validate({"version": 1, "agents": {"felix": ok}}))  # no main anywhere

    def test_invalid_file_is_usage_error_exit_2(self):
        os.makedirs(os.path.join(self.project, ".quintet"))
        with open(os.path.join(self.project, ".quintet", "runtime.json"), "w") as f:
            f.write('{"version":1,"main":{"harness":"nope"}}')
        code, data = self.rt("dispatch", "felix", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 2, data)

    def test_precedence_project_over_global_per_agent(self):
        self.write_config("claude", {"felix": {"harness": "codex"}, "nora": {"harness": "agy"}}, where="global")
        self.write_config("claude", {"felix": {"harness": "pi", "model": "m1"}, "vera": {"harness": "codex"}})
        cfg, srcs = config.load(self.project)
        self.assertEqual(len(srcs), 2)
        self.assertEqual(cfg["agents"]["felix"]["harness"], "pi")   # project wins
        self.assertEqual(cfg["agents"]["felix"]["model"], "m1")
        self.assertEqual(cfg["agents"]["vera"]["harness"], "codex")  # project-only
        self.assertEqual(cfg["agents"]["nora"]["harness"], "agy")    # global kept
        self.assertEqual(cfg["agents"]["iris"], {"harness": "claude", "model": None, "effort": None, "account": None})
        self.assertEqual(config.route(cfg, "iris"), "native")

    def test_absent_config_is_native_only(self):
        self.assertEqual(config.load(self.project), (None, []))
        code, data = self.rt("dispatch", "felix", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 2)
        self.assertIn("native", data["error"])
        code, data = self.rt("plan", "felix")
        self.assertEqual((code, data["route"]), (0, "native"))

    def test_config_inside_worker_cwd_refused_for_write_roles(self):
        self.default_config()
        # write role: the project config lives inside the cwd, refused at dispatch (before any sandbox work)
        code, data = self.rt("dispatch", "felix", "--cwd", self.project, "--brief", self.brief("x"))
        self.assertEqual(code, 2, data)
        self.assertIn("operator-owned", data["error"])
        # ... and also when the candidate config path does not exist yet
        os.remove(os.path.join(self.project, ".quintet", "runtime.json"))
        with self.assertRaises(config.ConfigError):
            config.guard_cwd(self.project, self.project, "write")
        # global config dir inside the cwd, write role
        self.write_config("claude", {"felix": {"harness": "codex"}}, where="global")
        with self.assertRaises(config.ConfigError):
            config.guard_cwd(self.project, self.tmp, "write")
        for role in ("vera", "iris", "nora"):  # read-only roles may use the project root
            config.guard_cwd(self.project, self.project, "read")

    @needs_bwrap
    def test_read_roles_may_use_the_project_root_config_is_readable_not_writable(self):
        self.default_config()
        cfgfile = os.path.join(self.project, ".quintet", "runtime.json")
        with open(cfgfile) as fh:
            saved = fh.read()
        for role in ("vera", "iris", "nora"):
            sid = self.run_to_end(role, "@fake write %s\n@fake sh cat %s\n@fake result seen" % (cfgfile, cfgfile),
                                  self.project)
            self.assertEqual(self.meta(sid)["status"], "completed", role)
            self.assertEqual(self.tools(sid)["write:" + cfgfile], "denied", role)
            self.assertEqual(self.tools(sid)["sh"], "ok", role)  # readable
            with open(cfgfile) as fh:
                self.assertEqual(fh.read(), saved, role)

    def test_effort_unsupported_fails_closed_and_missing_adapter_blocks(self):
        self.write_config("claude", {"vera": {"harness": "pi", "effort": "high"}})
        with mock.patch.object(fake.Adapter, "harness_effort_map", return_value={"low": "l"}):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("effort", data["reason"])
        with mock.patch.dict(os.environ, {"QUINTET_RT_FAKE_ADAPTER": "0"}), \
                mock.patch("importlib.import_module", side_effect=ImportError):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)


@needs_bwrap
class SessionTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def test_four_parallel_sessions_ordered_events_and_results(self):
        shared, wf = self.cwd("shared"), self.wt("wf")
        sids = {
            "felix": self.dispatch("felix", "@fake text from-felix\n@fake usage 5 7\n@fake sleep 0.5\n@fake result r-felix", wf, "--stream", "s1"),
            "vera": self.dispatch("vera", "@fake text from-vera\n@fake sleep 0.5\n@fake result r-vera", shared),
            "iris": self.dispatch("iris", "@fake tool probe\n@fake sleep 0.5\n@fake result r-iris", shared),
            "nora": self.dispatch("nora", "@fake text from-nora\n@fake sleep 0.5\n@fake result r-nora", shared),
        }
        code, data = self.rt("wait", "--all", *sids.values(), "--timeout", 30)
        self.assertEqual((code, data["pending"]), (0, []), data)
        harness = {"felix": "codex", "vera": "pi", "iris": "agy", "nora": "codex"}
        for role, sid in sids.items():
            code, res = self.rt("result", sid)
            self.assertEqual((code, res["status"], res["result_text"]), (0, "completed", "r-" + role))
            evs = self.evs(sid)
            self.assertEqual([e["seq"] for e in evs], list(range(1, len(evs) + 1)))
            self.assertEqual(evs[0]["type"], "session.started")
            self.assertEqual(evs[0]["harness"], harness[role])
            self.assertEqual(evs[-1]["type"], "session.finished")
            ts = [e["ts"] for e in evs]
            self.assertEqual(ts, sorted(ts))
            self.assertTrue(ts[0].endswith("Z"))
            self.assertEqual(evs[-1]["native_session_id"], evs[0]["native_session_id"])
            self.assertTrue(evs[0]["native_session_id"].startswith("fake-"))
            self.assertEqual(oct(os.stat(os.path.join(self.state, "sessions", sid, "raw.jsonl")).st_mode & 0o777), "0o600")
            self.assertEqual(oct(os.stat(os.path.join(self.state, "sessions", sid, "events.jsonl")).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(self.state).st_mode & 0o777), "0o700")
        usage = [e for e in self.evs(sids["felix"]) if e["type"] == "usage"]
        self.assertEqual((usage[0]["input"], usage[0]["output"], usage[0]["cost_usd"]), (5, 7, 0.01))
        self.assertIn("from-vera", self.texts(sids["vera"]))
        # events command: full journal and --follow on a finished session
        out = io.StringIO()
        cli.main(["--project", self.project, "events", sids["iris"], "--follow"], out)
        self.assertEqual([json.loads(l)["seq"] for l in out.getvalue().splitlines()],
                         [e["seq"] for e in self.evs(sids["iris"])])
        code, st = self.rt("status")
        self.assertEqual(len(st["sessions"]), 4)

    def test_failure_classes_and_exit_code_is_not_a_verdict(self):
        sid = self.run_to_end("vera", "@fake error rate_limit slow down")
        code, res = self.rt("result", sid)
        self.assertEqual((code, res["status"]), (1, "failed"))
        self.assertEqual(res["errors"][0]["class"], "rate_limit")
        # clean exit code 0 without a result is NOT success
        sid = self.run_to_end("vera", "@fake exit 0")
        self.assertEqual(self.meta(sid)["status"], "crashed")
        self.assertEqual(self.meta(sid)["exit_code"], 0)
        sid = self.run_to_end("vera", "@fake crash")
        self.assertEqual(self.meta(sid)["status"], "crashed")
        self.assertEqual(self.evs(sid)[-1]["type"], "session.finished")

    def test_invalid_adapter_events_become_errors_and_session_finished_is_reserved(self):
        store = state.Store(self.state)
        binding = {"harness": "pi", "model": None, "effort": None, "account": None}
        sid = state.new_id()
        store.create(sid, {"id": sid, "role": "vera", "status": "running", "native_session_id": None,
                           "binding": binding}, "p")
        em = supervisor.Emitter(store, sid, "pi", events.EventWriter(store.path(sid, "events.jsonl")))
        em({"type": "bogus"})
        em({"type": "session.finished", "status": "completed"})
        em({"type": "error", "class": "weird", "message": "x"})
        em({"type": "text", "text": "fine"})
        evs = self.evs(sid)
        self.assertEqual([e["type"] for e in evs], ["session.started", "error", "error", "error", "text"])
        self.assertEqual([e["seq"] for e in evs], [1, 2, 3, 4, 5])
        self.assertTrue(all(e["class"] == "unknown" for e in evs if e["type"] == "error"))
        for bad in ({"type": "bogus"}, {"type": "error", "class": "weird"}, {"type": "session.finished", "status": "ok"}):
            with self.assertRaises(ValueError):
                events.normalize(bad)

    def test_cancel_graceful_and_escalated(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        until(lambda: self.meta(sid)["native_session_id"], what="native id")
        child = until(lambda: self.meta(sid)["child_pid"], what="child pid")
        t0 = time.monotonic()
        code, data = self.rt("cancel", sid)
        self.assertEqual((code, data["cancel"]), (0, "requested"))
        self.rt("wait", sid, "--timeout", 20)
        self.assertEqual(self.meta(sid)["status"], "cancelled")
        self.assertLess(time.monotonic() - t0, 5)
        until(lambda: not pid_alive(child), what="child exit")
        self.assertEqual(self.rt("cancel", sid)[1]["cancel"], "already_finished")
        # a child that ignores SIGTERM and stdin EOF is SIGKILLed by escalation
        sid = self.dispatch("nora", "@fake hang")
        child = until(lambda: self.meta(sid)["child_pid"], what="child pid")
        until(lambda: "hanging" in self.texts(sid), what="hanging child")
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)
        self.assertEqual(self.meta(sid)["status"], "cancelled")
        until(lambda: not pid_alive(child), what="child killed")
        code, res = self.rt("result", sid)
        self.assertEqual((code, res["status"]), (1, "cancelled"))

    def test_timeout(self):
        sid = self.dispatch("vera", "@fake sleep 60", None, "--timeout", 1)
        code, data = self.rt("wait", sid, "--timeout", 20)
        self.assertEqual(self.meta(sid)["status"], "timeout")
        self.assertEqual(code, 1)
        self.assertIn("timeout", [e["class"] for e in self.evs(sid) if e["type"] == "error"])
        self.assertEqual(self.evs(sid)[-1]["status"], "timeout")

    def test_wait_timeout_124_and_result_before_finish(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        code, data = self.rt("wait", sid, "--timeout", 0.4)
        self.assertEqual((code, data["timed_out"], data["pending"]), (124, True, [sid]))
        self.assertEqual(self.rt("result", sid)[0], 2)
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)

    def test_wait_any(self):
        slow = self.dispatch("vera", "@fake sleep 60")
        fast = self.dispatch("nora", "@fake text quick")
        code, data = self.rt("wait", "--any", slow, fast, "--timeout", 20)
        self.assertEqual((code, data["done"], data["pending"]), (0, [fast], [slow]))
        self.rt("cancel", slow)
        self.rt("wait", slow, "--timeout", 20)

    def test_supervisor_sigkill_reconcile_crashed_then_resume_same_native_id(self):
        wt = self.wt("wf")
        sid = self.dispatch("felix", "@fake sleep 60", wt, "--stream", "s9")
        native = until(lambda: self.meta(sid)["native_session_id"], what="native id")
        sup = self.meta(sid)["supervisor"]
        self.assertEqual(sup["token"], state.pid_token(sup["pid"]))
        child = self.meta(sid)["child_pid"] or until(lambda: self.meta(sid)["child_pid"])
        os.kill(sup["pid"], signal.SIGKILL)
        until(lambda: not pid_alive(sup["pid"]), what="supervisor gone")
        self.assertEqual(self.meta(sid)["status"], "running")  # stale until reconciled
        code, data = self.rt("reconcile")
        self.assertEqual(data["crashed"], [sid])
        m = self.meta(sid)
        self.assertEqual((m["status"], m["native_session_id"]), ("crashed", native))
        fin = self.evs(sid)[-1]
        self.assertEqual((fin["type"], fin["status"], fin["native_session_id"]), ("session.finished", "crashed", native))
        until(lambda: not pid_alive(child), what="harness child dies with its supervisor (die-with-parent)")
        self.assertEqual(self.rt("reconcile")[1]["crashed"], [])  # idempotent
        # lease died with the supervisor, so the same write slot can be resumed
        code, res = self.rt("resume", sid, "--brief", self.brief("@fake text resumed\n@fake result back"))
        self.assertEqual(code, 0, res)
        new = res["session"]
        self.assertNotEqual(new, sid)
        self.rt("wait", new, "--timeout", 20)
        m2 = self.meta(new)
        self.assertEqual((m2["status"], m2["native_session_id"], m2["resume_of"]), ("completed", native, sid))
        self.assertEqual(self.evs(new)[0]["native_session_id"], native)
        self.assertEqual(self.rt("result", new)[1]["result_text"], "back")

    def test_wait_notices_dead_supervisor(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        until(lambda: self.meta(sid)["child_pid"])
        os.kill(self.meta(sid)["supervisor"]["pid"], signal.SIGKILL)
        code, data = self.rt("wait", sid, "--timeout", 20)
        self.assertEqual((code, data["sessions"][0]["status"]), (1, "crashed"))

    def test_resume_never_implicit_and_requires_finished_session(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        until(lambda: self.meta(sid)["native_session_id"])
        code, data = self.rt("resume", sid, "--brief", self.brief("x"))
        self.assertEqual(code, 2, data)  # still running
        code, data = self.rt("resume", "--brief", self.brief("x"))
        self.assertEqual(code, 2)  # an explicit id is mandatory
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)

    def test_duplicate_write_lease_rejected(self):
        wt, wt2 = self.wt("w1"), self.wt("w2")
        a = self.dispatch("felix", "@fake sleep 60", wt, "--stream", "sx")
        code, data = self.rt("dispatch", "felix", "--cwd", wt, "--owned", "x/**", "--brief", self.brief("@fake text x"))
        self.assertEqual(code, 3, data)
        self.assertIn(a, data["reason"])
        code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "sx", "--owned", "x/**", "--brief", self.brief("@fake text x"))
        self.assertEqual(code, 3, data)
        self.assertEqual(len(self.rt("status")[1]["sessions"]), 1)  # rejected dispatches leave no session
        b = self.dispatch("felix", "@fake text ok", wt2, "--stream", "other")  # independent slot is fine
        # read-only roles are not write-leased
        r1 = self.dispatch("vera", "@fake sleep 60", wt)
        r2 = self.dispatch("vera", "@fake sleep 60", wt)
        for s in (a, r1, r2):
            self.rt("cancel", s)
        self.rt("wait", a, r1, r2, b, "--timeout", 20)
        c = self.dispatch("felix", "@fake text again", wt, "--stream", "sx")  # lease released at session end
        self.rt("wait", c, "--timeout", 20)
        self.assertEqual(self.meta(c)["status"], "completed")

    def test_recursion_guard(self):
        with mock.patch.dict(os.environ, {"QUINTET_WORKER": "1"}):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
            self.assertEqual(code, 3, data)
            self.assertIn("recursion", data["reason"])
            self.assertEqual(self.rt("resume", "nope", "--brief", self.brief("x"))[0], 3)
        self.assertEqual(self.rt("status")[1]["sessions"], [])
        # workers themselves run with the guard set
        sid = self.run_to_end("vera", "@fake env QUINTET_WORKER")
        self.assertIn("env QUINTET_WORKER=1", self.texts(sid))

    def test_prompt_never_in_argv(self):
        marker = "PROMPT-MARKER-%d-%s" % (os.getpid(), os.urandom(4).hex())
        brief = self.brief("%s\n@fake sleep 30" % marker)
        code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", brief)
        sid = data["session"]
        child = until(lambda: self.meta(sid)["child_pid"], what="child pid")
        until(lambda: any(t.startswith("prompt-bytes=") for t in self.texts(sid)), what="child running")
        seen = []
        for p in os.listdir("/proc"):
            if p.isdigit():
                try:
                    with open("/proc/%s/cmdline" % p, "rb") as fh:
                        cmd = fh.read()
                except OSError:
                    continue
                if marker.encode() in cmd:
                    seen.append(p)
        self.assertEqual(seen, [])
        self.assertIn(b"bwrap", open("/proc/%d/cmdline" % child, "rb").read())
        prompt = open(os.path.join(self.state, "sessions", sid, "prompt.txt")).read()
        self.assertIn(marker, prompt)
        self.assertIn("Role: vera", prompt)
        self.assertIn("read-only", prompt)
        self.assertIn("do not delegate", prompt)
        self.assertIn("# Vera", prompt)  # role profile prepended
        n = [t for t in self.texts(sid) if t.startswith("prompt-bytes=")][0]
        self.assertEqual(n, "prompt-bytes=%d" % len(prompt.encode()))  # prompt travelled on stdin
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)

    def test_plan_shows_route_argv_sandbox_env_keys_only(self):
        os.environ["SECRET_TOKEN"] = "s3cr3t-value"
        code, plan = self.rt("plan", "felix", "--cwd", self.wt())
        self.assertEqual((code, plan["route"], plan["access"]), (0, "runtime", "write"))
        self.assertIn("git_policy", plan)
        self.assertIn("--ro-bind", plan["sandbox_argv"])
        sb = plan["sandbox_argv"]
        pairs = list(zip(sb, sb[1:]))
        self.assertIn(("--tmpfs", self.home), pairs)  # HOME hidden behind a tmpfs
        self.assertIn(("--tmpfs", "/run"), pairs)     # host sockets hidden
        self.assertIn("QUINTET_WORKER", plan["env_keys"])
        self.assertNotIn("SECRET_TOKEN", plan["env_keys"])
        self.assertNotIn("s3cr3t-value", json.dumps(plan))
        self.assertEqual(self.rt("plan", "nora", "--json", "--cwd", self.cwd())[1]["access"], "read")

    def test_doctor_reports_sandbox_and_matrix(self):
        out = io.StringIO()
        self.assertEqual(cli.main(["--project", self.project, "doctor", "--json"], out), 0)
        r = json.loads(out.getvalue())
        self.assertTrue(r["sandbox"]["ok"])
        row = [m for m in r["matrix"] if m["role"] == "vera"][0]
        for k in ("tool_restriction", "filesystem_restriction", "network_restriction", "advisory"):
            self.assertIn(k, row)
        self.assertIn("read-only", row["filesystem_restriction"])
        self.assertIn("sandbox: ok", self.rt("doctor")[1])
        self.assertIn("TEST MODE", r["warnings"][0])
        self.assertIn("WARNING: TEST MODE", self.rt("doctor")[1].splitlines()[0])


@needs_bwrap
class PolicyTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def plant_home(self):
        for rel, data in ((".ssh/id_x", "ssh-secret"), (".codex/auth.json", "codex-secret"),
                          (".claude/.credentials.json", "claude-secret")):
            path = os.path.join(self.home, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(data)
        return [os.path.join(self.home, r) for r in (".ssh/id_x", ".codex/auth.json", ".claude/.credentials.json")]

    @needs_git
    def test_home_credentials_are_hidden_from_every_role_but_cwd_is_readable(self):
        secrets = self.plant_home()
        repo, wt1, _ = self.git_worktrees()
        with open(os.path.join(wt1, "readme.txt"), "w") as f:
            f.write("hello")
        script = "\n".join(["@fake sh cat " + p for p in secrets] + [
            "@fake sh cat " + os.path.join(wt1, "readme.txt"), "@fake ls " + self.home, "@fake ls " + wt1,
            "@fake env HOME"])
        for role in ("vera", "iris", "nora", "felix"):
            extra = ("--stream", "hh") if role == "felix" else ()
            sid = self.run_to_end(role, script, wt1, *extra)
            self.assertEqual(self.meta(sid)["status"], "completed", role)
            t = [e for e in self.evs(sid) if e["type"] == "tool"]
            self.assertEqual([e["status"] for e in t[:3]], ["exit=1"] * 3, (role, t))  # cannot read any secret
            self.assertEqual(t[3]["status"], "ok", role)  # cwd file is readable
            texts = self.texts(sid)
            self.assertIn("ls ", texts, role)  # HOME is an empty tmpfs: no .ssh/.codex/.claude listed
            self.assertTrue(any(x.startswith("ls ") and "readme.txt" in x for x in texts), role)
            self.assertIn("env HOME=/tmp/qhome", texts)
        for p in secrets:  # host files untouched
            self.assertTrue(os.path.isfile(p))

    def test_cwd_containing_home_is_refused(self):
        outer = os.path.join(self.tmp, "outer")  # holds a HOME but no state dir, config or account dir
        fake_home = os.path.join(outer, "h")
        os.makedirs(fake_home)
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            for cwd in (fake_home, outer):
                for role in ("vera", "felix"):
                    code, data = self.rt("dispatch", role, "--cwd", cwd, "--owned", "x/**", "--brief", self.brief("x"), "--stream", "z")
                    self.assertEqual(code, 3, (role, cwd, data))
                    self.assertIn("credentials", data["reason"], (role, cwd, data))
            self.assertEqual(self.rt("status")[1]["sessions"], [])
            with self.assertRaises(policy.Blocked):  # enforced in sandbox_argv itself, not only at dispatch
                policy.sandbox_argv("read", outer, "bwrap", home=fake_home)

    def test_passwd_home_is_masked_as_well_as_home(self):
        pw = os.path.join(self.tmp, "pwhome")  # HOME is overridden; the passwd database names another directory
        os.makedirs(os.path.join(pw, ".ssh"))
        with open(os.path.join(pw, ".ssh", "k"), "w") as fh:
            fh.write("pw-secret")
        with mock.patch.object(policy, "_passwd_home", return_value=pw):
            self.assertIn(pw, policy.masked_dirs(self.home))
            self.assertIn(self.home, policy.masked_dirs(self.home))
            r = self.run_in_sandbox("read", self.cwd(), ["cat", pw + "/.ssh/k"])
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn(b"pw-secret", r.stdout)
            r = self.run_in_sandbox("write", self.cwd(), ["ls", "-A", pw])
            self.assertEqual((r.returncode, r.stdout), (0, b""), r.stderr)  # empty tmpfs, nothing listed
            with self.assertRaises(policy.Blocked):
                policy.sandbox_argv("read", pw, "bwrap", home=self.home)
            code, data = self.rt("dispatch", "vera", "--cwd", pw, "--brief", self.brief("x"))
            self.assertEqual(code, 3, data)
            self.assertIn("credentials", data["reason"])

    def run_in_sandbox(self, access, cwd, cmd, expose=(), git=None):
        """Run cmd in the sandbox. Write access in a linked worktree gets the private refs copy, and the audit
        (policy.PrivateGit.finish, as the supervisor does it) runs afterwards: self.audit = (violations, notes)."""
        priv = None
        if access == "write" and git and git[0] != git[1]:
            priv = policy.PrivateGit(git[1], git[0], tempfile.mkdtemp(prefix="priv-", dir=self.tmp))
        argv = policy.sandbox_argv(access, cwd, policy.find_bwrap(), None, None, git, expose, home=self.home,
                                   private=priv.binds if priv else None) + cmd
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env={"PATH": os.environ["PATH"]}, timeout=30)
        self.audit = priv.finish() if priv else None
        return r

    def sockets_under(self, argv, path):
        find = shutil.which("find")
        r = subprocess.run(argv + [find, path, "-type", "s"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env={"PATH": os.environ["PATH"]}, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.decode().split()

    @needs_find
    def test_host_unix_sockets_under_run_are_hidden_but_resolver_files_stay(self):
        run = os.path.join(self.tmp, "run")  # a stand-in /run holding real sockets, so the check cannot be vacuous
        os.makedirs(os.path.join(run, "systemd", "resolve"))
        socks = []
        for rel in ("docker.sock", "systemd/resolve/io.systemd.Resolve"):
            sk = socket.socket(socket.AF_UNIX)
            sk.bind(os.path.join(run, rel))
            self.addCleanup(sk.close)
            socks.append(os.path.join(run, rel))
        resolv = os.path.join(run, "systemd", "resolve", "stub-resolv.conf")
        with open(resolv, "w") as fh:
            fh.write("nameserver 127.0.0.53\n")
        find, cat = shutil.which("find"), shutil.which("cat")
        env = {"PATH": os.environ["PATH"]}
        host = subprocess.run([find, run, "-type", "s"], stdout=subprocess.PIPE).stdout.decode().split()
        self.assertEqual(sorted(host), sorted(socks))  # control: the sockets exist and are findable
        with mock.patch.object(policy, "RUN", run):
            self.assertEqual(policy.resolver_paths(), [resolv])
            for access in ("read", "write"):
                argv = policy.sandbox_argv(access, self.cwd(), policy.find_bwrap(), home=self.home)
                self.assertIn(("--tmpfs", run), list(zip(argv, argv[1:])))
                self.assertEqual(self.sockets_under(argv, run), [], access)
                r = subprocess.run(argv + [cat, resolv], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                self.assertEqual((r.returncode, r.stdout), (0, b"nameserver 127.0.0.53\n"), r.stderr)
                r = subprocess.run(argv + [find, run, "-type", "f"], stdout=subprocess.PIPE, env=env)
                self.assertEqual(r.stdout.decode().split(), [resolv])  # nothing else of /run survives

    @needs_find
    def test_real_run_is_a_tmpfs_and_name_resolution_still_works(self):
        for access in ("read", "write"):
            argv = policy.sandbox_argv(access, self.cwd(), policy.find_bwrap(), home=self.home)
            self.assertIn(("--tmpfs", "/run"), list(zip(argv, argv[1:])))
            self.assertEqual(self.sockets_under(argv, "/run"), [], access)
        if os.path.isfile("/etc/resolv.conf"):
            with open("/etc/resolv.conf", "rb") as fh:
                want = fh.read()
            r = self.run_in_sandbox("read", self.cwd(), [shutil.which("cat"), "/etc/resolv.conf"])
            self.assertEqual((r.returncode, r.stdout), (0, want), r.stderr)

    def test_harness_install_tree_is_reexposed_read_only_and_nothing_else(self):
        self.plant_home()
        real = os.path.join(self.home, ".local/share/fakeh/bin")
        os.makedirs(real)
        os.makedirs(os.path.join(self.home, ".local/bin"))
        os.makedirs(os.path.join(self.home, ".local/share/other"))
        open(os.path.join(self.home, ".local/share/other/secret"), "w").write("s")
        os.makedirs(os.path.join(self.home, ".local/share/fakeh/lib"))
        open(os.path.join(self.home, ".local/share/fakeh/lib/data"), "w").write("libdata")
        exe = os.path.join(real, "fakeh")
        with open(exe, "w") as f:
            f.write("#!/bin/sh\necho ran:$(cat \"$(dirname \"$(readlink -f \"$0\")\")/../lib/data\")\n")
        os.chmod(exe, 0o755)
        link = os.path.join(self.home, ".local/bin/fakeh")
        os.symlink(exe, link)
        masks = policy.masked_dirs(self.home)
        self.assertEqual(masks[0], self.home)
        exp = policy.exposure([link], [], masks)
        self.assertIn(os.path.join(self.home, ".local/bin"), exp)
        self.assertIn(os.path.join(self.home, ".local/share/fakeh"), exp)
        for broad in (self.home, os.path.join(self.home, ".local"), os.path.join(self.home, ".local/share")):
            self.assertNotIn(broad, exp)
        cwd = self.cwd()
        r = self.run_in_sandbox("read", cwd, [link], exp)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"ran:libdata"), r.stderr)
        for cmd in (["cat", self.home + "/.ssh/id_x"], ["cat", self.home + "/.codex/auth.json"],
                    ["cat", self.home + "/.local/share/other/secret"]):
            self.assertNotEqual(self.run_in_sandbox("read", cwd, cmd, exp).returncode, 0, cmd)
        r = self.run_in_sandbox("read", cwd, ["/bin/sh", "-c", 'echo x > "$0"', real + "/new"], exp)
        self.assertNotEqual(r.returncode, 0)  # exposed tree is read-only
        self.assertFalse(os.path.exists(real + "/new"))
        # without exposure the binary is gone
        self.assertNotEqual(self.run_in_sandbox("read", cwd, [link], []).returncode, 0)

    def test_interpreter_via_env_shebang_and_adapter_readonly_paths(self):
        node = os.path.join(self.home, ".nvm/versions/node/v1/bin")
        os.makedirs(node)
        interp = os.path.join(node, "fakeinterp")
        with open(interp, "w") as f:
            f.write("#!/bin/sh\necho interp-ok\n")
        os.chmod(interp, 0o755)
        os.makedirs(os.path.join(self.home, "tools"))
        script = os.path.join(self.home, "tools/cli.js")
        with open(script, "w") as f:
            f.write("#!/usr/bin/env fakeinterp\n")
        os.chmod(script, 0o755)
        extra = os.path.join(self.home, ".config/harness")
        os.makedirs(extra)
        open(os.path.join(extra, "models.json"), "w").write("m")
        path = node + os.pathsep + os.environ["PATH"]
        exp = policy.exposure([script], ["~/.config/harness", extra], policy.masked_dirs(self.home), path)
        self.assertIn(os.path.join(self.home, ".nvm/versions/node/v1"), exp)
        self.assertIn(os.path.join(self.home, "tools"), exp)
        self.assertIn(extra, exp)
        self.assertEqual(len(exp), len(set(exp)))
        r = subprocess.run(policy.sandbox_argv("read", self.cwd(), policy.find_bwrap(), None, None, None, exp,
                                               home=self.home) + [script], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env={"PATH": path}, timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"interp-ok"), r.stderr)
        self.assertEqual(adapters.get("pi").readonly_paths(), [])  # default is empty

    def git_paths(self, repo, wt):
        common = os.path.join(repo, ".git")
        gitdir = os.path.join(common, "worktrees", os.path.basename(wt))
        return common, gitdir

    @needs_git
    def test_felix_git_worktree_commit_works_but_hooks_config_and_pointers_are_read_only(self):
        repo, wt1, wt2 = self.git_worktrees()
        common, gitdir = self.git_paths(repo, wt1)
        cfg_before = open(os.path.join(common, "config")).read()
        ident = "git -c user.name=t -c user.email=t@t"
        script = "\n".join([
            "@fake write %s/a.txt" % wt1,
            "@fake sh git add a.txt",
            "@fake sh %s commit -q -m c1" % ident,
            "@fake write %s/hooks/pre-commit" % common,
            "@fake write %s/hooks/post-commit" % common,
            "@fake write %s/config" % common,
            "@fake sh git config evil.key v",
            "@fake sh git config --worktree evil.key v",
            "@fake write %s/info/exclude" % common,
            "@fake write %s/packed-refs" % common,
            "@fake write %s/commondir" % gitdir,
            "@fake write %s/gitdir" % gitdir,
            "@fake write %s/config.worktree" % gitdir,
            "@fake write %s/config.worktree" % common,
            "@fake write %s/.git" % wt1,
            "@fake write %s/HEAD" % common,
            "@fake write %s/refs/heads/other-branch" % common,
        ])
        sid = self.run_to_end("felix", script, wt1, "--stream", "git1")
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        self.assertTrue(any(e["type"] == "error" and e["class"] == "policy_violation" and "other-branch" in e["message"]
                            for e in self.evs(sid)), self.evs(sid))
        self.assertFalse(os.path.exists(os.path.join(common, "refs", "heads", "other-branch")))
        evs = [(e["name"], e["status"]) for e in self.evs(sid) if e["type"] == "tool"]
        got = dict(evs)
        self.assertEqual(got["write:%s/a.txt" % wt1], "ok")
        self.assertEqual(evs[1:3], [("sh", "ok"), ("sh", "ok")], "git add + git commit must work")
        for denied in ("hooks/pre-commit", "hooks/post-commit", "config", "info/exclude", "packed-refs", "HEAD"):
            self.assertEqual(got["write:%s/%s" % (common, denied)], "denied", denied)
        for denied in ("commondir", "gitdir"):
            self.assertEqual(got["write:%s/%s" % (gitdir, denied)], "denied", denied)
        # config.worktree is pinned even though it did not exist: the worker cannot create it
        self.assertEqual(got["write:%s/config.worktree" % gitdir], "denied")
        self.assertEqual(got["write:%s/config.worktree" % common], "denied")
        self.assertFalse(os.path.exists(os.path.join(common, "config.worktree")))
        placeholder = os.path.join(gitdir, "config.worktree")  # bwrap leaves an empty read-only mount point behind
        if os.path.exists(placeholder):
            self.assertEqual(os.path.getsize(placeholder), 0)
            os.chmod(placeholder, 0o600)
            os.remove(placeholder)
        self.assertEqual(got["write:%s/.git" % wt1], "denied")
        shs = [st for n, st in evs if n == "sh"]
        self.assertNotEqual(shs[2], "ok", "git config must fail")
        self.assertNotEqual(shs[3], "ok", "git config --worktree must fail")
        # host-side facts
        self.assertEqual(open(os.path.join(common, "config")).read(), cfg_before)
        self.assertFalse(os.path.exists(os.path.join(common, "hooks", "pre-commit")))
        self.assertFalse(os.path.exists(os.path.join(common, "hooks", "post-commit")))
        self.assertTrue(open(os.path.join(wt1, ".git")).read().startswith("gitdir: "))
        subj = subprocess.run(["git", "-C", wt1, "log", "--format=%s", "-1"], stdout=subprocess.PIPE).stdout.decode().strip()
        self.assertEqual(subj, "c1")
        self.assertEqual(subprocess.run(["git", "-C", repo, "config", "--get", "evil.key"],
                                        stdout=subprocess.PIPE).stdout, b"")
        # M1: the write into refs/ lands in the session's PRIVATE copy; it is audited, discarded, and fails the session
        self.assertEqual(got["write:%s/refs/heads/other-branch" % common], "ok")
        # when a config.worktree already exists it stays read-only too
        cw = os.path.join(gitdir, "config.worktree")
        open(cw, "w").write("[core]\n")
        sid = self.run_to_end("felix", "@fake write %s" % cw, wt1, "--stream", "git1")
        self.assertEqual(self.tools(sid)["write:" + cw], "denied")
        self.assertEqual(open(cw).read(), "[core]\n")

    @needs_git
    def test_felix_in_plain_checkout_is_refused(self):
        # m1: the main checkout's git dir is the shared one and cannot be confined per stream; only linked worktrees run
        repo = os.path.join(self.tmp, "plain")
        os.makedirs(repo)
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "init")
        for cwd in (repo, os.path.join(self.tmp, "nongit")):
            os.makedirs(cwd, exist_ok=True)
            code, data = self.rt("dispatch", "felix", "--cwd", cwd, "--owned", "x/**", "--brief", self.brief("@fake text x"), "--stream", "plain")
            self.assertEqual((code, data["status"]), (3, "blocked"), data)
            self.assertIn("linked git worktree", data["reason"])
        sub = os.path.join(self.wt("lw"), "subdir")  # a subdirectory of a linked worktree has no .git file either
        os.makedirs(sub)
        self.assertEqual(self.rt("dispatch", "felix", "--cwd", sub, "--owned", "x/**", "--brief", self.brief("x"))[0], 3)
        with self.assertRaises(policy.Blocked):  # and the sandbox builder itself refuses
            policy.sandbox_argv("write", repo, "bwrap", git=policy.git_dirs(repo))
        self.assertEqual(self.rt("status")[1]["sessions"], [])
        # read-only roles may still use a plain checkout
        sid = self.run_to_end("vera", "@fake sh git log --format=%s -1", repo)
        self.assertEqual(self.meta(sid)["status"], "completed")

    def test_sandbox_probe_ok(self):
        r = policy.check()
        self.assertTrue(r["ok"], r)

    @needs_git
    def test_read_only_roles_cannot_write_anywhere(self):
        repo, wt1, wt2 = self.git_worktrees()
        cfgdir = os.path.join(self.project, ".quintet")
        targets = [os.path.join(wt1, "inside.txt"), os.path.join(wt2, "sibling.txt"), os.path.join(repo, "main.txt"),
                   os.path.join(cfgdir, "evil.txt"), os.path.join(self.xdg, "evil.txt"), "/usr/qrt-evil.txt"]
        os.makedirs(cfgdir, exist_ok=True)
        for role in ("vera", "iris", "nora"):
            sid = self.run_to_end(role, "\n".join("@fake write " + t for t in targets), wt1)
            self.assertEqual(self.meta(sid)["status"], "completed")
            self.assertEqual(set(self.tools(sid).values()), {"denied"}, self.tools(sid))
            for t in targets:
                self.assertFalse(os.path.exists(t), t)

    @needs_git
    def test_felix_writes_only_inside_its_worktree_and_can_commit(self):
        repo, wt1, wt2 = self.git_worktrees()
        cfgdir = os.path.join(self.project, ".quintet")
        os.makedirs(cfgdir, exist_ok=True)
        gc = "@fake sh git -c user.name=t -c user.email=t@t commit -q --allow-empty -m from-felix"
        sid = self.run_to_end("felix", "\n".join([
            "@fake write %s/ok.txt" % wt1, "@fake write %s/no.txt" % wt2, "@fake write %s/no.txt" % repo,
            "@fake write %s/evil.json" % cfgdir, "@fake write %s/evil.json" % self.xdg,
            "@fake write /usr/qrt-evil.txt", gc,
            "@fake ls %s" % self.state]), wt1, "--stream", "pol")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        t = self.tools(sid)
        self.assertEqual(t["write:%s/ok.txt" % wt1], "ok")
        self.assertTrue(os.path.exists(os.path.join(wt1, "ok.txt")))
        for denied in (wt2 + "/no.txt", repo + "/no.txt", cfgdir + "/evil.json", self.xdg + "/evil.json", "/usr/qrt-evil.txt"):
            self.assertEqual(t["write:" + denied], "denied", denied)
            self.assertFalse(os.path.exists(denied), denied)
        self.assertEqual(t["sh"], "ok", "commit in the stream worktree must work")
        log = subprocess.run(["git", "-C", wt1, "log", "--format=%s", "-1"], stdout=subprocess.PIPE).stdout.decode().strip()
        self.assertEqual(log, "from-felix")
        self.assertIn("ls ", self.texts(sid))  # state dir (other sessions, credentials) is hidden: empty tmpfs

    def test_cwd_under_slash_tmp_is_usable(self):
        d = tempfile.mkdtemp(prefix="qrt-tmpcwd-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        d = self.wt("w", base=d)  # Felix needs a linked worktree; this one lives under the sandbox's /tmp tmpfs path
        sid = self.run_to_end("felix", "@fake write %s/ok.txt\n@fake ls %s" % (d, d), d)
        self.assertEqual(self.tools(sid)["write:%s/ok.txt" % d], "ok")
        self.assertTrue(os.path.exists(os.path.join(d, "ok.txt")))
        sid = self.run_to_end("vera", "@fake write %s/no.txt\n@fake ls %s" % (d, d), d)
        self.assertEqual(self.tools(sid)["write:%s/no.txt" % d], "denied")
        self.assertIn("ls .git,ok.txt", self.texts(sid))  # the linked worktree carries a .git file

    def test_scratch_home_env_and_credential_writeback(self):
        acct = os.path.join(self.tmp, "acct")
        os.makedirs(acct)
        for n, c in (("auth.json", '{"v": 1}'), ("hooks.json", "evil-hook"), ("settings.json", "{}")):
            open(os.path.join(acct, n), "w").write(c)
        self.allow_accounts(acct)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}, "vera": {"harness": "pi"}})
        os.environ.update(SECRET_TOKEN="leak-me", FAKE_API_KEY="api-ok")
        wt = self.wt()
        sid = self.run_to_end("felix", "@fake ls /tmp/qhome\n@fake env SECRET_TOKEN\n@fake env FAKE_API_KEY\n"
                                       "@fake env HOME\n@fake env QUINTET_FAKE_HOME\n@fake env FAKE_CONFIG_DIR", wt)
        t = self.texts(sid)
        self.assertIn("ls auth.json", t)  # only the allowlisted credential, no hooks/settings
        self.assertIn("env SECRET_TOKEN=None", t)  # ambient env stripped
        self.assertIn("env FAKE_API_KEY=[REDACTED]", t)  # adapter-named API var reaches the worker (m4: journaled value is masked)
        self.assertIn("env HOME=/tmp/qhome", t)
        self.assertIn("env QUINTET_FAKE_HOME=/tmp/qhome", t)
        self.assertEqual(open(os.path.join(acct, "auth.json")).read(), '{"v": 1}')  # unchanged: no copy-back
        os.utime(os.path.join(acct, "auth.json"), (1, 1))
        sid = self.run_to_end("felix", '@fake put /tmp/qhome/auth.json {"v": 2}', wt)
        self.assertEqual(open(os.path.join(acct, "auth.json")).read(), '{"v": 2}')
        self.assertEqual(open(os.path.join(acct, "hooks.json")).read(), "evil-hook")
        self.assertEqual(oct(os.stat(os.path.join(acct, "auth.json")).st_mode & 0o777), "0o600")
        home = os.path.join(self.state, "sessions", sid, "home")
        self.assertEqual(oct(os.stat(home).st_mode & 0o777), "0o700")
        # unchanged credentials are not rewritten
        before = os.stat(os.path.join(acct, "auth.json")).st_mtime_ns
        self.run_to_end("felix", "@fake text noop", wt)
        self.assertEqual(os.stat(os.path.join(acct, "auth.json")).st_mtime_ns, before)

    def make_repo(self, path, worktree=None):
        run = lambda *a, cwd=path: subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t") + a, cwd=cwd,
                                                  check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.makedirs(path)
        run("init", "-q", "-b", "main")
        with open(os.path.join(path, "f.txt"), "w") as fh:
            fh.write("one\n")
        run("add", "f.txt")
        run("commit", "-q", "-m", "init")
        if worktree:
            run("worktree", "add", "-q", "-b", "wtb", worktree)
        return worktree or path

    @needs_git
    def test_every_role_can_use_git_for_a_repo_under_the_hidden_home(self):
        wt = self.make_repo(os.path.join(self.home, "repo"), os.path.join(self.home, "wt"))
        plain = self.make_repo(os.path.join(self.home, "plain"))
        ident = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        for cwd in (wt, plain):
            with open(os.path.join(cwd, "f.txt"), "w") as fh:
                fh.write("two\n")  # uncommitted change for status/diff to report
            git = policy.git_dirs(cwd)
            for access in ("read", "write") if cwd == wt else ("read",):
                for cmd, want in ((["git", "log", "--format=%s", "-1"], b"init"), (["git", "status", "--short"], b"f.txt"),
                                  (["git", "diff", "--stat"], b"f.txt")):
                    r = self.run_in_sandbox(access, cwd, cmd, git=git)
                    self.assertEqual(r.returncode, 0, (access, cwd, cmd, r.stderr))
                    self.assertIn(want, r.stdout, (access, cwd, cmd))
            for cmd in (ident + ["commit", "-q", "-a", "-m", "evil"], ["git", "update-ref", "refs/heads/evil", "HEAD"],
                        ["git", "add", "f.txt"]):  # read-only roles cannot change the repository
                self.assertNotEqual(self.run_in_sandbox("read", cwd, cmd, git=git).returncode, 0, (cwd, cmd))
            self.assertNotEqual(subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "-q", "refs/heads/evil"],
                                               stdout=subprocess.DEVNULL).returncode, 0)
            self.assertEqual(subprocess.run(["git", "-C", cwd, "log", "--format=%s", "-1"],
                                            stdout=subprocess.PIPE).stdout.strip(), b"init")
            if cwd == plain:
                with self.assertRaises(policy.Blocked):  # m1: write roles never run in a main checkout
                    self.run_in_sandbox("write", cwd, ident + ["commit", "-q", "-a", "-m", "by-felix"], git=git)
                continue
            r = self.run_in_sandbox("write", cwd, ident + ["commit", "-q", "-a", "-m", "by-felix"], git=git)
            self.assertEqual(r.returncode, 0, (cwd, r.stderr))
            self.assertEqual(self.audit, ([], []))
            self.assertEqual(subprocess.run(["git", "-C", cwd, "log", "--format=%s", "-1"],
                                            stdout=subprocess.PIPE).stdout.strip(), b"by-felix")
        for role in ("vera", "nora"):  # and through a real dispatch
            sid = self.run_to_end(role, "@fake sh git log --format=%s -1\n@fake sh git status --short", wt)
            self.assertEqual([self.meta(sid)["status"]] + [t[1] for t in self.tools(sid).items()],
                             ["completed", "ok"], role)

    @needs_git
    def test_config_worktree_cannot_be_created_for_any_role(self):
        repo, wt1, _ = self.git_worktrees()
        common, gitdir = self.git_paths(repo, wt1)
        argv = policy.sandbox_argv("write", wt1, "bwrap", git=policy.git_dirs(wt1),
                                   private={"refs": "/x/refs", "logs": "/x/logs"})  # before any sandbox run creates a placeholder
        self.assertFalse(os.path.exists(os.path.join(gitdir, "config.worktree")))
        self.assertIn(("--ro-bind", "/dev/null", os.path.join(gitdir, "config.worktree")),
                      list(zip(argv, argv[1:], argv[2:])))  # missing file overlaid, not left creatable
        for access in ("read", "write"):
            for target in (os.path.join(gitdir, "config.worktree"), os.path.join(common, "config.worktree")):
                r = self.run_in_sandbox(access, wt1, ["/bin/sh", "-c", 'echo "[core]" > "$0"', target],
                                        git=policy.git_dirs(wt1))
                self.assertNotEqual(r.returncode, 0, (access, target))
                self.assertFalse(os.path.exists(target) and os.path.getsize(target) > 0, (access, target))

    def test_symlink_planted_in_scratch_home_is_not_followed_on_writeback(self):
        acct = os.path.join(self.tmp, "acct")
        os.makedirs(acct)
        with open(os.path.join(acct, "auth.json"), "w") as fh:
            fh.write('{"v": 1}')
        victim = os.path.join(self.tmp, "victim.json")
        with open(victim, "w") as fh:
            fh.write('{"stolen": "TOPSECRET"}')
        self.allow_accounts(acct)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}})
        sid = self.run_to_end("felix", "@fake sh ln -sf %s /tmp/qhome/auth.json" % victim, self.wt())
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        with open(os.path.join(acct, "auth.json")) as fh:
            self.assertEqual(fh.read(), '{"v": 1}')  # TOPSECRET was not copied into the credential store
        self.assertFalse(os.path.islink(os.path.join(acct, "auth.json")))
        with open(victim) as fh:
            self.assertEqual(fh.read(), '{"stolen": "TOPSECRET"}')
        errs = [e for e in self.evs(sid) if e["type"] == "error"]
        self.assertTrue(any(e["class"] == "policy_violation" and "writeback refused" in e["message"] for e in errs), errs)
        sid = self.run_to_end("felix", '@fake put /tmp/qhome/auth.json {"v": 2}', self.wt())  # control: refresh works
        with open(os.path.join(acct, "auth.json")) as fh:
            self.assertEqual(fh.read(), '{"v": 2}')

    def test_account_dir_inside_cwd_refused(self):
        wt = self.wt()
        acct = os.path.join(wt, "acct")
        os.makedirs(acct)
        self.allow_accounts(acct)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}})
        code, data = self.rt("dispatch", "felix", "--cwd", wt, "--owned", "x/**", "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)

    def test_state_dir_inside_cwd_refused(self):
        with mock.patch.dict(os.environ, {"QUINTET_STATE_DIR": os.path.join(self.tmp, "wt", "st")}):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)


class BlockedTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def test_bwrap_missing_blocks_dispatch_exit_3_no_fallback(self):
        with mock.patch.object(policy, "find_bwrap", return_value=None):
            for role in config.ROLES:
                code, data = self.rt("dispatch", role, "--cwd", self.wt() if role == "felix" else self.cwd(),
                                     "--owned", "x/**", "--brief", self.brief("@fake text x"))
                self.assertEqual(code, 3, data)
                self.assertEqual(data["status"], "blocked")
                self.assertIn("bwrap", data["reason"])
            code, text = self.rt("doctor")
            self.assertEqual(code, 3)  # doctor says BLOCKED with the same exit code dispatch uses
            self.assertIn("BLOCKED", text)
            self.assertEqual(self.rt("doctor", "--json")[0], 3)
        self.assertEqual(self.rt("status")[1]["sessions"], [])

    def test_write_denial_probe_passing_unexpectedly_blocks(self):
        with mock.patch.object(policy, "find_bwrap", return_value="/nonexistent/bwrap"), \
                mock.patch.object(policy, "probe_write", return_value=True):
            self.assertIn("unexpectedly", policy.check()["reason"])
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("unexpectedly", data["reason"])

    def test_unusable_bwrap_blocks(self):
        with mock.patch.object(policy, "find_bwrap", return_value="/nonexistent/bwrap"), \
                mock.patch.object(policy, "probe_write", return_value=False):  # positive control fails too
            r = policy.check()
            self.assertFalse(r["ok"])
            self.assertIn("unusable", r["reason"])
            code, data = self.rt("dispatch", "felix", "--cwd", self.wt(), "--owned", "x/**", "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("unusable", data["reason"])

    def test_non_linux_blocked(self):
        with mock.patch.object(policy.sys, "platform", "darwin"):
            r = policy.check()
        self.assertFalse(r["ok"])
        self.assertIn("Linux", r["reason"])

    @needs_bwrap
    def test_start_session_api_completes_under_sandbox(self):
        store = state.Store(self.state)
        binding = {"harness": "pi", "model": None, "effort": None, "account": None}
        meta = supervisor.start_session(store, "vera", binding, self.cwd(), "@fake text x", timeout=30)
        supervisor.wait(store, [meta["id"]], timeout=30)  # real bwrap path completes
        self.assertEqual(store.read(meta["id"])["status"], "completed")

    @needs_bwrap
    def test_supervisor_without_identity_token_is_a_crash_not_a_stuck_session(self):
        store = state.Store(self.state)
        binding = {"harness": "pi", "model": None, "effort": None, "account": None}
        spawned = []
        real = subprocess.Popen

        def spy(*a, **kw):
            spawned.append(real(*a, **kw))
            return spawned[-1]
        with mock.patch.object(state, "pid_token", return_value=None), \
                mock.patch.object(supervisor.subprocess, "Popen", side_effect=spy), \
                self.assertRaises(policy.Blocked):
            supervisor.start_session(store, "vera", binding, self.cwd(), "@fake sleep 60", timeout=60)
        (sid,) = store.ids()
        self.assertEqual(store.read(sid)["status"], "crashed")
        last = self.evs(sid)[-1]
        self.assertEqual((last["type"], last["status"]), ("session.finished", "crashed"))
        with self.assertRaises(ProcessLookupError):  # the unidentifiable supervisor was killed and reaped
            os.kill(spawned[0].pid, 0)


class StateTests(Base):
    def test_state_dir_default_is_per_project_hash_0700(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": os.path.join(self.tmp, "xs")}):
            os.environ.pop("QUINTET_STATE_DIR")
            d = state.state_dir(self.project)
        self.assertEqual(d, os.path.join(self.tmp, "xs", "quintet", state.digest(self.project)))
        self.assertEqual(len(os.path.basename(d)), 16)
        self.assertEqual(oct(os.stat(d).st_mode & 0o777), "0o700")

    def test_session_ids_cannot_traverse(self):
        st = state.Store(state.state_dir(self.project))
        for bad in ("../x", "a/b", "", ".hidden"):
            with self.assertRaises(ValueError):
                st.sdir(bad)

    def test_events_writer_seq_continues_and_is_atomic_lines(self):
        p = os.path.join(self.tmp, "e.jsonl")
        w = events.EventWriter(p)
        w.write({"type": "text", "text": "a"})
        w.close()
        w = events.EventWriter(p)
        self.assertEqual(w.write({"type": "text", "text": "b"}), 2)
        w.close()
        self.assertEqual([e["seq"] for e in events.read_events(p)], [1, 2])
        self.assertEqual([e["seq"] for e in events.read_events(p, after=1)], [2])

    def test_alive_requires_an_identity_token(self):
        st = state.Store(self.state)
        me = os.getpid()
        self.assertTrue(st.alive({"supervisor": {"pid": me, "token": state.pid_token(me)}}))
        self.assertFalse(st.alive({"supervisor": {"pid": me, "token": None}}))  # live pid, no token
        self.assertFalse(st.alive({"supervisor": {"pid": me, "token": "0"}}))   # wrong identity
        for bad in (None, {}, {"pid": None, "token": None}, {"pid": "x", "token": "1"}, "str", {"token": "1"}):
            self.assertFalse(st.alive({"supervisor": bad}), bad)
        self.assertFalse(st.alive({}))

    def sleeper(self):
        """A live process that is not the test runner (cleanup SIGKILLs every recorded supervisor pid)."""
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc.pid

    def fake_session(self, st, **over):
        sid = state.new_id()
        meta = {"id": sid, "role": "vera", "harness": "pi", "status": "running", "native_session_id": "nat-1",
                "created_at": events.now(), "supervisor": None}
        meta.update(over)
        st.create(sid, meta, "p")
        return sid

    def test_session_without_supervisor_token_is_reconciled_as_crashed(self):
        st = state.Store(self.state)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        live = self.fake_session(st, supervisor={"pid": self.sleeper(), "token": None})
        gone = self.fake_session(st, supervisor={"pid": dead.pid, "token": None})
        self.assertEqual(sorted(supervisor.reconcile(st)), sorted([live, gone]))
        for sid in (live, gone):
            self.assertEqual(st.read(sid)["status"], "crashed")
            last = events.read_events(st.path(sid, "events.jsonl"))[-1]
            self.assertEqual((last["type"], last["status"]), ("session.finished", "crashed"))
        self.assertEqual(supervisor.reconcile(st), [])

    def test_session_dirs_without_session_json_are_skipped(self):
        st = state.Store(self.state)
        pid = self.sleeper()
        good = self.fake_session(st, supervisor={"pid": pid, "token": state.pid_token(pid)})
        base = os.path.join(self.state, "sessions")
        for name in ("20250101T000000-abcdef", ".hidden", "bad name"):
            os.mkdir(os.path.join(base, name))
        self.assertEqual(st.ids(), [good])
        self.assertEqual(supervisor.reconcile(st), [])  # does not raise on the half-created dirs
        self.assertEqual(os.listdir(os.path.join(base, "20250101T000000-abcdef")), [])
        self.default_config()
        code, data = self.rt("status")
        self.assertEqual((code, [x["id"] for x in data["sessions"]]), (0, [good]))

    def test_torn_trailing_journal_line_is_tolerated(self):
        p = os.path.join(self.tmp, "torn.jsonl")
        w = events.EventWriter(p)
        w.write({"type": "text", "text": "a"})
        w.close()
        with open(p, "ab") as fh:
            fh.write(b'{"seq":2,"ts":"x","type":"te')  # writer killed mid-line
        self.assertEqual([e["seq"] for e in events.read_events(p)], [1])
        w = events.EventWriter(p)
        self.assertEqual(w.write({"type": "text", "text": "b"}), 2)
        w.close()
        self.assertEqual([(e["seq"], e["text"]) for e in events.read_events(p)], [(1, "a"), (2, "b")])
        with open(p, "rb") as fh:
            last = fh.read().splitlines()[-1]
        self.assertEqual(json.loads(last)["text"], "b")  # the new event is not glued onto the torn tail

    def test_crashed_session_with_torn_journal_still_gets_a_final_event(self):
        st = state.Store(self.state)
        sid = self.fake_session(st, supervisor={"pid": 2 ** 22 + 1, "token": "1"})
        w = events.EventWriter(st.path(sid, "events.jsonl"))
        w.write({"type": "session.started", "harness": "pi", "native_session_id": "nat-1"})
        w.close()
        with open(st.path(sid, "events.jsonl"), "ab") as fh:
            fh.write(b'{"seq":2,"ts":"x","type":"tex')
        self.assertEqual(supervisor.reconcile(st), [sid])
        evs = events.read_events(st.path(sid, "events.jsonl"))
        self.assertEqual([e["seq"] for e in evs], list(range(1, len(evs) + 1)))
        self.assertEqual((evs[-1]["type"], evs[-1]["status"]), ("session.finished", "crashed"))


class CoreTests(Base):
    """No sandbox needed."""

    def setUp(self):
        super().setUp()
        self.default_config()

    def test_fake_adapter_requires_testing_flag(self):
        self.assertTrue(adapters.fake_enabled())
        for drop in ("QUINTET_RT_TESTING", "QUINTET_RT_FAKE_ADAPTER"):
            with mock.patch.dict(os.environ):
                os.environ.pop(drop)
                self.assertFalse(adapters.fake_enabled(), drop)
                out = io.StringIO()
                cli.main(["--project", self.project, "doctor", "--json"], out)
                self.assertEqual(json.loads(out.getvalue())["warnings"], [])

    def test_native_session_ids_are_validated_strictly(self):
        for ok in ("abc-123", "019a3f0c-aaaa:bbb", "x" * 128, "a.b_c", "Z9"):
            self.assertTrue(events.valid_native_id(ok), ok)
            events.normalize({"type": "session.started", "harness": "pi", "native_session_id": ok})
        for bad in ("-x", "--resume", "a b", "a/b", "", "x" * 129, "\u00e9", ".x", "a\nb", "a;b", 5, ["x"], None):
            self.assertFalse(events.valid_native_id(bad), bad)
            if bad is not None:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    events.normalize({"type": "session.started", "harness": "pi", "native_session_id": bad})

    def emitter(self):
        store = state.Store(self.state)
        sid = state.new_id()
        store.create(sid, {"id": sid, "role": "vera", "status": "running", "native_session_id": None,
                           "harness": "pi"}, "p")
        writer = events.EventWriter(store.path(sid, "events.jsonl"))
        return store, sid, writer, supervisor.Emitter(store, sid, "pi", writer)

    def test_malformed_native_id_from_an_adapter_becomes_an_error_and_is_never_recorded(self):
        store, sid, writer, em = self.emitter()
        em({"type": "session.started", "native_session_id": "--dangerously-skip"})
        self.assertIsNone(store.read(sid)["native_session_id"])
        self.assertEqual([e["type"] for e in self.evs(sid)], ["session.started", "error"])
        self.assertIn("native_session_id", self.evs(sid)[1]["message"])
        supervisor._finish(store, sid, em, writer, {"status": "completed", "result_text": "r",
                                                    "native_session_id": "-bad id"}, None, None, None)
        last = self.evs(sid)[-1]
        self.assertEqual((last["type"], last["status"], last["native_session_id"]), ("session.finished", "completed", None))
        self.assertIsNone(store.read(sid)["native_session_id"])

    def test_resume_with_a_malformed_native_id_is_blocked_everywhere(self):
        store = state.Store(self.state)
        sid = state.new_id()
        store.create(sid, {"id": sid, "role": "vera", "harness": "pi", "status": "completed",
                           "native_session_id": "-x", "created_at": events.now(), "supervisor": None}, "p")
        code, data = self.rt("resume", sid, "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("malformed", data["reason"])
        binding = {"harness": "pi", "model": None, "effort": None, "account": None}
        with self.assertRaises(policy.Blocked) as cm:
            supervisor.start_session(store, "vera", binding, self.cwd(), "x", resume_id="-x")
        self.assertIn("malformed", str(cm.exception))

    def test_raw_log_and_collected_text_are_capped(self):
        store, sid, writer, em = self.emitter()
        with mock.patch.object(supervisor, "RAW_CAP", 300), mock.patch.object(supervisor, "TEXTS_CAP", 50):
            for _ in range(20):
                em.raw("r" * 80)
            for _ in range(5):
                em({"type": "text", "text": "t" * 40})
            raw = open(store.path(sid, "raw.jsonl"), "rb").read()
            self.assertLessEqual(len(raw), 300 + 100)
            self.assertEqual(raw.count(b"truncated"), 1)  # one marker, not one per dropped line
            self.assertEqual(raw.count(b"r" * 80), 3)
            self.assertLessEqual(len("".join(em.texts)), 50)
            self.assertTrue(em.text_cut)
            supervisor._finish(store, sid, em, writer, None, None, None, None)
        last = self.evs(sid)[-1]
        self.assertIn("truncated", last["result_text"])
        self.assertLess(len(last["result_text"]), 120)
        self.assertEqual(sum(1 for e in self.evs(sid) if e["type"] == "text"), 5)  # the journal itself is not capped here

    def test_doctor_exit_code_reflects_sandbox(self):
        with mock.patch.object(policy, "find_bwrap", return_value=None):
            self.assertEqual(self.rt("doctor")[0], 3)
            code, data = self.rt("doctor", "--json")
            self.assertEqual((code, data["sandbox"]["ok"], data["dispatch_ready"]), (3, False, False))
        if HAVE_BWRAP:
            self.assertEqual(self.rt("doctor", "--json")[0], 0)


class WritebackTests(Base):
    """policy.writeback: the scratch home is attacker-writable, the credential store is not."""

    def setUp(self):
        super().setUp()
        self.cred = adapters.base.CredSpec("X_HOME", None, ("auth.json", "plain.txt"), ())
        self.src, self.scratch = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "scratch")
        os.makedirs(self.src)
        os.makedirs(self.scratch)
        self.seeded = {}
        for name, data in (("auth.json", '{"v": 1}'), ("plain.txt", "p1")):
            self.put(self.src, name, data)
            self.put(self.scratch, name, data)
            self.seeded[name] = policy._sha(os.path.join(self.scratch, name))
        self.victim = os.path.join(self.tmp, "victim.json")
        self.put(self.tmp, "victim.json", '{"stolen": "TOPSECRET"}')

    def put(self, d, name, data):
        with open(os.path.join(d, name), "w") as fh:
            fh.write(data)

    def get(self, d, name):
        with open(os.path.join(d, name)) as fh:
            return fh.read()

    def wb(self):
        refused = []
        changed = policy.writeback(self.scratch, self.src, self.cred, self.seeded, refused)
        return changed, refused

    def assert_untouched(self):
        self.assertEqual(self.get(self.src, "auth.json"), '{"v": 1}')
        self.assertEqual(self.get(self.tmp, "victim.json"), '{"stolen": "TOPSECRET"}')
        self.assertEqual(sorted(os.listdir(self.src)), ["auth.json", "plain.txt"])  # no temp litter

    def test_changed_credential_is_replaced_atomically_with_mode_0600(self):
        before = os.stat(os.path.join(self.src, "auth.json")).st_ino
        self.put(self.scratch, "auth.json", '{"v": 2}')
        changed, refused = self.wb()
        self.assertEqual((changed, refused), (["auth.json"], []))
        self.assertEqual(self.get(self.src, "auth.json"), '{"v": 2}')
        st = os.stat(os.path.join(self.src, "auth.json"))
        self.assertEqual(oct(st.st_mode & 0o777), "0o600")
        self.assertNotEqual(st.st_ino, before)  # temp file + rename, not an in-place rewrite
        self.assertEqual(sorted(os.listdir(self.src)), ["auth.json", "plain.txt"])

    def test_unchanged_credential_is_not_rewritten(self):
        st = os.stat(os.path.join(self.src, "auth.json"))
        self.assertEqual(self.wb(), ([], []))
        st2 = os.stat(os.path.join(self.src, "auth.json"))
        self.assertEqual((st.st_ino, st.st_mtime_ns), (st2.st_ino, st2.st_mtime_ns))

    def test_absent_scratch_file_is_ignored(self):
        os.remove(os.path.join(self.scratch, "plain.txt"))
        self.assertEqual(self.wb(), ([], []))
        self.assertEqual(self.get(self.src, "plain.txt"), "p1")

    def test_symlink_planted_in_scratch_is_refused_and_never_read(self):
        os.remove(os.path.join(self.scratch, "auth.json"))
        os.symlink(self.victim, os.path.join(self.scratch, "auth.json"))
        changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].startswith("auth.json: "), refused)
        self.assert_untouched()

    def test_dangling_and_directory_symlinks_are_refused(self):
        os.remove(os.path.join(self.scratch, "auth.json"))
        os.symlink(os.path.join(self.tmp, "nowhere"), os.path.join(self.scratch, "auth.json"))
        os.remove(os.path.join(self.scratch, "plain.txt"))
        os.symlink(self.tmp, os.path.join(self.scratch, "plain.txt"))
        changed, refused = self.wb()
        self.assertEqual((changed, len(refused)), ([], 2), refused)
        self.assert_untouched()

    def test_symlink_swapped_in_between_check_and_open_is_not_followed(self):
        real_open = os.open

        def swap(path, flags, *a, **kw):
            if str(path) == os.path.join(self.scratch, "auth.json"):
                os.remove(path)
                os.symlink(self.victim, path)
            return real_open(path, flags, *a, **kw)
        with mock.patch.object(policy.os, "open", side_effect=swap):
            changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertEqual(len(refused), 1, refused)
        self.assert_untouched()

    def test_hardlinked_file_is_refused(self):
        os.remove(os.path.join(self.scratch, "auth.json"))
        os.link(self.victim, os.path.join(self.scratch, "auth.json"))  # same inode as a file outside the scratch home
        changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertIn("hard-linked", refused[0])
        self.assert_untouched()

    def test_oversized_file_is_refused_and_the_cap_is_inclusive(self):
        with mock.patch.object(policy, "CRED_MAX", 1000):
            self.put(self.scratch, "plain.txt", "x" * 1001)
            changed, refused = self.wb()
            self.assertEqual(changed, [])
            self.assertIn("larger than", refused[0])
            self.assertEqual(self.get(self.src, "plain.txt"), "p1")
            self.put(self.scratch, "plain.txt", "x" * 1000)
            self.assertEqual(self.wb(), (["plain.txt"], []))
            self.assertEqual(len(self.get(self.src, "plain.txt")), 1000)

    def test_size_cap_is_enforced_on_the_bytes_read_not_only_on_lstat(self):
        real = os.lstat

        def understate(path, *a, **kw):  # the file grows between lstat and read: lstat reports a small size
            st = real(path, *a, **kw)
            if str(path).endswith("plain.txt"):
                return types.SimpleNamespace(st_mode=st.st_mode, st_nlink=st.st_nlink, st_dev=st.st_dev,
                                             st_ino=st.st_ino, st_size=10)
            return st
        with mock.patch.object(policy, "CRED_MAX", 100):
            self.put(self.scratch, "plain.txt", "y" * 5000)
            with mock.patch.object(policy.os, "lstat", side_effect=understate):
                changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertEqual(len(refused), 1, refused)
        self.assertIn("larger than", refused[0])
        self.assertEqual(self.get(self.src, "plain.txt"), "p1")

    def test_non_regular_files_are_refused_without_blocking(self):
        os.remove(os.path.join(self.scratch, "auth.json"))
        os.mkfifo(os.path.join(self.scratch, "auth.json"))
        os.remove(os.path.join(self.scratch, "plain.txt"))
        os.mkdir(os.path.join(self.scratch, "plain.txt"))
        signal.alarm(20)  # a regression that opens the FIFO would hang forever
        try:
            changed, refused = self.wb()
        finally:
            signal.alarm(0)
        self.assertEqual((changed, len(refused)), ([], 2), refused)
        self.assert_untouched()

    def test_json_credential_must_parse_other_files_need_not(self):
        self.put(self.scratch, "auth.json", '{"v": ')
        self.put(self.scratch, "plain.txt", "not json at all")
        changed, refused = self.wb()
        self.assertEqual(changed, ["plain.txt"])
        self.assertEqual(len(refused), 1)
        self.assertIn("JSON", refused[0])
        self.assert_untouched()
        self.put(self.scratch, "auth.json", b"\xff\xfe".decode("latin-1"))  # invalid UTF-8 once written as UTF-8
        with open(os.path.join(self.scratch, "auth.json"), "wb") as fh:
            fh.write(b"\xff\xfe")
        self.assertNotIn("auth.json", self.wb()[0])
        self.assert_untouched()

    def test_destination_symlink_or_directory_is_never_followed(self):
        self.put(self.scratch, "auth.json", '{"v": 2}')
        os.remove(os.path.join(self.src, "auth.json"))
        os.symlink(self.victim, os.path.join(self.src, "auth.json"))
        changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertIn("destination", refused[0])
        self.assertTrue(os.path.islink(os.path.join(self.src, "auth.json")))
        self.assertEqual(self.get(self.tmp, "victim.json"), '{"stolen": "TOPSECRET"}')
        os.remove(os.path.join(self.src, "auth.json"))
        os.mkdir(os.path.join(self.src, "auth.json"))
        changed, refused = self.wb()
        self.assertEqual(changed, [])
        self.assertTrue(os.path.isdir(os.path.join(self.src, "auth.json")))

    def test_failed_write_leaves_no_temp_file_and_the_old_credential(self):
        self.put(self.scratch, "auth.json", '{"v": 2}')
        with mock.patch.object(policy.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.wb()
        self.assertEqual(self.get(self.src, "auth.json"), '{"v": 1}')
        self.assertEqual(sorted(os.listdir(self.src)), ["auth.json", "plain.txt"])

    def test_missing_source_dir_and_bad_names_are_handled(self):
        self.assertEqual(policy.writeback(self.scratch, None, self.cred, self.seeded), [])
        self.assertEqual(policy.writeback(self.scratch, os.path.join(self.tmp, "nope"), self.cred, self.seeded), [])
        bad = adapters.base.CredSpec("X", None, ("../escape", ".."), ())
        refused = []
        self.assertEqual(policy.writeback(self.scratch, self.src, bad, {}, refused), [])
        self.assertEqual(len(refused), 2)


class HardeningTests(Base):
    """Round-2 hardening (M1, m1-m9, doctor). Each test pins the behaviour that was wrong or missing at 1e3c06c."""

    def setUp(self):
        super().setUp()
        self.default_config()

    def host_ref(self, repo, ref):
        r = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", ref], stdout=subprocess.PIPE)
        return r.stdout.decode().strip() if r.returncode == 0 else None

    def slurp(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()

    def errors(self, sid):
        return [e for e in self.evs(sid) if e["type"] == "error"]

    # ---- M1: Felix must not move other branches' refs ----
    @needs_bwrap
    @needs_git
    def test_m1_per_branch_ref_bind_is_infeasible_so_refs_are_private(self):
        # The obvious design (everything under refs/ read-only except refs/heads/<own>) cannot commit: git must create
        # refs/heads/<own>.lock in the parent directory. This is why the sandbox uses a private refs/ copy instead.
        repo, wt1, _ = self.git_worktrees()
        git = policy.git_dirs(wt1)
        own = os.path.join(git[1], "refs", "heads", "wt1")
        argv = policy.sandbox_argv("write", wt1, policy.find_bwrap(), None, None, git, home=self.home)
        if argv[-1] == "--":
            argv.pop()
        argv += ["--bind", own, own, "--bind", os.path.join(git[1], "logs"), os.path.join(git[1], "logs")]
        r = subprocess.run(argv + ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"PATH": os.environ["PATH"]}, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"Read-only file system", r.stderr)
        self.assertIn(b".lock", r.stderr)

    @needs_bwrap
    @needs_git
    def test_m1_moving_other_refs_or_head_is_a_policy_violation_and_discarded(self):
        repo, wt1, _ = self.git_worktrees()
        main0, head0 = self.host_ref(repo, "refs/heads/main"), self.slurp(policy.git_dirs(wt1)[0], "HEAD")
        ident = "git -c user.name=t -c user.email=t@t"
        script = "\n".join([
            "@fake sh git tag evil-tag",
            "@fake sh git branch evil-branch",
            "@fake sh %s commit -q --allow-empty -m own" % ident,
            "@fake sh git update-ref refs/heads/main HEAD",
            "@fake sh git symbolic-ref HEAD refs/heads/main",
        ])
        sid = self.run_to_end("felix", script, wt1, "--stream", "m1a")
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        errs = self.errors(sid)
        self.assertTrue(errs and all(e["class"] == "policy_violation" for e in errs), errs)
        msg = " | ".join(e["message"] for e in errs)
        for what in ("refs/tags/evil-tag", "refs/heads/evil-branch", "refs/heads/main", "HEAD was re-aimed"):
            self.assertIn(what, msg)
        self.assertIsNone(self.host_ref(repo, "refs/tags/evil-tag"))
        self.assertIsNone(self.host_ref(repo, "refs/heads/evil-branch"))
        self.assertEqual(self.host_ref(repo, "refs/heads/main"), main0)
        self.assertEqual(self.slurp(policy.git_dirs(wt1)[0], "HEAD"), head0)  # HEAD restored
        self.assertEqual(self.rt("result", sid)[0], 1)  # nonzero exit for the violation

    @needs_bwrap
    @needs_git
    def test_m1_own_branch_commit_lands_on_the_host_ref_with_a_reflog(self):
        repo, wt1, _ = self.git_worktrees()
        before = self.host_ref(repo, "refs/heads/wt1")
        ident = "git -c user.name=t -c user.email=t@t"
        sid = self.run_to_end("felix", "@fake write %s/a.txt\n@fake sh git add a.txt\n@fake sh %s commit -q -m c1" % (wt1, ident),
                              wt1, "--stream", "m1b")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        self.assertEqual(self.errors(sid), [])
        after = self.host_ref(repo, "refs/heads/wt1")
        self.assertNotEqual(after, before)
        self.assertEqual(after, self.host_ref(wt1, "HEAD"))
        self.assertEqual(self.git(repo, "log", "--format=%s", "-1", "wt1"), "c1")
        self.assertIn("felix session", self.git(repo, "reflog", "show", "wt1"))
        self.git(repo, "fsck", "--no-dangling")
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", sid, "gitpriv")))  # private copies cleaned

    @needs_bwrap
    @needs_git
    def test_m1_external_moves_of_other_branches_during_the_session_are_not_violations(self):
        repo, wt1, _ = self.git_worktrees()
        sid = self.dispatch("felix", "@fake sleep 60", wt1, "--stream", "m1c")
        until(lambda: self.meta(sid)["native_session_id"], what="worker running")
        self.git(repo, "branch", "operator-branch")  # the operator (not Felix) moves refs meanwhile
        self.git(repo, "tag", "operator-tag")
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)
        self.assertEqual(self.meta(sid)["status"], "cancelled", self.evs(sid))
        self.assertEqual(self.errors(sid), [])
        self.assertIsNotNone(self.host_ref(repo, "refs/heads/operator-branch"))  # not clobbered
        self.assertIsNotNone(self.host_ref(repo, "refs/tags/operator-tag"))

    @needs_bwrap
    @needs_git
    def test_m1_detached_head_worktree_commits_but_cannot_create_refs(self):
        repo, _, _ = self.git_worktrees()
        det = os.path.join(self.tmp, "det")
        self.git(repo, "worktree", "add", "-q", "--detach", det)
        head0 = self.host_ref(det, "HEAD")
        ident = "git -c user.name=t -c user.email=t@t"
        sid = self.run_to_end("felix", "@fake sh %s commit -q --allow-empty -m d1" % ident, det, "--stream", "m1d")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        self.assertNotEqual(self.host_ref(det, "HEAD"), head0)  # detached HEAD lives in the (writable) worktree gitdir
        sid = self.run_to_end("felix", "@fake sh git tag from-detached", det, "--stream", "m1d")
        self.assertEqual(self.meta(sid)["status"], "failed")
        self.assertIn("refs/tags/from-detached", self.errors(sid)[0]["message"])
        self.assertIsNone(self.host_ref(repo, "refs/tags/from-detached"))

    # ---- m1: linked worktree required, overlapping --owned refused ----
    def test_owned_overlap_unit(self):
        yes = [("src/a.py", "src/a.py"), ("src", "src/a/b.py"), ("src/*.py", "src/a.py"), ("src/**", "src/x/y/z.py"),
               ("**", "docs/x.md"), ("src/*", "src/*.py"), ("./src//a.py", "src/a.py"), ("docs/", "docs")]
        no = [("src/a.py", "src/b.py"), ("src/a", "docs/a"), ("src/*.py", "src/a.md"), ("runtime/x/*", "tests/*")]
        for a, b in yes:
            self.assertTrue(policy.owned_overlap(a, b) and policy.owned_overlap(b, a), (a, b))
        for a, b in no:
            self.assertFalse(policy.owned_overlap(a, b) or policy.owned_overlap(b, a), (a, b))

    @needs_bwrap
    @needs_git
    def test_overlapping_owned_among_active_sessions_is_refused_disjoint_is_allowed(self):
        repo, wt1, wt2 = self.git_worktrees()
        a = self.dispatch("felix", "@fake sleep 60", wt1, "--stream", "oa", "--owned", "src/**", "--owned", "tests/t.py")
        for owned in ("src/x.py", "tests/*.py", "**"):
            code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "ob", "--owned", owned,
                                 "--brief", self.brief("@fake text x"))
            self.assertEqual((code, data["status"]), (3, "blocked"), (owned, data))
            self.assertIn(a, data["reason"])
        self.assertEqual(len(self.rt("status")[1]["sessions"]), 1)  # refused dispatches leave nothing behind
        b = self.dispatch("felix", "@fake sleep 60", wt2, "--stream", "ob", "--owned", "docs/**")  # disjoint: fine
        self.rt("cancel", a)
        self.rt("wait", a, "--timeout", 20)
        code, data = self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "oc", "--owned", "docs/x.md",
                             "--brief", self.brief("@fake text x"))  # b (docs/**) is still active
        self.assertEqual(code, 3, data)
        self.assertIn(b, data["reason"])
        self.rt("cancel", b)
        self.rt("wait", b, "--timeout", 20)
        self.assertEqual(self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "oc", "--owned", "docs/x.md",
                                 "--brief", self.brief("@fake text x"))[0], 0)  # released with the session

    @needs_bwrap
    @needs_git
    def test_overlap_check_is_atomic_across_concurrent_dispatchers(self):
        import threading
        repo, wt1, wt2 = self.git_worktrees()
        results = []

        def go(wt, stream):
            results.append(self.rt("dispatch", "felix", "--cwd", wt, "--stream", stream, "--owned", "src/**",
                                   "--brief", self.brief("@fake sleep 30", stream + ".txt"))[0])
        ts = [threading.Thread(target=go, args=a) for a in ((wt1, "r1"), (wt2, "r2"))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), [0, 3], results)  # exactly one wins
        ids = [x["id"] for x in self.rt("status")[1]["sessions"]]
        for sid in ids:
            self.rt("cancel", sid)
        self.rt("wait", *ids, "--timeout", 20)

    # ---- m2: argv/env validated synchronously ----
    @needs_bwrap
    def test_bad_adapter_spec_is_a_synchronous_exit_3_and_creates_no_session(self):
        cases = {
            "missing executable": ([os.path.join(self.tmp, "nope")], {}),
            "empty executable": ([""], {}),
            "empty argv": ([], {}),
            "non-string argv": ([sys.executable, 7], {}),
            "NUL in argv": ([sys.executable, "a\0b"], {}),
            "non-str env value": ([sys.executable], {"A": 1}),
            "bad env name": ([sys.executable], {"A=B": "x"}),
            "non-list argv": ("python3", {}),
        }
        for name, (argv, env) in cases.items():
            with mock.patch.object(fake.Adapter, "argv_env", return_value=(argv, env)):
                code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text x"))
            self.assertEqual((code, data["status"]), (3, "blocked"), (name, data))
        with mock.patch.object(fake.Adapter, "argv_env", side_effect=RuntimeError("boom")):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("boom", data["reason"])

        def leaky(spec):
            return [sys.executable, "-c", "pass", spec.prompt], {}
        with mock.patch.object(fake.Adapter, "argv_env", side_effect=leaky):  # the prompt must travel on stdin
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)
        self.assertIn("prompt", data["reason"])
        self.assertEqual(self.rt("status")[1]["sessions"], [])
        self.assertEqual(os.listdir(os.path.join(self.state, "sessions")), [])
        sid = self.run_to_end("vera", "@fake text fine")  # the unpatched adapter still dispatches
        self.assertEqual(self.meta(sid)["status"], "completed")

    # ---- m3: recursion guard ----
    def test_guard_treats_any_nonempty_value_or_the_session_dir_marker_as_set(self):
        self.assertIsNone(policy.guard_marker({}))
        self.assertIsNone(policy.guard_marker({"QUINTET_WORKER": "", "QUINTET_SESSION_DIR": ""}))
        for v in ("1", "0", "false", " ", "no"):
            self.assertEqual(policy.guard_marker({"QUINTET_WORKER": v}), "QUINTET_WORKER", v)
        self.assertEqual(policy.guard_marker({"QUINTET_SESSION_DIR": "/x"}), "QUINTET_SESSION_DIR")

    @needs_bwrap
    def test_guard_blocks_dispatch_resume_cancel_and_reconcile(self):
        sid = self.run_to_end("vera", "@fake text a")
        for var, val in (("QUINTET_WORKER", "0"), ("QUINTET_WORKER", "false"), ("QUINTET_SESSION_DIR", "/some/dir")):
            with mock.patch.dict(os.environ, {var: val}):
                for argv in (("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x")),
                             ("resume", sid, "--brief", self.brief("x")), ("cancel", sid), ("reconcile",)):
                    code, data = self.rt(*argv)
                    self.assertEqual(code, 3, (var, val, argv, data))
                    self.assertIn(var, data["reason"])
        self.assertEqual(len(self.rt("status")[1]["sessions"]), 1)
        self.assertEqual(self.meta(sid)["status"], "completed")

    @needs_bwrap
    def test_workers_get_both_guard_markers(self):
        sid = self.run_to_end("vera", "@fake env QUINTET_WORKER\n@fake env QUINTET_SESSION_DIR")
        t = self.texts(sid)
        self.assertIn("env QUINTET_WORKER=1", t)
        self.assertTrue(any(x.startswith("env QUINTET_SESSION_DIR=") and not x.endswith("=None") for x in t), t)

    # ---- m4: redaction ----
    def test_redactor_unit(self):
        r = events.Redactor(["literal-secret-value-123", 'quo"te-secret-value'])
        cases = {
            "token sk-abcdefghijklmnopqrstuvwx end": "sk-abcdefghijklmnopqrst",
            "Authorization: Bearer abcdef0123456789": "abcdef0123456789",
            "curl -H 'Authorization: token ghp_abcdefghijklmnopqrstuvwxyz0123456789'": "ghp_abcdefghijklmnopqrstuvwxyz",
            "api_key=hunter2hunter2": "hunter2hunter2",
            '{"password": "p4ssw0rd-long"}': "p4ssw0rd-long",
            "x literal-secret-value-123 y": "literal-secret-value-123",
            json.dumps({"k": 'quo"te-secret-value'}): "te-secret-value",
            "AKIAABCDEFGHIJKLMNOP": "AKIAABCDEFGHIJKLMNOP",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijkl": "eyJzdWIi",
        }
        for text, secret in cases.items():
            out = r.text(text)
            self.assertNotIn(secret, out, text)
            self.assertIn(events.MARK, out, text)
        for benign in ("max_tokens: 4096", "token=12345678", "ran 3 tests in the tokenizer", "ls src/main.py",
                       "the key is under the mat", "short=abc"):
            self.assertEqual(r.text(benign), benign)
        nested = r.value({"a": ["x literal-secret-value-123"], "authorization": "Bearer zzzzzzzzzz", "n": 3, "t": None})
        self.assertNotIn("literal-secret-value-123", json.dumps(nested))
        self.assertEqual((nested["n"], nested["t"]), (3, None))
        self.assertEqual(events.Redactor(["short"]).literals, [])  # too short to be a safe literal

    @needs_bwrap
    def test_events_and_raw_journals_are_redacted(self):
        acct = os.path.join(self.tmp, "acct")
        os.makedirs(acct)
        with open(os.path.join(acct, "auth.json"), "w") as f:
            json.dump({"access_token": "LITERAL-ACCESS-VALUE-777", "n": {"k": "nested-secret-value-9"}}, f)
        self.allow_accounts(acct)
        self.write_config("claude", {"vera": {"harness": "pi", "account": acct}, "felix": {"harness": "codex"},
                                     "iris": {"harness": "agy"}, "nora": {"harness": "codex"}})
        os.environ["FAKE_API_KEY"] = "env-api-literal-value-42"
        secrets_ = ["LITERAL-ACCESS-VALUE-777", "nested-secret-value-9", "env-api-literal-value-42",
                    "sk-abcdefghijklmnopqrstuvwx", "hunter2hunter2", "abcdef0123456789"]
        script = "\n".join([
            "@fake text plain LITERAL-ACCESS-VALUE-777 and nested-secret-value-9 and env-api-literal-value-42",
            "@fake text key sk-abcdefghijklmnopqrstuvwx",
            "@fake text password=hunter2hunter2",
            "@fake text Authorization: Bearer abcdef0123456789",
            "@fake tool use-sk-abcdefghijklmnopqrstuvwx",
            "@fake error auth bad key sk-abcdefghijklmnopqrstuvwx",
            "@fake result done LITERAL-ACCESS-VALUE-777",
            "@fake text harmless text stays",
        ])
        sid = self.run_to_end("vera", script)
        sdir = os.path.join(self.state, "sessions", sid)
        for name in ("events.jsonl", "raw.jsonl"):
            data = self.slurp(sdir, name)
            for sec in secrets_:
                self.assertNotIn(sec, data, (name, sec))
            self.assertIn(events.MARK, data, name)
        self.assertIn("harmless text stays", self.texts(sid))
        self.assertNotIn("LITERAL-ACCESS-VALUE-777", json.dumps(self.rt("result", sid)[1]))

    # ---- m6 (+ coordinator note): structured error classes ----
    def test_normalize_accepts_new_classes_and_maps_legacy_aliases(self):
        for cls in ("policy_violation", "unknown", "quota", "sandbox", "timeout", "crash", "auth", "rate_limit",
                    "unavailable", "unsupported"):
            self.assertEqual(events.normalize({"type": "error", "class": cls, "message": "m"})["class"], cls)
        self.assertEqual(events.normalize({"type": "error", "class": "policy", "message": "m"})["class"], "policy_violation")
        self.assertEqual(events.normalize({"type": "error", "class": "other", "message": "m"})["class"], "unknown")
        for bad in ("weird", "", None, 3, "Policy"):
            with self.assertRaises(ValueError):
                events.normalize({"type": "error", "class": bad, "message": "m"})

    def test_missing_class_is_a_message_fallback_only_and_explicit_classes_are_kept(self):
        store = state.Store(self.state)
        sid = state.new_id()
        store.create(sid, {"id": sid, "role": "vera", "status": "running", "native_session_id": None,
                           "binding": {"harness": "pi", "model": None, "effort": None, "account": None}}, "p")
        em = supervisor.Emitter(store, sid, "pi", events.EventWriter(store.path(sid, "events.jsonl")))
        em({"type": "error", "message": "HTTP 429 Too Many Requests"})      # no class -> derived
        em({"type": "error", "message": "something odd happened"})          # no class, no match -> unknown
        em({"type": "error", "class": "auth", "message": "HTTP 429 rate limit"})  # explicit wins, never re-derived
        em({"type": "error", "class": "other", "message": "429 rate limit"})      # legacy alias, not re-derived
        em({"type": "error", "class": "bogus", "message": "429"})                 # invalid -> unknown, not re-derived
        em({"type": "error", "class": "policy", "message": "x"})
        got = [e["class"] for e in self.evs(sid) if e["type"] == "error"]
        self.assertEqual(got, ["rate_limit", "unknown", "auth", "unknown", "unknown", "policy_violation"])
        self.assertEqual(events.classify_message(None), "unknown")
        self.assertEqual(events.classify_message("You exceeded your current quota"), "quota")

    @needs_bwrap
    def test_adapter_error_classes_round_trip_through_a_session(self):
        for cls in ("policy_violation", "unknown", "policy", "other"):
            sid = self.run_to_end("vera", "@fake error %s msg" % cls)
            want = {"policy": "policy_violation", "other": "unknown"}.get(cls, cls)
            self.assertEqual(self.rt("result", sid)[1]["errors"][0]["class"], want)

    # ---- m8: timeout validation ----
    @needs_bwrap
    def test_non_positive_or_non_finite_timeout_is_a_usage_error(self):
        sid = self.run_to_end("vera", "@fake text a")
        for t in ("0", "-1", "-0.5", "nan", "inf"):
            for argv in (("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x")),
                         ("resume", sid, "--brief", self.brief("x"))):
                code, data = self.rt(*argv, "--timeout=" + t)
                self.assertEqual(code, 2, (t, argv[0], data))
        self.assertEqual(len(self.rt("status")[1]["sessions"]), 1)
        code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text ok"), "--timeout=30")
        self.assertEqual(code, 0, data)

    # ---- m9: resume composes the prompt like dispatch ----
    @needs_bwrap
    @needs_git
    def test_resume_prompt_has_the_dispatch_header(self):
        sid = self.run_to_end("vera", "@fake text first")
        code, data = self.rt("resume", sid, "--brief", self.brief("@fake text second"))
        self.assertEqual(code, 0, data)
        new = data["session"]
        self.rt("wait", new, "--timeout", 20)
        prompt = self.slurp(self.state, "sessions", new, "prompt.txt")
        for want in ("Role: vera", "read-only", "do not delegate", "# Vera", "@fake text second"):
            self.assertIn(want, prompt)
        # a write role keeps its stream and owned paths in the header
        repo, wt1, _ = self.git_worktrees()
        f = self.run_to_end("felix", "@fake text one", wt1, "--stream", "rs", "--owned", "src/a.py")
        code, data = self.rt("resume", f, "--brief", self.brief("@fake text two"))
        self.assertEqual(code, 0, data)
        self.rt("wait", data["session"], "--timeout", 20)
        p2 = self.slurp(self.state, "sessions", data["session"], "prompt.txt")
        self.assertIn("src/a.py", p2)
        self.assertIn("Role: felix", p2)
        self.assertIn("write access", p2)

    # ---- doctor ----
    def doctor(self):
        return self.rt("doctor", "--json")

    @needs_bwrap
    def test_doctor_dispatch_ready_requires_every_used_adapter(self):
        code, r = self.doctor()
        self.assertEqual((code, r["dispatch_ready"], r["not_ready"]), (0, True, []))
        real = adapters.get

        def missing_pi(h):
            if h == "pi":
                raise policy.Blocked("no runtime adapter installed for harness 'pi'")
            return real(h)
        with mock.patch.object(adapters, "get", side_effect=missing_pi):
            code, r = self.doctor()
            text = self.rt("doctor")[1]
        self.assertFalse(r["dispatch_ready"])
        self.assertTrue(any(p.startswith("vera: adapter pi missing") for p in r["not_ready"]), r["not_ready"])
        self.assertIn("not ready: vera: adapter pi missing", text)
        self.assertIn("dispatch_ready: False", text)
        # a native-routed role needs no adapter
        self.write_config("claude", {"felix": {"harness": "codex"}, "vera": {"harness": "claude"},
                                     "iris": {"harness": "codex"}, "nora": {"harness": "codex"}})

        def missing_claude(h):
            if h == "claude":
                raise policy.Blocked("missing")
            return real(h)
        with mock.patch.object(adapters, "get", side_effect=missing_claude):
            self.assertTrue(self.doctor()[1]["dispatch_ready"])

    @needs_bwrap
    def test_doctor_dispatch_ready_honours_probe_usable_false(self):
        usable = {"binary": "/x/pi", "version": "1", "auth": "ok", "usable": True}
        with mock.patch.object(fake.Adapter, "probe", return_value=usable):
            self.assertTrue(self.doctor()[1]["dispatch_ready"])
        broken = {"binary": "/x/pi", "version": "1", "auth": "missing", "usable": False, "class": "auth",
                  "reason": "not logged in"}
        with mock.patch.object(fake.Adapter, "probe", return_value=broken):
            code, r = self.doctor()
            text = self.rt("doctor")[1]
        self.assertEqual(code, 0)  # the exit code still reflects only the sandbox
        self.assertFalse(r["dispatch_ready"])
        self.assertIn("not usable (auth: not logged in)", " ".join(r["not_ready"]))
        self.assertIn("not ready: ", text)
        with mock.patch.object(fake.Adapter, "probe", side_effect=RuntimeError("probe blew up")):
            r = self.doctor()[1]
        self.assertFalse(r["dispatch_ready"])
        self.assertIn("probe failed", " ".join(r["not_ready"]))
        with mock.patch.object(fake.Adapter, "probe", return_value={"binary": "/x", "usable": None}):
            self.assertTrue(self.doctor()[1]["dispatch_ready"])  # unknown is not a veto

    # ---- m5: network wording ----
    @needs_bwrap
    def test_network_policy_wording_is_honest(self):
        self.assertIn("not enforced", policy.NETWORK_POLICY)
        self.assertIn("--share-net", policy.NETWORK_POLICY)
        self.assertNotRegex(policy.NETWORK_POLICY.lower(), r"no network|offline|isolated|blocked network")
        row = [m for m in self.doctor()[1]["matrix"] if m["role"] == "felix"][0]
        self.assertIn("not enforced", row["network_restriction"])
        plan = self.rt("plan", "felix", "--cwd", self.wt())[1]
        self.assertIn("LINKED", plan["git_policy"])


class GitSymlinkAndOverlapTests(Base):
    """Round-3 (F1, F3, F4). The worker controls everything inside its worktree gitdir, so the unsandboxed supervisor
    must never write or read through a link planted there; and write sessions must always be overlap-checkable."""

    def setUp(self):
        super().setUp()
        self.default_config()

    def host_ref(self, repo, ref):
        r = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", ref], stdout=subprocess.PIPE)
        return r.stdout.decode().strip() if r.returncode == 0 else None

    def slurp(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()

    def errors(self, sid):
        return [e for e in self.evs(sid) if e["type"] == "error"]

    def victim(self, name="victim"):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write("KEEP")
        return p

    def violations(self, sid):
        errs = self.errors(sid)
        self.assertTrue(errs and all(e["class"] == "policy_violation" for e in errs), errs)
        return " | ".join(e["message"] for e in errs)

    # ---- F1: HEAD / ref paths in the worker-controlled gitdir are never followed by the supervisor ----
    @needs_bwrap
    @needs_git
    def test_f1_head_replaced_by_symlink_to_existing_file_does_not_overwrite_the_target(self):
        repo, wt1, _ = self.git_worktrees()
        gd = policy.git_dirs(wt1)[0]
        head0, victim = self.slurp(gd, "HEAD"), self.victim()
        sid = self.run_to_end("felix", "@fake sh rm %s/HEAD\n@fake sh ln -s %s %s/HEAD" % (gd, victim, gd),
                              wt1, "--stream", "f1a", "--owned", "src/**")
        self.assertEqual(self.slurp(victim), "KEEP")
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        self.assertIn("HEAD", self.violations(sid))
        self.assertFalse(os.path.islink(os.path.join(gd, "HEAD")))
        self.assertEqual(self.slurp(gd, "HEAD"), head0)  # the link itself was replaced by the dispatch-time content
        self.assertEqual(self.slurp(victim), "KEEP")

    @needs_bwrap
    @needs_git
    def test_f1_head_replaced_by_dangling_symlink_creates_nothing_at_the_target(self):
        repo, wt1, _ = self.git_worktrees()
        gd = policy.git_dirs(wt1)[0]
        head0, target = self.slurp(gd, "HEAD"), os.path.join(self.tmp, "not-created")
        sid = self.run_to_end("felix", "@fake sh rm %s/HEAD\n@fake sh ln -s %s %s/HEAD" % (gd, target, gd),
                              wt1, "--stream", "f1b", "--owned", "src/**")
        self.assertFalse(os.path.lexists(target), "supervisor wrote through a dangling HEAD link")
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        self.assertIn("HEAD", self.violations(sid))
        self.assertFalse(os.path.islink(os.path.join(gd, "HEAD")))
        self.assertEqual(self.slurp(gd, "HEAD"), head0)

    @needs_bwrap
    @needs_git
    def test_f1_planted_tmp_link_and_head_link_together_write_nothing_outside(self):
        repo, wt1, _ = self.git_worktrees()
        gd = policy.git_dirs(wt1)[0]
        head0, victim, other = self.slurp(gd, "HEAD"), self.victim(), os.path.join(self.tmp, "other-target")
        script = "\n".join(["@fake sh rm %s/HEAD" % gd, "@fake sh ln -s %s %s/HEAD" % (victim, gd),
                            "@fake sh ln -s %s %s/HEAD.qrt.tmp" % (other, gd)])
        sid = self.run_to_end("felix", script, wt1, "--stream", "f1c", "--owned", "src/**")
        self.assertEqual(self.slurp(victim), "KEEP")
        self.assertFalse(os.path.lexists(other))
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        self.assertEqual(self.slurp(gd, "HEAD"), head0)
        self.assertFalse(os.path.islink(os.path.join(gd, "HEAD.qrt.tmp")))  # the planted link was removed, not followed

    @needs_bwrap
    @needs_git
    def test_f1_head_replaced_by_a_directory_or_deleted_is_restored(self):
        repo, wt1, wt2 = self.git_worktrees()
        for n, wt, script in (("d", wt1, "@fake sh rm %s/HEAD\n@fake sh mkdir %s/HEAD"),
                              ("m", wt2, "@fake sh rm %s/HEAD\n@fake text gone %s")):
            gd = policy.git_dirs(wt)[0]
            head0 = self.slurp(gd, "HEAD")
            sid = self.run_to_end("felix", script % (gd, gd), wt, "--stream", "f1" + n, "--owned", "src/" + n)
            self.assertEqual(self.meta(sid)["status"], "failed", (n, self.evs(sid)))
            self.assertIn("HEAD", self.violations(sid))
            self.assertEqual(self.slurp(gd, "HEAD"), head0)
            self.assertTrue(os.path.isfile(os.path.join(gd, "HEAD")) and not os.path.islink(os.path.join(gd, "HEAD")))

    @needs_bwrap
    @needs_git
    def test_f1_own_branch_ref_replaced_by_symlink_is_a_violation_and_writes_nothing(self):
        repo, wt1, _ = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        own, victim = os.path.join(common, "refs", "heads", "wt1"), self.victim()
        before = self.host_ref(repo, "refs/heads/wt1")
        sid = self.run_to_end("felix", "@fake sh rm %s\n@fake sh ln -s %s %s" % (own, victim, own),
                              wt1, "--stream", "f1e", "--owned", "src/**")
        self.assertEqual(self.slurp(victim), "KEEP")
        self.assertEqual(self.meta(sid)["status"], "failed", self.evs(sid))
        self.assertIn("refs/heads/wt1", self.violations(sid))
        self.assertEqual(self.host_ref(repo, "refs/heads/wt1"), before)
        self.assertFalse(os.path.islink(own))

    @needs_bwrap
    @needs_git
    def test_f1_dispatch_refuses_a_worktree_whose_head_is_a_symlink(self):
        repo, wt1, _ = self.git_worktrees()
        gd = policy.git_dirs(wt1)[0]
        head = os.path.join(gd, "HEAD")
        with open(head) as f:
            real = f.read()
        self.assertTrue(real.startswith("ref: refs/heads/wt1"))
        os.unlink(head)
        os.symlink("refs/heads/wt1", head)  # the one link form git itself still accepts for HEAD
        code, data = self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "f1f", "--owned", "src/**",
                             "--brief", self.brief("@fake text x"))
        self.assertEqual((code, data["status"]), (3, "blocked"), data)
        self.assertIn("HEAD", data["reason"])
        self.assertEqual(self.rt("status")[1]["sessions"], [])

    # ---- F3: ownership must always be checkable ----
    @needs_bwrap
    @needs_git
    def test_f3_empty_owned_is_refused_for_write_roles_only(self):
        repo, wt1, _ = self.git_worktrees()
        for extra in ((), ("--owned", ""), ("--owned", "  "), ("--owned", "./")):
            code, data = self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "f3a", "--brief", self.brief("@fake text x"),
                                 *extra)
            self.assertEqual((code, data["status"]), (3, "blocked"), (extra, data))
            self.assertIn("--owned", data["reason"])
            self.assertIn("overlap", data["reason"])
        self.assertEqual(self.rt("status")[1]["sessions"], [])
        self.assertEqual(self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text x"))[0], 0)

    @needs_bwrap
    @needs_git
    def test_f3_overlap_is_enforced_across_state_dirs_of_one_repository(self):
        repo, wt1, wt2 = self.git_worktrees()
        a = self.dispatch("felix", "@fake sleep 60", wt1, "--stream", "xa", "--owned", "src/**")
        other = os.path.join(self.tmp, "state-b")  # another state-dir derivation (other project / QUINTET_STATE_DIR)
        with mock.patch.dict(os.environ, {"QUINTET_STATE_DIR": other}):
            code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "xb", "--owned", "src/x.py",
                                 "--brief", self.brief("@fake text x"))
            self.assertEqual((code, data["status"]), (3, "blocked"), data)
            self.assertIn(a, data["reason"])
            code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "xb", "--owned", "docs/**",
                                 "--brief", self.brief("@fake sleep 60"))
            self.assertEqual(code, 0, data)  # disjoint owned paths are fine across stores too
            b = data["session"]
            self.rt("cancel", b)
            self.rt("wait", b, "--timeout", 20)
        self.rt("cancel", a)
        self.rt("wait", a, "--timeout", 20)

    @needs_bwrap
    @needs_git
    def test_f3_a_claim_without_a_session_record_fails_closed_within_grace_then_expires(self):
        repo, wt1, _ = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        supervisor.claim_owned(common, "20200101T000000-aaaaaa", self.state, ["src/**"])  # dispatcher died before create
        code, data = self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "f3c", "--owned", "src/a.py",
                             "--brief", self.brief("@fake text x"))
        self.assertEqual((code, data["status"]), (3, "blocked"), data)
        self.assertIn("20200101T000000-aaaaaa", data["reason"])
        with mock.patch.object(supervisor.time, "time", return_value=time.time() + 120):  # past the 30 s grace
            code, data = self.rt("dispatch", "felix", "--cwd", wt1, "--stream", "f3c", "--owned", "src/a.py",
                                 "--brief", self.brief("@fake text x"))
        self.assertEqual(code, 0, data)

    @needs_bwrap
    @needs_git
    def test_f3_a_starting_session_without_a_supervisor_blocks_overlap_within_grace(self):
        repo, wt1, wt2 = self.git_worktrees()
        a = self.dispatch("felix", "@fake sleep 60", wt1, "--stream", "ga", "--owned", "src/**")
        until(lambda: self.meta(a)["native_session_id"], what="worker running")
        state.Store(self.state).update(a, supervisor=None, status="starting")  # looks like a supervisor not yet recorded
        code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "gb", "--owned", "src/b.py",
                             "--brief", self.brief("@fake text x"))
        self.assertEqual((code, data["status"]), (3, "blocked"), data)

    # ---- F4: the git policy text claims only what is enforced ----
    def test_f4_git_policy_text_matches_the_enforcement(self):
        t = " ".join(policy.GIT_POLICY.split())
        self.assertNotIn("or reflog is discarded and reported", t)
        self.assertIn("not reported", t)
        self.assertIn("never written back", t)
        self.assertIn("not audited", t)
        self.assertIn("objects/", t)
        self.assertIn("any existing commit", t)

    @needs_bwrap
    @needs_git
    def test_f4_reflog_edits_are_discarded_not_reported_and_never_reach_the_real_logs(self):
        repo, wt1, _ = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        log = os.path.join(common, "logs", "refs", "heads", "main")
        before = self.slurp(log)
        sid = self.run_to_end("felix", "@fake sh rm %s\n@fake sh rm %s/logs/HEAD" % (log, common), wt1,
                              "--stream", "f4", "--owned", "src/**")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        self.assertEqual(self.errors(sid), [])  # not audited, so not reported
        self.assertEqual(self.slurp(log), before)
        self.assertTrue(os.path.exists(os.path.join(common, "logs", "HEAD")))


class StaticTests(unittest.TestCase):
    def test_python38_syntax_and_no_third_party_imports(self):
        import ast
        if not hasattr(sys, "stdlib_module_names"):
            self.skipTest("sys.stdlib_module_names needs Python 3.10+ (syntax is still parsed as 3.8 elsewhere)")
        std = set(sys.stdlib_module_names)
        base = os.path.join(ROOT, "runtime")
        for dp, _, files in os.walk(base):
            for f in files:
                if f.endswith(".py") or f == "quintet-rt":
                    with open(os.path.join(dp, f)) as fh:
                        src = fh.read()
                    tree = ast.parse(src, f, feature_version=(3, 8))
                    for n in ast.walk(tree):
                        mods = [a.name.split(".")[0] for a in n.names] if isinstance(n, ast.Import) else \
                            [n.module.split(".")[0]] if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module else []
                        for m in mods:
                            self.assertTrue(m in std or m == "quintet_rt", "%s imports %s" % (f, m))

    def test_launcher_is_executable_and_runs(self):
        launcher = os.path.join(ROOT, "runtime", "quintet-rt")
        self.assertTrue(os.access(launcher, os.X_OK))
        nobc = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([launcher, "doctor", "--json", "--project", self.tmpdir()], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=nobc)
        self.assertEqual(r.returncode, 2, r.stderr)  # --project is a global option: argparse usage error
        r = subprocess.run([launcher, "--project", self.tmpdir(), "doctor", "--json"], stdout=subprocess.PIPE,
                           env=dict(nobc, XDG_CONFIG_HOME=self.tmpdir(), QUINTET_STATE_DIR=self.tmpdir()))
        self.assertEqual(r.returncode, 0 if HAVE_BWRAP else 3)  # 3 = sandbox BLOCKED
        self.assertIn("sandbox", json.loads(r.stdout))

    def tmpdir(self):
        d = tempfile.mkdtemp(prefix="qrt-")
        self.addCleanup(shutil.rmtree, d, True)
        return d


if __name__ == "__main__":
    unittest.main()
