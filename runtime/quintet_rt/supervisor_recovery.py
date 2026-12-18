"""Recover abandoned sessions once their harnesses and leases have stopped."""
import contextlib
import errno
import os
import select
import signal
import time

from . import events, notify
from .policy import Blocked
from .supervisor_leases import ACTIVE_GRACE, _age, _hold_write_leases, claim_guard, release_claim
from .supervisor_output import _terminate_locked
from .supervisor_process import (_confirm_group_stopped, _linux, is_proc_token, proc_token,
                                 require_group_support, supervisor_alive)

# Linux UAPI (linux/pidfd.h, since 6.9). Some Python versions expose the syscall but omit the flag.
_PIDFD_SIGNAL_PROCESS_GROUP = getattr(signal, "PIDFD_SIGNAL_PROCESS_GROUP", 1 << 2)


def _signal_orphan(pid, token):
    if not _linux():
        raise Blocked("automatic orphan signaling requires Linux pidfds")
    require_group_support()
    if not is_proc_token(token):
        raise Blocked("the recorded harness leader has no Linux start-time token")
    current = proc_token(pid)
    if current is None:
        raise Blocked("the recorded harness leader cannot be identified")
    if current != token:
        return False  # PID reuse means the original group no longer holds that ID.
    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    poll = getattr(select, "poll", None)
    if not all(map(callable, (pidfd_open, pidfd_send_signal, poll, getattr(os, "getsid", None)))):
        raise Blocked("Python pidfd signaling is unavailable. Use Linux with os.pidfd_open, "
                      "signal.pidfd_send_signal, and poll support")
    try:
        fd = pidfd_open(pid)
    except OSError as e:
        raise Blocked("cannot open a pidfd (check Linux kernel and policy support): %s" % e) from e
    try:
        if (proc_token(pid) != token or pid == os.getpgrp()
                or os.getpgid(pid) != pid or os.getsid(pid) != pid):
            raise Blocked("the recorded harness session leader could not be verified")
        # A live pidfd target binds the numeric PID checks above to this handle.
        poller = poll()
        poller.register(fd, select.POLLIN)
        if poller.poll(0):
            raise Blocked("the harness leader exited during verification")
        try:
            pidfd_send_signal(fd, signal.SIGKILL, None, _PIDFD_SIGNAL_PROCESS_GROUP)
        except OSError as e:
            if e.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                raise Blocked("pidfd process-group signaling is unavailable. Use a Linux kernel with "
                              "PIDFD_SIGNAL_PROCESS_GROUP support (6.9 or newer): %s" % e) from e
            raise
    finally:
        os.close(fd)
    return True


def _reconcile_child(meta, grace, group_alive):
    pid = meta.get("child_pid")
    if pid is None:
        return
    if type(pid) is not int or pid <= 1:
        raise Blocked("invalid harness PID for session %s. Verify its process group before releasing ownership."
                      % meta["id"])
    try:
        signaled = _signal_orphan(pid, meta.get("child_token"))
    except (Blocked, OSError) as e:
        try:
            if not group_alive(pid):
                return
        except Blocked as check_error:
            detail = "%s. Group check failed: %s" % (str(e).rstrip("."), str(check_error).rstrip("."))
        else:
            detail = str(e).rstrip(".")
        raise Blocked("cannot safely stop the orphan harness of session %s (process group %d): %s. "
                      "Verify and stop the orphan group manually, then retry reconciliation."
                      % (meta["id"], pid, detail)) from e
    if signaled:
        _confirm_group_stopped(pid, meta["id"], grace, group_alive)


def reconcile_one(store, sid, grace, group_alive, force=False):
    """Mark a running/starting session crashed when its supervisor is gone. Returns True if changed."""
    meta0 = store.read(sid)
    if meta0["status"] in events.TERMINAL or supervisor_alive(meta0):
        return False
    git = meta0.get("git")
    guard = claim_guard(git["common"]) if git else contextlib.nullcontext()
    with guard, store.locked(sid), contextlib.ExitStack() as leases:
        meta = store.read(sid)
        if meta["status"] in events.TERMINAL or supervisor_alive(meta):
            return False
        cancelled = os.path.exists(store.path(sid, "cancel"))
        if not force and not meta.get("supervisor"):
            if meta.get("operation") and meta["status"] == "starting":
                return False  # The task can replay a launch that never recorded a supervisor.
            try:
                fresh = time.time() - _age(meta["created_at"]) < ACTIVE_GRACE
            except (KeyError, ValueError, TypeError):
                fresh = True
            if fresh:
                return False  # Dispatch has not recorded the supervisor yet.
        if store.launch_busy(sid):
            return False
        _reconcile_child(meta, grace, group_alive)
        git = meta.get("git")
        if git:
            _hold_write_leases(leases, store, sid, git["common"], meta["cwd"], meta["role"], meta["stream"],
                               ignore_other_holder=True)
        evs = events.read_events(store.path(sid, "events.jsonl"))
        if evs and evs[-1]["type"] == "session.finished":  # died between journal and session.json
            store.write(sid, dict(meta, status=evs[-1]["status"], finished_at=events.now(),
                                  native_session_id=evs[-1]["native_session_id"]))
            sock_path = meta.get("notify_sock") or notify.sock_path_for(store, sid)[0]
            try:
                os.unlink(sock_path)
            except OSError:
                pass
        elif cancelled:
            _terminate_locked(store, sid, "cancelled", "unknown", "cancel requested and the supervisor is gone")
        else:
            _terminate_locked(store, sid, "crashed", "crash", "supervisor process disappeared (pid/start-time token gone)")
        if git:
            release_claim(git["common"], sid)
        return True


def reconcile(store, ids, blocked, reconcile_one):
    """Return changed IDs. If supplied, collect per-session Blocked reasons in blocked."""
    changed = []
    for sid in store.ids() if ids is None else ids:
        try:
            if reconcile_one(store, sid):
                changed.append(sid)
        except Blocked as e:
            if blocked is None:
                raise
            blocked[sid] = str(e)
    return changed
