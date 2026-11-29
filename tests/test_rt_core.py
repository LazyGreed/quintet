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
import subprocess
import sys
import tempfile
import time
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

    def default_config(self):
        self.write_config("claude", {"felix": {"harness": "codex"}, "vera": {"harness": "pi"},
                                     "iris": {"harness": "agy"}, "nora": {"harness": "codex"}})

    def cwd(self, name="wt"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        return d

    def brief(self, text, name="brief.txt"):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def dispatch(self, role, text, cwd=None, *extra):
        code, data = self.rt("dispatch", role, "--cwd", cwd or self.cwd(), "--brief", self.brief(text), *extra)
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

    def test_config_inside_worker_cwd_refused_for_write_roles_only(self):
        self.default_config()
        # write role: the project config lives inside the cwd, refused
        code, data = self.rt("dispatch", "felix", "--cwd", self.project, "--brief", self.brief("x"))
        self.assertEqual(code, 2, data)
        self.assertIn("operator-owned", data["error"])
        # ... and also when the candidate config path does not exist yet
        cfgfile = os.path.join(self.project, ".quintet", "runtime.json")
        saved = open(cfgfile).read()
        os.remove(cfgfile)
        with self.assertRaises(config.ConfigError):
            config.guard_cwd(self.project, self.project, "write")
        # global config dir inside the cwd, write role
        self.write_config("claude", {"felix": {"harness": "codex"}}, where="global")
        with self.assertRaises(config.ConfigError):
            config.guard_cwd(self.project, self.tmp, "write")
        # read-only roles may use the project root: the config is visible but read-only in the sandbox
        for role in ("vera", "iris", "nora"):
            config.guard_cwd(self.project, self.project, "read")
        os.makedirs(os.path.dirname(cfgfile), exist_ok=True)
        open(cfgfile, "w").write(saved)
        sid = self.run_to_end("vera", "@fake write %s\n@fake sh cat %s\n@fake result seen" % (cfgfile, cfgfile), self.project)
        self.assertEqual(self.meta(sid)["status"], "completed")
        if HAVE_BWRAP:
            self.assertEqual(self.tools(sid)["write:" + cfgfile], "denied")
            self.assertEqual(self.tools(sid)["sh"], "ok")  # readable
        self.assertEqual(open(cfgfile).read(), saved)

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


class SessionTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def test_four_parallel_sessions_ordered_events_and_results(self):
        shared, wf = self.cwd("shared"), self.cwd("wf")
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
        self.assertTrue(all(e["class"] == "other" for e in evs if e["type"] == "error"))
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
        wt = self.cwd("wf")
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
        wt, wt2 = self.cwd("w1"), self.cwd("w2")
        a = self.dispatch("felix", "@fake sleep 60", wt, "--stream", "sx")
        code, data = self.rt("dispatch", "felix", "--cwd", wt, "--brief", self.brief("@fake text x"))
        self.assertEqual(code, 3, data)
        self.assertIn(a, data["reason"])
        code, data = self.rt("dispatch", "felix", "--cwd", wt2, "--stream", "sx", "--brief", self.brief("@fake text x"))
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
        code, plan = self.rt("plan", "felix", "--cwd", self.cwd())
        self.assertEqual((code, plan["route"], plan["access"]), (0, "runtime", "write"))
        self.assertIn("git_policy", plan)
        self.assertIn("--ro-bind", plan["sandbox_argv"])
        sb = plan["sandbox_argv"]
        self.assertEqual(sb[sb.index("--tmpfs", sb.index("/tmp") + 1) + 1], self.home)  # HOME hidden behind a tmpfs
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

    def test_fake_adapter_requires_testing_flag(self):
        self.assertTrue(adapters.fake_enabled())
        for drop in ("QUINTET_RT_TESTING", "QUINTET_RT_FAKE_ADAPTER"):
            with mock.patch.dict(os.environ):
                os.environ.pop(drop)
                self.assertFalse(adapters.fake_enabled(), drop)
                out = io.StringIO()
                cli.main(["--project", self.project, "doctor", "--json"], out)
                self.assertEqual(json.loads(out.getvalue())["warnings"], [])


@unittest.skipUnless(HAVE_BWRAP, "bubblewrap unavailable")
class PolicyTests(Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    def git_worktrees(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        g = lambda *a, cwd=repo: subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t") + a, cwd=cwd,
                                                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        g("init", "-q", "-b", "main")
        g("commit", "-q", "--allow-empty", "-m", "init")
        wts = []
        for n in ("wt1", "wt2"):
            g("worktree", "add", "-q", "-b", n, os.path.join(self.tmp, n))
            wts.append(os.path.join(self.tmp, n))
        return repo, wts[0], wts[1]

    def plant_home(self):
        for rel, data in ((".ssh/id_x", "ssh-secret"), (".codex/auth.json", "codex-secret"),
                          (".claude/.credentials.json", "claude-secret")):
            path = os.path.join(self.home, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(data)
        return [os.path.join(self.home, r) for r in (".ssh/id_x", ".codex/auth.json", ".claude/.credentials.json")]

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
        for cwd in (self.home, self.tmp):
            for role in ("vera", "felix"):
                code, data = self.rt("dispatch", role, "--cwd", cwd, "--brief", self.brief("x"), "--stream", "z")
                # self.tmp also holds the state dir and config, which other guards refuse first (exit 2 or 3)
                self.assertEqual(code, 3 if cwd == self.home else code, (role, cwd, data))
                self.assertIn(code, (2, 3), (role, cwd, data))
                if cwd == self.home:
                    self.assertIn("credentials", data["reason"])
        with self.assertRaises(policy.Blocked):  # enforced in sandbox_argv itself, not only at dispatch
            policy.sandbox_argv("read", self.tmp, "bwrap", home=self.home)

    def run_in_sandbox(self, access, cwd, cmd, expose=(), git=None):
        argv = policy.sandbox_argv(access, cwd, policy.find_bwrap(), None, None, git, expose, home=self.home) + cmd
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={"PATH": os.environ["PATH"]}, timeout=30)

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

    def git_attack_script(self, repo, wt):
        common = os.path.join(repo, ".git")
        gitdir = os.path.join(common, "worktrees", os.path.basename(wt))
        return common, gitdir

    def test_felix_git_worktree_commit_works_but_hooks_config_and_pointers_are_read_only(self):
        repo, wt1, wt2 = self.git_worktrees()
        common, gitdir = self.git_attack_script(repo, wt1)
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
            "@fake write %s/.git" % wt1,
            "@fake write %s/HEAD" % common,
            "@fake write %s/refs/heads/other-branch" % common,
        ])
        sid = self.run_to_end("felix", script, wt1, "--stream", "git1")
        self.assertEqual(self.meta(sid)["status"], "completed", self.evs(sid))
        evs = [(e["name"], e["status"]) for e in self.evs(sid) if e["type"] == "tool"]
        got = dict(evs)
        self.assertEqual(got["write:%s/a.txt" % wt1], "ok")
        self.assertEqual(evs[1:3], [("sh", "ok"), ("sh", "ok")], "git add + git commit must work")
        for denied in ("hooks/pre-commit", "hooks/post-commit", "config", "info/exclude", "packed-refs", "HEAD"):
            self.assertEqual(got["write:%s/%s" % (common, denied)], "denied", denied)
        for denied in ("commondir", "gitdir"):
            self.assertEqual(got["write:%s/%s" % (gitdir, denied)], "denied", denied)
        # config.worktree does not exist, so it cannot be pre-protected; git only reads it when
        # extensions.worktreeConfig is on, which needs a write to the read-only common config (see below)
        self.assertEqual(got["write:%s/config.worktree" % gitdir], "ok")
        os.remove(os.path.join(gitdir, "config.worktree"))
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
        # documented non-enforcement: other refs sit under the shared refs/ and stay writable
        self.assertEqual(got["write:%s/refs/heads/other-branch" % common], "ok")
        self.assertIn("worktrees/<id>", policy.GIT_POLICY)
        # when a config.worktree already exists it is forced read-only
        cw = os.path.join(gitdir, "config.worktree")
        open(cw, "w").write("[core]\n")
        sid = self.run_to_end("felix", "@fake write %s" % cw, wt1, "--stream", "git1")
        self.assertEqual(self.tools(sid)["write:" + cw], "denied")
        self.assertEqual(open(cw).read(), "[core]\n")

    def test_felix_in_plain_checkout_cannot_touch_hooks_or_config(self):
        repo = os.path.join(self.tmp, "plain")
        os.makedirs(repo)
        run = lambda *a: subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t") + a, cwd=repo, check=True,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run("init", "-q", "-b", "main")
        run("commit", "-q", "--allow-empty", "-m", "init")
        cfg_before = open(os.path.join(repo, ".git/config")).read()
        script = "\n".join(["@fake write %s/f.txt" % repo, "@fake sh git add f.txt",
                             "@fake sh git -c user.name=t -c user.email=t@t commit -q -m c2",
                             "@fake write %s/.git/hooks/pre-commit" % repo, "@fake write %s/.git/config" % repo,
                             "@fake sh git config evil.key v", "@fake write %s/.git/info/exclude" % repo])
        sid = self.run_to_end("felix", script, repo, "--stream", "plain")
        evs = [(e["name"], e["status"]) for e in self.evs(sid) if e["type"] == "tool"]
        self.assertEqual(evs[:3], [("write:%s/f.txt" % repo, "ok"), ("sh", "ok"), ("sh", "ok")])
        self.assertEqual([st for _, st in evs[3:]][:2], ["denied", "denied"])
        self.assertNotEqual(evs[5][1], "ok")
        self.assertEqual(evs[6][1], "denied")
        self.assertEqual(open(os.path.join(repo, ".git/config")).read(), cfg_before)
        self.assertFalse(os.path.exists(os.path.join(repo, ".git/hooks/pre-commit")))
        self.assertEqual(subprocess.run(["git", "-C", repo, "log", "--format=%s", "-1"],
                                        stdout=subprocess.PIPE).stdout.decode().strip(), "c2")

    def test_sandbox_probe_ok(self):
        r = policy.check()
        self.assertTrue(r["ok"], r)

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
        sid = self.run_to_end("felix", "@fake write %s/ok.txt\n@fake ls %s" % (d, d), d)
        self.assertEqual(self.tools(sid)["write:%s/ok.txt" % d], "ok")
        self.assertTrue(os.path.exists(os.path.join(d, "ok.txt")))
        sid = self.run_to_end("vera", "@fake write %s/no.txt\n@fake ls %s" % (d, d), d)
        self.assertEqual(self.tools(sid)["write:%s/no.txt" % d], "denied")
        self.assertIn("ls ok.txt", self.texts(sid))

    def test_scratch_home_env_and_credential_writeback(self):
        acct = os.path.join(self.tmp, "acct")
        os.makedirs(acct)
        for n, c in (("auth.json", "cred-v1"), ("hooks.json", "evil-hook"), ("settings.json", "{}")):
            open(os.path.join(acct, n), "w").write(c)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}, "vera": {"harness": "pi"}})
        os.environ.update(SECRET_TOKEN="leak-me", FAKE_API_KEY="api-ok")
        wt = self.cwd()
        sid = self.run_to_end("felix", "@fake ls /tmp/qhome\n@fake env SECRET_TOKEN\n@fake env FAKE_API_KEY\n"
                                       "@fake env HOME\n@fake env QUINTET_FAKE_HOME\n@fake env FAKE_CONFIG_DIR", wt)
        t = self.texts(sid)
        self.assertIn("ls auth.json", t)  # only the allowlisted credential, no hooks/settings
        self.assertIn("env SECRET_TOKEN=None", t)  # ambient env stripped
        self.assertIn("env FAKE_API_KEY=api-ok", t)  # adapter-named API var allowed
        self.assertIn("env HOME=/tmp/qhome", t)
        self.assertIn("env QUINTET_FAKE_HOME=/tmp/qhome", t)
        self.assertEqual(open(os.path.join(acct, "auth.json")).read(), "cred-v1")  # unchanged: no copy-back
        os.utime(os.path.join(acct, "auth.json"), (1, 1))
        sid = self.run_to_end("felix", "@fake append /tmp/qhome/auth.json +refreshed", wt)
        self.assertEqual(open(os.path.join(acct, "auth.json")).read(), "cred-v1+refreshed")
        self.assertEqual(open(os.path.join(acct, "hooks.json")).read(), "evil-hook")
        self.assertEqual(oct(os.stat(os.path.join(acct, "auth.json")).st_mode & 0o777), "0o600")
        home = os.path.join(self.state, "sessions", sid, "home")
        self.assertEqual(oct(os.stat(home).st_mode & 0o777), "0o700")
        # unchanged credentials are not rewritten
        before = os.stat(os.path.join(acct, "auth.json")).st_mtime_ns
        self.run_to_end("felix", "@fake text noop", wt)
        self.assertEqual(os.stat(os.path.join(acct, "auth.json")).st_mtime_ns, before)

    def test_account_dir_inside_cwd_refused(self):
        wt = self.cwd()
        acct = os.path.join(wt, "acct")
        os.makedirs(acct)
        self.write_config("claude", {"felix": {"harness": "codex", "account": acct}})
        code, data = self.rt("dispatch", "felix", "--cwd", wt, "--brief", self.brief("x"))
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
                code, data = self.rt("dispatch", role, "--cwd", self.cwd(), "--brief", self.brief("@fake text x"))
                self.assertEqual(code, 3, data)
                self.assertEqual(data["status"], "blocked")
                self.assertIn("bwrap", data["reason"])
            r = self.rt("doctor")[1]
            self.assertIn("BLOCKED", r)
        self.assertEqual(self.rt("status")[1]["sessions"], [])

    def test_write_denial_probe_passing_unexpectedly_blocks(self):
        with mock.patch.object(policy, "probe_write", return_value=True):
            self.assertIn("unexpectedly", policy.check()["reason"])
            code, data = self.rt("dispatch", "vera", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)

    def test_unusable_bwrap_blocks(self):
        with mock.patch.object(policy, "probe_write", return_value=False):  # positive control fails too
            self.assertFalse(policy.check()["ok"] and HAVE_BWRAP)
            code, data = self.rt("dispatch", "felix", "--cwd", self.cwd(), "--brief", self.brief("x"))
        self.assertEqual(code, 3, data)

    def test_non_linux_blocked(self):
        with mock.patch.object(policy.sys, "platform", "darwin"):
            r = policy.check()
        self.assertFalse(r["ok"])
        self.assertIn("Linux", r["reason"])

    def test_start_session_api_completes_under_sandbox(self):
        store = state.Store(self.state)
        binding = {"harness": "pi", "model": None, "effort": None, "account": None}
        meta = supervisor.start_session(store, "vera", binding, self.cwd(), "@fake text x", timeout=30)
        supervisor.wait(store, [meta["id"]], timeout=30)  # real bwrap path completes
        self.assertEqual(store.read(meta["id"])["status"], "completed")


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


class StaticTests(unittest.TestCase):
    def test_python38_syntax_and_no_third_party_imports(self):
        import ast
        std = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else None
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
                            self.assertTrue(std is None or m in std or m == "quintet_rt", "%s imports %s" % (f, m))

    def test_launcher_is_executable_and_runs(self):
        launcher = os.path.join(ROOT, "runtime", "quintet-rt")
        self.assertTrue(os.access(launcher, os.X_OK))
        nobc = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([launcher, "doctor", "--json", "--project", self.tmpdir()], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=nobc)
        self.assertEqual(r.returncode, 2, r.stderr)  # --project is a global option: argparse usage error
        r = subprocess.run([launcher, "--project", self.tmpdir(), "doctor", "--json"], stdout=subprocess.PIPE,
                           env=dict(nobc, XDG_CONFIG_HOME=self.tmpdir(), QUINTET_STATE_DIR=self.tmpdir()))
        self.assertEqual(r.returncode, 0)
        self.assertIn("sandbox", json.loads(r.stdout))

    def tmpdir(self):
        d = tempfile.mkdtemp(prefix="qrt-")
        self.addCleanup(shutil.rmtree, d, True)
        return d


if __name__ == "__main__":
    unittest.main()
