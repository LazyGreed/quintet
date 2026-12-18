"""Cancellation requests and harness shutdown deadlines."""
import os
import signal
import threading
import time

from . import events
from .supervisor_process import _killpg, supervisor_alive


def _stop_requested(store, sid, stop):
    return stop.is_set() or os.path.exists(store.path(sid, "cancel"))


def _request_cancel(adapter, proc):
    """Ask the adapter for its in-band stop on a daemon thread and never wait for it. adapter.cancel writes to the
    harness stdin under a lock that prompt delivery also holds, so a harness that stopped reading stdin blocks it
    indefinitely; the SIGTERM/SIGKILL escalation must not depend on protocol I/O. Once the process group is killed
    the blocked write fails and the thread ends on its own."""
    sig = getattr(adapter, "cancel_signal", None)
    if sig is not None:
        _killpg(proc, sig)

    def go():
        try:
            adapter.cancel(proc)
        except BaseException:
            pass
    threading.Thread(target=go, name="qrt-adapter-cancel", daemon=True).start()


def supervise_until_exit(store, sid, adapter, proc, drive, exited, stop, cancel_ev, timeout, grace):
    deadline = time.monotonic() + timeout if timeout else None
    shutdown_deadline = None
    reason, t0, termed = None, None, False
    while True:
        now = time.monotonic()
        if reason is None:
            if _stop_requested(store, sid, stop):
                reason = "cancelled"
            elif deadline and now > deadline:
                reason = "timeout"
            if reason:
                cancel_ev.set()
                t0 = now
                _request_cancel(adapter, proc)
        elif now - t0 >= 2 * grace:
            return reason  # Final cleanup sends SIGKILL even if the adapter is stuck.
        elif now - t0 >= grace and not termed:
            termed = True
            _killpg(proc, signal.SIGTERM)
        if drive.is_alive():
            drive.join(0.1)
            continue
        if exited.is_set():
            return reason
        if reason is not None:
            next_edge = t0 + (2 * grace if termed else grace)
            exited.wait(min(0.1, max(0.0, next_edge - now)))
            continue
        if shutdown_deadline is None:
            shutdown_deadline = now + getattr(adapter, "shutdown_grace", grace)
        if now >= shutdown_deadline:
            return reason
        exited.wait(min(0.1, shutdown_deadline - now))


def cancel(store, sid, reconcile_one):
    meta = store.read(sid)
    if meta["status"] in events.TERMINAL:
        return "already_finished"
    with open(store.path(sid, "cancel"), "w") as f:
        f.write(events.now())
    # A live supervisor sees the marker even if it has yet to publish its identity.
    if not supervisor_alive(meta):
        reconcile_one(store, sid)
    return "requested"
