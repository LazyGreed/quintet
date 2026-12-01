"""Unit and integration tests for event-driven AF_UNIX + selectors notification (Python 3.8+ stdlib)."""
import io
import os
import signal
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import cli, events, notify, state, supervisor  # noqa: E402


class NotifyUnitTests(unittest.TestCase):
    def test_no_sleep_polling_in_wait_or_events(self):
        import inspect
        self.assertNotIn("time.sleep", inspect.getsource(supervisor.wait))
        self.assertNotIn("time.sleep", inspect.getsource(cli._events))

    def test_long_state_dir_falls_back_under_sun_path_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep = os.path.join(tmp, "a" * 40, "b" * 40, "c" * 40)
            os.makedirs(deep, mode=0o700)
            st = state.Store(deep)
            p, ext = notify.sock_path_for(st, "20261201T100000-abcdef")
            self.assertTrue(ext)
            self.assertLessEqual(len(p.encode("utf-8")), notify.SUN_PATH_LIMIT)

    def test_server_notify_and_instant_eof_on_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "notify.sock")
            sock = notify.bind_listener(sp)
            srv = notify.Server(sock, sp)
            client = notify._connect(sp)
            self.assertIsNotNone(client)
            client.setblocking(True)
            client.settimeout(1.0)
            self.assertEqual(client.recv(16), b"r\n")
            srv.notify("e")
            self.assertEqual(client.recv(16), b"e\n")
            srv.close()
            self.assertEqual(client.recv(16), b"")
            client.close()
            self.assertFalse(os.path.exists(sp))


class NotifyIntegrationTests(core.Base):
    def setUp(self):
        super().setUp()
        self.default_config()

    @core.needs_bwrap
    def test_wait_wakes_immediately_on_sigkill_without_polling(self):
        sid = self.dispatch("vera", "@fake sleep 60")
        core.until(lambda: self.meta(sid).get("child_pid"), what="child_pid")
        sup_pid = self.meta(sid)["supervisor"]["pid"]

        def killer():
            time.sleep(0.15)
            os.kill(sup_pid, signal.SIGKILL)

        t = threading.Thread(target=killer, daemon=True)
        t.start()
        t0 = time.monotonic()
        code, data = self.rt("wait", sid, "--timeout", 10)
        elapsed = time.monotonic() - t0
        t.join(timeout=2)
        self.assertEqual(code, 1)
        self.assertEqual(data["sessions"][0]["status"], "crashed")
        self.assertLess(elapsed, 3.0)

    @core.needs_bwrap
    def test_events_follow_streams_and_exits_cleanly(self):
        sid = self.dispatch("vera", "@fake text hello\n@fake sleep 0.2\n@fake result DONE")
        buf = io.StringIO()
        st = state.Store(self.state)
        rc = notify.follow_events(st, sid, 0, buf, reconcile_fn=supervisor.reconcile_one)
        self.assertEqual(rc, 0)
        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        types = [__import__("json").loads(ln)["type"] for ln in lines]
        self.assertIn("session.started", types)
        self.assertIn("text", types)
        self.assertEqual(types[-1], "session.finished")


if __name__ == "__main__":
    unittest.main()
