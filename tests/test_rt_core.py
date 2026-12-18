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
HAVE_GIT = shutil.which("git") is not None
HAVE_FIND = shutil.which("find") is not None and shutil.which("cat") is not None
needs_bwrap = lambda fn: fn  # the OS sandbox is gone; the name stays so older decorators still run
HAVE_BWRAP = True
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
        protected_pids = (os.getpid(), os.getpgrp())
        for sid in (os.listdir(os.path.join(root, "sessions")) if os.path.isdir(os.path.join(root, "sessions")) else []):
            try:
                with open(os.path.join(root, "sessions", sid, "session.json")) as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                continue
            sup = meta.get("supervisor")
            sup = sup if isinstance(sup, dict) else {}
            for pid, token in ((sup.get("pid"), sup.get("token")), (meta.get("child_pid"), meta.get("child_token"))):
                if type(pid) is not int or pid <= 1 or pid in protected_pids or not token:
                    continue
                try:
                    pgid = os.getpgid(pid)
                    if state.pid_token(pid) != token:
                        continue
                    if pgid == pid:
                        os.killpg(pid, signal.SIGKILL)
                    else:
                        os.kill(pid, signal.SIGKILL)
                except (OSError, OverflowError):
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
            for binding in [v["main"], *v["agents"].values()]:
                self.assertEqual(binding.pop("permissions"), "role")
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

    def test_same_harness_bypass_routes_runtime_without_inheriting_main_permissions(self):
        cfg = config.merge(config.validate({"version": 1, "main": {"harness": "codex", "permissions": "bypass"},
                                          "agents": {"vera": {"harness": "codex", "permissions": "bypass"}}}))
        self.assertEqual(config.route(cfg, "vera"), "runtime")
        self.assertEqual(cfg["agents"]["nora"]["permissions"], "role")
        self.assertEqual(config.route(cfg, "nora"), "native")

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
            {"version": 1, "main": {"harness": "pi", "permissions": "yolo"}},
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
        self.assertEqual(cfg["agents"]["iris"], {"harness": "claude", "model": None, "effort": None, "account": None,
                                                  "permissions": "role"})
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
            target = os.path.join(self.project, "worker-write.txt")
            sid = self.run_to_end(role, "@fake write %s\n@fake sh cat %s\n@fake result seen" % (target, cfgfile),
                                  self.project)
            self.assertEqual(self.meta(sid)["status"], "completed", role)
            self.assertEqual(self.tools(sid)["write:" + target], "ok", role)  # host execution, no mount denial
            self.assertEqual(self.tools(sid)["sh"], "ok", role)  # config stays readable
            self.assertTrue(os.path.isfile(target), role)
            os.remove(target)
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

    def orphan_fixture(self):
        pid_file = os.path.join(self.tmp, "orphan.pid")
        stop_file = os.path.join(self.tmp, "stop-orphan")
        script = self.brief("import os, pathlib, time\n"
                            "pathlib.Path(%r).write_text(str(os.getpid()))\n"
                            "stop = pathlib.Path(%r)\n"
                            "for _ in range(1200):\n"
                            "    if stop.exists():\n"
                            "        break\n"
                            "    time.sleep(0.05)\n" % (pid_file, stop_file), "orphan.py")
        return "@fake sh %s %s" % (sys.executable, script), pid_file, stop_file

    def pidfd_group_supported(self, pid):
        try:
            fd = os.pidfd_open(pid)
            try:
                signal.pidfd_send_signal(fd, 0, None, supervisor._PIDFD_SIGNAL_PROCESS_GROUP)
            finally:
                os.close(fd)
        except (AttributeError, OSError, TypeError):
            return False
        return True

    def test_supervisor_sigkill_reconcile_crashed_then_resume_same_native_id(self):
        wt = self.wt("wf")
        prompt, pid_file, stop_file = self.orphan_fixture()
        sid = self.dispatch("felix", prompt, wt, "--stream", "s9")
        until(lambda: os.path.isfile(pid_file) and os.path.getsize(pid_file), what="orphan fixture ready")
        native = until(lambda: self.meta(sid)["native_session_id"], what="native session id")
        sup = self.meta(sid)["supervisor"]
        self.assertEqual(sup["token"], state.pid_token(sup["pid"]))
        child = self.meta(sid)["child_pid"]
        self.assertEqual(self.meta(sid)["child_token"], state.pid_token(child))
        automatic = self.pidfd_group_supported(child)
        os.kill(sup["pid"], signal.SIGKILL)
        until(lambda: not pid_alive(sup["pid"]), what="supervisor gone")
        self.assertTrue(pid_alive(child), "the test harness must survive until reconciliation")
        code, data = self.rt("dispatch", "felix", "--cwd", wt, "--owned", "different/**",
                             "--brief", self.brief("@fake text competing-writer"))
        self.assertEqual(code, 3, data)
        self.assertIn("lease", data["reason"])
        self.assertEqual(self.meta(sid)["status"], "running")  # stale until reconciled
        if not automatic:
            code, data = self.rt("reconcile")
            self.assertEqual((code, data["crashed"]), (3, []), data)
            self.assertIn("manually", data["recovery_blocked"][sid])
            open(stop_file, "w").close()
            until(lambda: not supervisor._group_alive(child), what="manually stopped orphan group")
        code, data = self.rt("reconcile")
        self.assertEqual((code, data), (0, {"crashed": [sid]}))
        m = self.meta(sid)
        self.assertEqual((m["status"], m["native_session_id"]), ("crashed", native))
        fin = self.evs(sid)[-1]
        self.assertEqual((fin["type"], fin["status"], fin["native_session_id"]), ("session.finished", "crashed", native))
        self.assertFalse(pid_alive(child), "reconcile must stop the orphan before publishing terminal status")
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

    def test_normal_finish_stops_harness_group_members_before_releasing_claim(self):
        _, wt1, wt2 = self.git_worktrees()
        pid_file = os.path.join(self.tmp, "grandchild.pid")
        script = self.brief("import pathlib, subprocess, sys\n"
                            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                            "pathlib.Path(%r).write_text(str(child.pid))\n" % pid_file, "grandchild.py")
        sid = self.run_to_end("felix", "@fake sh %s %s" % (sys.executable, script), wt1, "--owned", "shared/**")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        self.assertEqual(self.meta(sid)["exit_code"], 0)
        with open(pid_file) as f:
            grandchild = int(f.read())
        self.assertFalse(pid_alive(grandchild), "the process group must stop before terminal publication")
        replacement = self.run_to_end("felix", "@fake text replacement", wt2, "--owned", "shared/**")
        self.assertEqual(self.meta(replacement)["status"], "completed", self.evs(replacement))

    def test_reconcile_stops_harness_group_members_before_releasing_claim(self):
        _, wt1, wt2 = self.git_worktrees()
        prompt, pid_file, stop_file = self.orphan_fixture()
        sid = self.dispatch("felix", prompt, wt1, "--owned", "shared/**")
        until(lambda: os.path.isfile(pid_file) and os.path.getsize(pid_file), what="grandchild pid")
        with open(pid_file) as f:
            grandchild = int(f.read())
        meta = self.meta(sid)
        child = meta["child_pid"]
        self.assertEqual(os.getpgid(grandchild), child)
        automatic = self.pidfd_group_supported(child)
        os.kill(meta["supervisor"]["pid"], signal.SIGKILL)
        until(lambda: not pid_alive(meta["supervisor"]["pid"]), what="supervisor gone")
        self.assertTrue(pid_alive(grandchild))
        if not automatic:
            code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--owned", "shared/**",
                                 "--brief", self.brief("@fake text replacement"))
            self.assertEqual(code, 3, data)
            self.assertIn("manually", data["reason"])
            claim = os.path.join(meta["git"]["common"], "quintet-rt", "claims", sid + ".json")
            self.assertTrue(os.path.isfile(claim))
            self.assertEqual(self.meta(sid)["status"], "running")
            open(stop_file, "w").close()
            until(lambda: not supervisor._group_alive(child), what="manually stopped orphan group")
        # A competing claim reconciles the old session before taking ownership.
        new = self.run_to_end("felix", "@fake text replacement", wt2, "--owned", "shared/**")
        self.assertEqual(self.meta(new)["status"], "completed", self.evs(new))
        self.assertEqual(self.meta(sid)["status"], "crashed")
        self.assertFalse(pid_alive(grandchild))

    def test_wait_notices_dead_supervisor(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        child = until(lambda: self.meta(sid)["child_pid"])
        automatic = self.pidfd_group_supported(child)
        os.kill(self.meta(sid)["supervisor"]["pid"], signal.SIGKILL)
        if not automatic:
            until(lambda: not supervisor._group_alive(child), what="orphan exiting on stdin EOF")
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
        with open("/proc/%d/cmdline" % child, "rb") as fh:
            cmdline = fh.read()
        self.assertNotIn(b"bwrap", cmdline)
        self.assertNotIn(b"--dangerously-skip-permissions", cmdline)
        with open(os.path.join(self.state, "sessions", sid, "prompt.txt")) as fh:
            prompt = fh.read()
        self.assertIn(marker, prompt)
        self.assertIn("Role: vera", prompt)
        self.assertIn("read-only", prompt)
        self.assertIn("do not delegate", prompt)
        self.assertIn("# Vera", prompt)  # role profile prepended
        n = [t for t in self.texts(sid) if t.startswith("prompt-bytes=")][0]
        self.assertEqual(n, "prompt-bytes=%d" % len(prompt.encode()))  # prompt travelled on stdin
        self.rt("cancel", sid)
        self.rt("wait", sid, "--timeout", 20)

    def test_plan_shows_route_argv_and_added_env_keys_only(self):
        os.environ["SECRET_TOKEN"] = "s3cr3t-value"
        code, plan = self.rt("plan", "felix", "--cwd", self.wt())
        self.assertEqual((code, plan["route"], plan["access"], plan["permissions"]), (0, "runtime", "write", "role"))
        self.assertIn("git_policy", plan)
        self.assertNotIn("sandbox_argv", plan)
        self.assertNotIn("bwrap", plan["argv"])
        self.assertEqual(plan["env"], "inherits parent environment")
        self.assertIn("QUINTET_WORKER", plan["env_keys"])
        self.assertNotIn("SECRET_TOKEN", plan["env_keys"])
        self.assertNotIn("s3cr3t-value", json.dumps(plan))
        self.assertEqual(self.rt("plan", "nora", "--json", "--cwd", self.cwd())[1]["access"], "read")

    def test_doctor_reports_adapters_and_matrix_without_a_sandbox(self):
        out = io.StringIO()
        self.assertEqual(cli.main(["--project", self.project, "doctor", "--json"], out), 0)
        r = json.loads(out.getvalue())
        self.assertNotIn("sandbox", r)
        self.assertTrue(r["dispatch_ready"])
        row = [m for m in r["matrix"] if m["role"] == "vera"][0]
        for k in ("tool_restriction", "filesystem_restriction", "network_restriction", "advisory"):
            self.assertIn(k, row)
        self.assertIn("read-only", row["filesystem_restriction"])
        self.assertIn("host filesystem", row["filesystem_restriction"])
        felix = [m for m in r["matrix"] if m["role"] == "felix"][0]
        self.assertIn("linked worktree", felix["filesystem_restriction"])
        self.assertIn("not enforced", felix["network_restriction"])
        shown = self.rt("doctor")[1]
        self.assertNotIn("sandbox:", shown)
        self.assertIn("TEST MODE", r["warnings"][0])
        self.assertIn("WARNING: TEST MODE", shown.splitlines()[0])


class PolicyTests(Base):
    """Host execution keeps the accidental-destruction check, linked worktrees, and credential redaction."""

    def setUp(self):
        super().setUp()
        self.default_config()

    def test_check_cwd_refuses_root_home_and_runtime_dir(self):
        import pwd
        home = os.environ["HOME"]
        for bad in ("/", home, os.path.dirname(home), pwd.getpwuid(os.getuid()).pw_dir, "/root",
                    "/run/user/%d" % os.getuid(), "/run/user"):
            with self.assertRaises(policy.Blocked):
                policy.check_cwd(bad)
        policy.check_cwd(self.cwd())

    def test_worker_inherits_host_env_and_redacts_credential_files(self):
        acct = os.path.join(self.tmp, "acct")
        os.makedirs(acct)
        secret_path = os.path.join(acct, "auth.json")
        with open(secret_path, "w") as fh:
            fh.write('{"token": "ACCOUNT-SECRET-VALUE"}')
        self.allow_accounts(acct)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}})
        os.environ["SECRET_TOKEN"] = "AMBIENT-SECRET-VALUE"
        wt = self.wt()
        marker = os.path.join(wt, "visible.txt")
        with open(marker, "w") as fh:
            fh.write("visible-marker")
        sid = self.run_to_end("felix", "@fake env HOME\n@fake env SECRET_TOKEN\n@fake env QUINTET_FAKE_HOME\n"
                                       "@fake read %s\n@fake read %s" % (secret_path, marker), wt)
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        t = "\n".join(self.texts(sid))
        self.assertIn("env HOME=%s" % os.environ["HOME"], t)
        self.assertIn("env SECRET_TOKEN=[REDACTED]", t)  # set in the worker; token-shaped names are masked
        self.assertIn("env QUINTET_FAKE_HOME=%s" % os.path.realpath(acct), t)
        self.assertNotIn("ACCOUNT-SECRET-VALUE", t)
        self.assertIn("[REDACTED]", t)
        self.assertIn("visible-marker", t)
        self.assertFalse(os.path.isdir(os.path.join(self.state, "sessions", sid, "home")))
        with open(os.path.join(self.state, "sessions", sid, "events.jsonl")) as fh:
            raw = fh.read()
        self.assertNotIn("ACCOUNT-SECRET-VALUE", raw)

    def test_harness_stderr_is_redacted_before_the_log(self):
        secret = "STDERR-SECRET-VALUE"
        red = events.Redactor([secret])
        r, w = os.pipe()
        path = os.path.join(self.tmp, "harness.stderr")
        thread = supervisor._spawn_file_redactor(r, path, red)
        os.write(w, ("before " + secret + " after\n").encode())
        os.close(w)
        thread.join(2)
        with open(path) as fh:
            logged = fh.read()
        self.assertNotIn(secret, logged)
        self.assertIn("[REDACTED]", logged)

    def test_cancel_before_launch_does_not_start_the_harness(self):
        store = state.Store(self.state)
        sid = "cancel-before-launch"
        meta = {"id": sid, "role": "vera", "access": "read", "stream": None, "harness": "pi",
                "model": None, "effort": None, "account": None, "permissions": "role",
                "cwd": self.cwd(), "owned_paths": [], "timeout": 30, "resume_of": None,
                "resume_id": None, "native_session_id": None, "supervisor": None,
                "child_pid": None, "status": "starting", "git": None,
                "notify_sock": os.path.join(self.tmp, "n.sock"),
                "created_at": events.now(), "started_at": None, "finished_at": None, "operation": None}
        store.create(sid, meta, "@fake sleep 30")
        open(store.path(sid, "cancel"), "w").close()
        prev = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            supervisor.run(store, sid)
        finally:
            for s, h in prev.items():
                signal.signal(s, h)
        done = store.read(sid)
        self.assertEqual(done["status"], "cancelled")
        self.assertIsNone(done["child_pid"])
        self.assertEqual([e["status"] for e in self.evs(sid) if e["type"] == "session.finished"], ["cancelled"])

    @needs_git
    def test_write_role_still_requires_a_linked_worktree_and_can_commit(self):
        repo, wt1, _ = self.git_worktrees()
        with self.assertRaises(policy.Blocked):
            policy.require_linked_worktree(repo)
        sid = self.run_to_end("felix", "@fake write %s/ok.txt\n@fake sh git add ok.txt\n"
                                       "@fake sh git -c user.name=t -c user.email=t@t commit -q -m from-felix" % wt1,
                              wt1, "--stream", "pol", "--owned", "ok.txt")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        self.assertTrue(os.path.exists(os.path.join(wt1, "ok.txt")))
        log = subprocess.run(["git", "-C", wt1, "log", "--format=%s", "-1"], stdout=subprocess.PIPE).stdout.decode().strip()
        self.assertEqual(log, "from-felix")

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

    def test_credential_values_redacts_token_shaped_and_skips_benign_metadata(self):
        acct = os.path.join(self.tmp, "acct-meta")
        os.makedirs(acct)
        with open(os.path.join(acct, "auth.json"), "w") as fh:
            json.dump({
                "own": "TOKEN_OWN",
                "provider": "anthropic",
                "scope": "user:inference",
                "expires": "2026-12-18T14:22:34Z",
                "url": "https://api.example.com/v1/TOKEN_OWN",
                "path": "/home/user/.config/TOKEN_OWN",
            }, fh)
        cred = types.SimpleNamespace(env_var="TEST_ACCT", default_dir=None, files=("auth.json",), api_env=())
        vals = policy.credential_values(cred, env={}, account=acct)
        self.assertIn("TOKEN_OWN", vals)
        for benign in ("anthropic", "user:inference", "2026-12-18T14:22:34Z",
                       "https://api.example.com/v1/TOKEN_OWN", "/home/user/.config/TOKEN_OWN"):
            self.assertNotIn(benign, vals)

    def test_owned_overlap_rejects_traversal_and_control_chars_and_disjoint_globs(self):
        for bad in ("../a.py", "src/../a.py", "src/a\x00.py", "src/a\n.py", "src/a\x7f.py"):
            with self.assertRaises(ValueError):
                policy.owned_overlap(bad, "src/a.py")
        self.assertFalse(policy.owned_overlap("src/*.py", "src/*.js"))
        self.assertFalse(policy.owned_overlap("src/a/**", "src/b/**"))
        self.assertTrue(policy.owned_overlap("src/*.py", "src/app.py"))

    def test_gates_normalize_pattern_rejects_control_chars(self):
        from quintet_rt import gates
        for bad in ("src/a\x00.py", "src/a\n.py", "src/a\x1f.py", "src/a\x7f.py"):
            with self.assertRaises(ValueError):
                gates.normalize_pattern(bad)

    def test_recovery_status_missing_scope_returns_empty_scopes(self):
        from quintet_rt import recovery
        tstore = recovery.TaskStore(os.path.join(self.tmp, "tstore"), project=self.project)
        self.assertEqual(tstore.recovery_status(scope="missing")["scopes"], {})
        tstore._recovery_status = {"limit": 3, "stagnation_limit": 2,
                                   "scopes": {"a": {"state": "ready"}}, "initialized": True}
        self.assertEqual(tstore.recovery_status(scope="missing", reuse=True)["scopes"], {})
        self.assertEqual(tstore.recovery_status(scope="a", reuse=True)["scopes"], {"a": {"state": "ready"}})

    def test_events_normalize_rejects_bool_and_nonfinite_cost_usd(self):
        for bad in (True, False, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                events.normalize({"type": "usage", "input": 1, "output": 2, "cost_usd": bad})
        self.assertEqual(events.normalize({"type": "usage", "input": 1, "output": 2, "cost_usd": 0.25})["cost_usd"], 0.25)
        self.assertIsNone(events.normalize({"type": "usage", "input": 1, "output": 2, "cost_usd": None})["cost_usd"])


class BlockedTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def test_missing_adapter_binary_blocks_dispatch_without_bwrap(self):
        os.environ.pop("QUINTET_RT_FAKE_ADAPTER", None)
        empty = os.path.join(self.tmp, "empty-bin")
        os.makedirs(empty)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text x"))
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "blocked")
        self.assertNotIn("bwrap", data["reason"])
        self.assertIn("not found", data["reason"])
        self.assertEqual(self.rt("status")[1]["sessions"], [])

    def test_auth_failure_does_not_block_dispatch_or_doctor(self):
        from quintet_rt import adapters
        broken = {"binary": "/x/pi", "version": "1", "auth": "missing", "usable": False, "class": "auth",
                  "reason": "not logged in"}
        with mock.patch.object(adapters.fake.Adapter, "probe", return_value=broken):
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text hi"))
            self.assertEqual(code, 0, data)
            doc = self.rt("doctor", "--json")[1]
        self.assertTrue(doc["dispatch_ready"], doc["not_ready"])
        self.assertEqual(doc["not_ready"], [])
        self.rt("wait", data["session"], "--timeout", 20)

    def test_pi_bypass_blocks_plan_doctor_and_dispatch(self):
        self.write_config("pi", {"vera": {"harness": "pi", "permissions": "bypass"}})
        code, doc = self.rt("doctor", "--strict", "--json")
        self.assertEqual(code, 3, doc)
        self.assertTrue(any("vera" in w and "bypass" in w and "pi" in w for w in doc["warnings"]), doc["warnings"])
        code, plan = self.rt("plan", "vera", "--cwd", self.cwd())
        self.assertEqual((code, plan["route"], plan["permissions"]), (0, "runtime", "bypass"), plan)
        self.assertIn("does not support permission bypass", plan["blocked"])
        self.assertNotIn("argv", plan)
        code, res = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual((code, res["reason"]), (3, plan["blocked"]))
        self.assertEqual(self.rt("status")[1]["sessions"], [])

    def test_root_cwd_is_a_synchronous_block(self):
        code, data = self.rt("dispatch", "vera", "--cwd", "/", "--brief", self.brief("x"))
        self.assertEqual((code, data["status"]), (3, "blocked"), data)
        self.assertTrue("root" in data["reason"] or "inside" in data["reason"], data)
        self.assertEqual(self.rt("status")[1]["sessions"], [])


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

    def test_status_and_reconcile_isolate_blocked_orphans(self):
        st = state.Store(self.state)
        dead_supervisor = {"pid": 2, "token": None}
        blocked = self.fake_session(st, supervisor=dead_supervisor, child_pid=200)
        gone = self.fake_session(st, supervisor=dead_supervisor)
        with mock.patch.object(state, "pid_token", return_value=None), \
                mock.patch.object(supervisor, "_group_alive", return_value=True) as group_alive, \
                mock.patch.object(os, "killpg") as killpg:
            code, data = self.rt("status", gone)
            self.assertEqual(code, 0, data)
            self.assertEqual([s["id"] for s in data["sessions"]], [gone])
            self.assertEqual(data["sessions"][0]["status"], "crashed")
            group_alive.assert_not_called()

            another = self.fake_session(st, supervisor=dead_supervisor)
            code, result = self.rt("reconcile")
            self.assertEqual((code, result["crashed"]), (3, [another]), result)
            reasons = result["recovery_blocked"]
            self.assertEqual(list(reasons), [blocked])
            self.assertIn("manually", reasons[blocked])

            code, data = self.rt("status")
            self.assertEqual(code, 0, data)
            sessions = {session["id"]: session for session in data["sessions"]}
            self.assertEqual(set(sessions), {gone, another, blocked})
            self.assertEqual(sessions[blocked]["status"], "running")
            self.assertEqual(sessions[blocked]["recovery_blocked"], reasons[blocked])
            for sid in (gone, another):
                self.assertEqual(sessions[sid]["status"], "crashed")
                self.assertNotIn("recovery_blocked", sessions[sid])

            group_alive.return_value = False
            self.assertEqual(self.rt("reconcile"), (0, {"crashed": [blocked]}))
            killpg.assert_not_called()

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

    def test_doctor_exit_code_does_not_depend_on_a_sandbox(self):
        code, data = self.rt("doctor", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("sandbox", data)
        self.assertTrue(data["dispatch_ready"])
        self.assertEqual(self.rt("doctor")[0], 0)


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
                             ("resume", sid, "--brief", self.brief("x")), ("cancel", sid), ("reconcile",),
                             ("status",), ("wait", sid, "--timeout", "1"), ("result", sid),
                             ("status-multi", "--project", self.project),
                             ("wait-multi", "--project-session", "%s:%s" % (self.project, sid), "--timeout", "1"),
                             ("events", sid, "--follow")):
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

    # ---- m8: timeout validation (ADR 0009 unlimited-by-zero) ----
    @needs_bwrap
    def test_non_positive_or_non_finite_timeout_is_a_usage_error(self):
        sid = self.run_to_end("vera", "@fake text a")
        for t in ("-1", "-0.5", "nan", "inf"):
            for argv in (("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x")),
                         ("resume", sid, "--brief", self.brief("x"))):
                code, data = self.rt(*argv, "--timeout=" + t)
                self.assertEqual(code, 2, (t, argv[0], data))
        self.assertEqual(len(self.rt("status")[1]["sessions"]), 1)
        # --timeout=0 is allowed (unlimited-by-zero per ADR 0009)
        code, data0 = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text zero"), "--timeout=0")
        self.assertEqual(code, 0, data0)
        self.rt("wait", data0["session"], "--timeout", 20)
        self.assertEqual(self.meta(data0["session"])["status"], "completed")
        self.assertEqual(self.meta(data0["session"])["timeout"], 0.0)
        code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text ok"), "--timeout=30")
        self.assertEqual(code, 0, data)
        self.rt("wait", data["session"], "--timeout", 20)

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
            shown = self.rt("doctor")[1]
        self.assertEqual(code, 0)
        self.assertTrue(r["dispatch_ready"])  # auth is not an execution gate
        self.assertNotIn("not logged in", " ".join(r["not_ready"]))
        self.assertNotIn("not ready: ", shown)
        missing_bin = {"binary": "", "version": "", "auth": "unknown", "usable": False, "class": "binary",
                       "reason": "not found"}
        with mock.patch.object(fake.Adapter, "probe", return_value=missing_bin):
            code, r = self.doctor()
        self.assertEqual(code, 0)
        self.assertFalse(r["dispatch_ready"])
        self.assertIn("binary missing", " ".join(r["not_ready"]))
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
        self.assertNotIn("--share-net", policy.NETWORK_POLICY)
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

    @needs_git
    def test_f3_stale_writer_with_unregistered_child_keeps_its_claim_while_leased(self):
        _, wt1, wt2 = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        sid = "20200101T000000-aaaaaa"
        store = state.Store(self.state)
        store.create(sid, {"status": "running", "access": "write", "cwd": wt1, "child_pid": None,
                           "supervisor": {"pid": os.getpid(), "token": "nonmatching-token"}}, "")
        fd = supervisor._worktree_lease(common, wt1, sid)
        try:
            claim = supervisor.claim_owned(common, sid, self.state, ["src/**"], wt1)
            for status in ("running", "crashed"):
                store.update(sid, status=status)
                code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--owned", "src/a.py",
                                     "--brief", self.brief("@fake text overlapping"))
                self.assertEqual(code, 3, data)
                self.assertIn(sid, data["reason"])
                self.assertIn("lease", data["reason"])
                self.assertTrue(os.path.isfile(claim))
            disjoint = self.run_to_end("felix", "@fake text disjoint", wt2, "--owned", "docs/**")
            self.assertEqual(self.meta(disjoint)["status"], "completed", self.evs(disjoint))
            self.assertTrue(os.path.isfile(claim))
        finally:
            os.close(fd)
        replacement = self.run_to_end("felix", "@fake text replacement", wt2, "--owned", "src/a.py")
        self.assertEqual(self.meta(replacement)["status"], "completed", self.evs(replacement))
        self.assertFalse(os.path.isfile(claim))

    def test_claim_listing_requires_access(self):
        store = state.Store(self.state)
        common = self.cwd("common")
        supervisor._owned_conflict(store, "new", ["src/**"], common)  # missing directory
        with mock.patch.object(os, "listdir", side_effect=PermissionError(13, "access denied")):
            with self.assertRaisesRegex(policy.Blocked, "cannot list ownership claims"):
                supervisor._owned_conflict(store, "new", ["src/**"], common)

    def test_unreadable_or_invalid_claim_survives_grace(self):
        store = state.Store(self.state)
        common = self.cwd("common")
        path = supervisor.claim_owned(common, "old", self.state, ["src/**"], self.cwd())
        stale = time.time() - 2 * supervisor.ACTIVE_GRACE
        with mock.patch.object(supervisor, "_read_json", side_effect=PermissionError(13, "access denied")):
            os.utime(path, (stale, stale))
            with self.assertRaisesRegex(policy.Blocked, "cannot read ownership claim"):
                supervisor._owned_conflict(store, "new", ["src/**"], common)
        for data in ("{invalid", '{"sid": 42}', '{"sid":"old","owned":[]}'):
            with self.subTest(data=data):
                with open(path, "w") as f:
                    f.write(data)
                os.utime(path, (stale, stale))
                with self.assertRaisesRegex(policy.Blocked, "ownership claim"):
                    supervisor._owned_conflict(store, "new", ["src/**"], common)
                self.assertTrue(os.path.isfile(path))

    @needs_git
    def test_legacy_terminal_claim_uses_session_worktree_before_reclaiming(self):
        _, wt1, wt2 = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        store = state.Store(self.state)
        sid = "legacy-terminal"
        store.create(sid, {"status": "completed", "access": "write", "cwd": wt1}, "")
        path = supervisor.claim_owned(common, sid, self.state, ["src/**"], wt1)
        with open(path) as f:
            claim = json.load(f)
        del claim["cwd"]
        with open(path, "w") as f:
            json.dump(claim, f)
        fd = supervisor._worktree_lease(common, wt1, sid)
        try:
            with self.assertRaisesRegex(policy.Blocked, "lease"):
                supervisor._owned_conflict(store, "new", ["src/a.py"], common)
        finally:
            os.close(fd)
        replacement = self.run_to_end("felix", "@fake text replacement", wt2, "--owned", "src/a.py")
        self.assertEqual(self.meta(replacement)["status"], "completed", self.evs(replacement))
        self.assertFalse(os.path.exists(path))

    @needs_bwrap
    @needs_git
    def test_f3_a_claim_without_a_session_record_fails_closed_within_grace_then_expires(self):
        repo, wt1, _ = self.git_worktrees()
        common = policy.git_dirs(wt1)[1]
        # Simulate a dispatcher dying before it records the session.
        supervisor.claim_owned(common, "20200101T000000-aaaaaa", self.state, ["src/**"], wt1)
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
        self.assertIn("LINKED worktree", t)
        self.assertIn("--owned", t)
        self.assertNotIn("private refs", t)
        self.assertNotIn("bubblewrap", t.lower())

    @needs_bwrap
    def test_config_limits_wired_into_supervisor_and_quota(self):
        quota_db = os.path.join(self.tmp, "quota.sqlite3")
        cfg_dir = os.path.join(self.xdg, "quintet")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "runtime.json"), "w") as f:
            json.dump({
                "version": 1,
                "main": {"harness": "claude"},
                "agents": {"vera": {"harness": "pi"}},
                "limits": {
                    "max_workers": 1,
                    "timeout_sec": 42,
                    "max_output_bytes": 256,
                    "max_stderr_bytes": 128,
                },
            }, f)
        with mock.patch.dict(os.environ, {"QUINTET_QUOTA_DB": quota_db}):
            code, d1 = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake sleep 30"))
            self.assertEqual(code, 0, d1)
            s1 = d1["session"]
            self.assertEqual(self.meta(s1)["timeout"], 42)
            self.assertEqual(self.meta(s1)["max_output_bytes"], 256)
            self.assertEqual(self.meta(s1)["max_stderr_bytes"], 128)
            until(lambda: self.meta(s1).get("child_pid"), what="child pid")

            # Second concurrent worker blocked by max_workers=1.
            code2, d2 = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("@fake text nope"))
            self.assertEqual(code2, 3, d2)
            self.assertIn("max_workers", d2["reason"])

            # Cancel first worker -> slot released -> new worker succeeds and respects output/stderr caps.
            self.rt("cancel", s1)
            self.rt("wait", s1, "--timeout", 20)
            code3, d3 = self.rt(
                "dispatch", "vera", "--cwd", self.cwd(),
                "--brief", self.brief("@fake text " + ("x" * 400) + "\n@fake stderr " + ("e" * 300)),
            )
            self.assertEqual(code3, 0, d3)
            s3 = d3["session"]
            self.rt("wait", s3, "--timeout", 20)
            self.assertEqual(self.meta(s3)["status"], "completed")
            raw_content = self.slurp(self.state, "sessions", s3, "raw.jsonl")
            self.assertIn("raw.jsonl truncated", raw_content)
            # Verify _spawn_file_redactor enforces configured max_bytes cap.
            err_path = os.path.join(self.tmp, "capped.stderr")
            r_fd, w_fd = os.pipe()
            t_err = supervisor._spawn_file_redactor(r_fd, err_path, events.DEFAULT_REDACTOR, max_bytes=128)
            os.write(w_fd, (b"e" * 300) + b"\n")
            os.close(w_fd)
            t_err.join(5)
            with open(err_path, "r", encoding="utf-8") as fh:
                self.assertIn("truncated: stderr size cap reached", fh.read())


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
        self.assertEqual(r.returncode, 0, r.stdout)
        body = json.loads(r.stdout)
        self.assertNotIn("sandbox", body)
        self.assertIn("dispatch_ready", body)

    def tmpdir(self):
        d = tempfile.mkdtemp(prefix="qrt-")
        self.addCleanup(shutil.rmtree, d, True)
        return d


if __name__ == "__main__":
    unittest.main()
