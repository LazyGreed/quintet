"""Scoped event tracing for the offline comparison. The trial driver is sequential."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import selectors
import shlex
import shutil
import socket
import tempfile
import threading
import time


active = None


class TrialProfile:
    def __enter__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qbench-trace-", dir=os.environ.get("TMPDIR") or "/var/tmp")
        self.root = Path(self.temp.name)
        self.address = str(self.root / "events.sock")
        self._lock = threading.Lock()
        self.events = []
        self.stop = threading.Event()
        self.driver_spawns = 0
        self.expected_sessions = None
        self.expected_databases = set()
        self.error = None
        try:
            git = shutil.which("git")
            if not git:
                raise RuntimeError("profiling requires Git on PATH")
            shutil.copyfile(Path(__file__).with_name("profile_hooks.py"), self.root / "sitecustomize.py")
            shim = self.root / "git"
            shim.write_text(
                "#!/bin/sh\nexport GIT_TRACE2_EVENT=%s\n"
                "export GIT_TRACE2_ENV_VARS=QUINTET_BENCH_IN_SANDBOX\nexec %s \"$@\"\n"
                % (shlex.quote("af_unix:stream:" + self.address), shlex.quote(git)), encoding="utf-8",
            )
            shim.chmod(0o700)
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.server.bind(self.address)
                self.server.listen(128)
                self.server.setblocking(False)
                self.reader = threading.Thread(target=self._collect)
                self.reader.start()
            except BaseException:
                self.server.close()
                raise
        except BaseException:
            self.temp.cleanup()
            raise
        return self

    def start(self):
        global active
        active = self

    def env(self, env):
        traced = dict(env)
        traced["PATH"] = str(self.root) + os.pathsep + traced.get("PATH", os.defpath)
        # Keep external startup code out of Python used by the instrumented fixtures.
        traced["PYTHONPATH"] = str(self.root)
        traced["QUINTET_BENCH_SOCKET"] = self.address
        traced.pop("QUINTET_BENCH_IN_SANDBOX", None)
        return traced

    def _collect(self):
        with selectors.DefaultSelector() as sel:
            sel.register(self.server, selectors.EVENT_READ)
            try:
                while True:
                    ready = sel.select(0.02)
                    if self.stop.is_set() and not ready:
                        if len(sel.get_map()) != 1:
                            self.error = "collector stopped with open trace connections"
                        return
                    for key, _ in ready:
                        if key.fileobj is self.server:
                            conn, _ = self.server.accept()
                            conn.setblocking(False)
                            sel.register(conn, selectors.EVENT_READ, bytearray())
                        else:
                            conn, data = key.fileobj, key.data
                            block = conn.recv(65536)
                            if block:
                                data.extend(block)
                                continue
                            sel.unregister(conn)
                            conn.close()
                            for line in data.splitlines():
                                row = json.loads(line)
                                # Keep only the fields needed for counters and timings.
                                entry = {k: v for k, v in row.items() if k in {
                                    "event", "context", "sid", "name", "param", "value", "pid",
                                    "database", "action", "operation", "elapsed_ns", "count",
                                }}
                                with self._lock:
                                    self.events.append(entry)
            except (OSError, ValueError) as exc:
                self.error = "collector could not read trace: %s" % exc
            finally:
                for key in sel.get_map().values():
                    if key.fileobj is not self.server:
                        key.fileobj.close()

    def __exit__(self, *_):
        global active
        active = None
        # The runtime can publish terminal state before the detached supervisor exits.
        if self.expected_sessions:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with self._lock:
                    finished = sum(e.get("context") == "supervisor" and e["event"] == "python_finished"
                                   for e in self.events)
                if finished >= self.expected_sessions:
                    break
                time.sleep(0.01)
        self.stop.set()
        self.reader.join()
        self.server.close()
        self.temp.cleanup()

    def result(self):
        python_boots, python_exits, spawns, notify_hooks = (Counter() for _ in range(4))
        sqlite = defaultdict(Counter)
        connected = Counter()
        git_started, git_finished, git_sandbox = set(), set(), set()
        git_commands = {}
        git_children = 0
        notifications = Counter()
        notification_ns = Counter()
        with self._lock:
            events_snapshot = list(self.events)
        for row in events_snapshot:
            event = row["event"]
            context = row.get("context")
            if event == "python_started":
                python_boots[context] += 1
            elif event == "python_finished":
                python_exits[context] += 1
            elif event == "python_spawned":
                spawns[context] += 1
            elif event == "sqlite_connected":
                connected[row["database"]] += 1
            elif event == "sqlite_transaction":
                sqlite[row["database"]][row["action"]] += 1
            elif event == "start":
                git_started.add(row["sid"])
            elif event == "exit":
                git_finished.add(row["sid"])
            elif event == "cmd_name":
                git_commands[row["sid"]] = row["name"]
            elif event == "def_param" and row.get("param") == "QUINTET_BENCH_IN_SANDBOX" and row.get("value") == "1":
                git_sandbox.add(row["sid"])
            elif event == "child_exit" and row.get("pid", -1) > 0:
                git_children += 1
            elif event == "notify_hook":
                notify_hooks[context] += 1
            elif event == "notification_call":
                notifications[row["operation"]] += 1
                notification_ns[row["operation"]] += row["elapsed_ns"]
            elif event == "notification_frames":
                notifications["received_frames"] += row["count"]

        notes = []
        if self.error:
            notes.append(self.error)
        python_ok = not self.error and bool(python_boots["host_python"]) and python_boots == python_exits
        if not python_ok:
            notes.append("missing or unpaired Python startup and exit markers")
        git_ok = not self.error and bool(git_started) and git_started == git_finished
        if self.expected_sessions and not git_sandbox:
            git_ok = False
        if not git_ok:
            notes.append("missing Git Trace2 start/exit pairs or sandbox Git events")
        notification_ok = False
        if self.expected_sessions is not None:
            runtime_ok = (python_ok and self.expected_sessions > 0
                          and all(python_boots[c] == self.expected_sessions for c in ("supervisor", "sandbox_fake")))
            notification_ok = (runtime_ok and notify_hooks["supervisor"] == self.expected_sessions
                               and notify_hooks["host_python"] > 0)
            if not runtime_ok:
                notes.append("Python supervisor/fake-adapter coverage did not match replay sessions")
            if not notification_ok:
                notes.append("missing runtime notification hooks")
        else:
            runtime_ok = False
        sqlite_ok = python_ok and self.expected_databases <= sqlite.keys()
        if not sqlite_ok:
            notes.append("missing SQLite transaction evidence for expected databases")
        sqlite_actions = Counter()
        for actions in sqlite.values():
            sqlite_actions.update(actions)

        return {
            "status": "incomplete" if notes else "observed",
            "notes": notes,
            "python_subprocess_launches": {
                "driver": self.driver_spawns,
                "host_python": spawns["host_python"] if python_ok else None,
                "runtime_supervisor": spawns["supervisor"] if runtime_ok else None,
                "sandbox_fake": spawns["sandbox_fake"] if runtime_ok else None,
            },
            "python_processes_started": dict(python_boots),
            "git": {
                "invocations": len(git_started) if git_ok else None,
                "sandbox_invocations": len(git_sandbox & git_started) if self.expected_sessions and git_ok else None,
                "by_command": dict(Counter(git_commands.get(sid, "unknown") for sid in git_started)) if git_ok else None,
                "child_exits": git_children if git_ok else None,
            },
            "sqlite": {
                "connections": dict(connected) if sqlite_ok else None,
                "transaction_statements": sum(sqlite_actions.values()) if sqlite_ok else None,
                "begins": sqlite_actions["BEGIN"] if sqlite_ok else None,
                "commits": (sqlite_actions["COMMIT"] + sqlite_actions["END"]) if sqlite_ok else None,
                "rollbacks": sqlite_actions["ROLLBACK"] if sqlite_ok else None,
                "by_database": {db: dict(sqlite[db]) for db in connected} if sqlite_ok else None,
            },
            "notifications": {
                "wait_calls": notifications["wait"] if notification_ok else None,
                "wait_elapsed_seconds": notification_ns["wait"] / 1e9 if notification_ok else None,
                "broadcast_calls": notifications["broadcast"] if notification_ok else None,
                "broadcast_elapsed_seconds": notification_ns["broadcast"] / 1e9 if notification_ok else None,
                "received_frames": notifications["received_frames"] if notification_ok else None,
            },
        }
