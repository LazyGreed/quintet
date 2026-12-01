"""Probe loaded only inside the offline replay's Python processes."""
import atexit
import functools
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit


def instrument(address, context):
    def emit(event, **fields):
        packet = json.dumps(dict(event=event, context=context, **fields)).encode() + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2)
            conn.connect(address)
            conn.sendall(packet)

    if context == "sandbox_fake":
        os.environ["QUINTET_BENCH_IN_SANDBOX"] = "1"
    emit("python_started")
    atexit.register(emit, "python_finished")
    original_popen = subprocess.Popen
    original_connect = sqlite3.connect

    class ObservedPopen(original_popen):
        def __init__(self, args, *positional, **kwargs):
            if isinstance(args, (list, tuple)):
                # Runtime supervisor and fake child use -I, which disables sitecustomize.
                args = list(args)
                for i in range(1, len(args) - 3):
                    if args[i:i + 3] != ["-I", "-B", "-c"]:
                        continue
                    code = args[i + 3]
                    if "from quintet_rt import supervisor; " in code:
                        prefix = bootstrap(address, "supervisor")
                        code = code.replace("from quintet_rt import supervisor; ",
                                            "from quintet_rt import supervisor; "
                                            "_bench_notify(); ", 1)
                    elif 'line.startswith("@fake ")' in code:
                        prefix = bootstrap(address, "sandbox_fake")
                    else:
                        continue
                    args[i + 3] = prefix + code
                    break
            super().__init__(args, *positional, **kwargs)
            emit("python_spawned")

    def connect(database, *args, **kwargs):
        connection = original_connect(database, *args, **kwargs)
        path = os.fsdecode(database)
        name = os.path.basename(urlsplit(path).path if path.startswith("file:") else path)
        emit("sqlite_connected", database=name)

        def trace(statement):
            tokens = statement.lstrip().split(None, 1)
            if tokens:
                action = tokens[0].rstrip(";").upper()
                if action in {"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"}:
                    emit("sqlite_transaction", database=name, action=action)

        connection.set_trace_callback(trace)
        return connection

    subprocess.Popen = ObservedPopen
    sqlite3.connect = connect

    def instrument_notifications():
        from quintet_rt import notify

        def timed(operation, func):
            @functools.wraps(func)
            def wrapped(*args, **kwargs):
                start = time.monotonic_ns()
                try:
                    return func(*args, **kwargs)
                finally:
                    emit("notification_call", operation=operation, elapsed_ns=time.monotonic_ns() - start)
            return wrapped

        class ReceiveCounter:
            def __init__(self, sock):
                self.sock = sock
                self.frames = 0

            def recv(self, size):
                data = self.sock.recv(size)
                self.frames += data.count(b"\n")
                return data

        drain = notify._drain_sock

        def count_received(sock):
            counter = ReceiveCounter(sock)
            try:
                return drain(counter)
            finally:
                if counter.frames:
                    emit("notification_frames", count=counter.frames)

        notify._drain_sock = count_received
        notify.wait_sessions = timed("wait", notify.wait_sessions)
        notify.Server.notify = timed("broadcast", notify.Server.notify)
        emit("notify_hook")

    return instrument_notifications


def bootstrap(address, context):
    return ("import runpy; _bench_notify = runpy.run_path(%r)['instrument'](%r, %r); "
            % (__file__, address, context))


if __name__ == "sitecustomize" and os.environ.get("QUINTET_BENCH_SOCKET"):
    _bench_notify = instrument(os.environ["QUINTET_BENCH_SOCKET"], "host_python")
    # CPython exposes the script path here before executing the launcher.
    if sys.argv and os.path.basename(sys.argv[0]) == "quintet-rt":
        sys.path.insert(0, os.path.dirname(os.path.realpath(sys.argv[0])))
        _bench_notify()
