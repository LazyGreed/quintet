"""Unit and integration tests for event-driven AF_UNIX + selectors notification (Python 3.8+ stdlib)."""
import fcntl
import io
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_rt_core as core  # noqa: E402
from quintet_rt import cli, events, notify, policy, state, supervisor  # noqa: E402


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
    @core.needs_git
    def test_writer_leases_released_before_terminal_publication(self):
        wt = self.wt()
        _, common, _ = policy.require_linked_worktree(wt)
        st = state.Store(self.state)
        gate_path = os.path.join(self.tmp, "publication.sock")
        boot = f"""
import socket, sys
sys.path.insert(0, sys.argv[1])
from quintet_rt import events, notify

gate = socket.socket(socket.AF_UNIX)
gate.settimeout(15)
gate.connect({gate_path!r})
write_event = events.EventWriter.write
close_server = notify.Server.close

def write(self, event):
    write_event(self, event)
    if event['type'] == 'session.finished':
        gate.sendall(b'e')
        gate.recv(1)

def close(self):
    gate.sendall(b's')
    gate.recv(1)
    close_server(self)

events.EventWriter.write = write
notify.Server.close = close
""" + supervisor.BOOT
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(gate_path)
            listener.listen(1)
            listener.settimeout(15)
            with mock.patch.object(supervisor, "BOOT", boot):
                sid = self.dispatch("felix", "@fake result first", wt, "--stream", "lease-test")
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(15)
                self.assertEqual(conn.recv(1), b"e")
                self.assertEqual(self.evs(sid)[-1]["type"], "session.finished")
                self.assertEqual(self.meta(sid)["status"], "running")
                for lease in ("cwd-" + state.digest(wt), "stream-felix-" + state.digest("lease-test")):
                    os.close(st.lease(lease, "test-probe"))
                os.close(supervisor._worktree_lease(common, wt, "test-probe"))
                with open(os.path.join(common, "quintet-rt", "dispatch.guard"), "rb") as guard:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                conn.sendall(b"e")
                self.assertEqual(conn.recv(1), b"s")
                self.assertEqual(self.rt("wait", sid, "--timeout", 1)[0], 0)
                self.assertTrue(st.alive(self.meta(sid)))
                next_sid = self.dispatch("felix", "@fake result second", wt, "--stream", "lease-test")
                conn.sendall(b"s")
        self.assertEqual(self.rt("wait", next_sid, "--timeout", 15)[0], 0)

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
