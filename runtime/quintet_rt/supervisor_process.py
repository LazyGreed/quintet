"""Launch validation, process lookup and teardown for owned children."""
import contextlib
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from . import policy
from .policy import Blocked

_PROC = "/proc"
_EXITED_STATES = (b"Z", b"X", b"x")


def _linux():
    return sys.platform.startswith("linux")


def require_group_support():
    if os.name != "posix" or any(not callable(getattr(os, name, None)) for name in ("killpg", "getpgid", "getpgrp")):
        raise Blocked("process-group supervision requires POSIX process groups. Run the runtime on a POSIX host.")


def require_launch_support():
    require_group_support()
    if not callable(getattr(os, "setsid", None)) or not hasattr(socket, "AF_UNIX"):
        raise Blocked("session launch requires POSIX sessions and Unix sockets. Use a host that provides both.")
    try:
        token = _require_procfs()[3] if _linux() else _ps_token(os.getpid())
    except Blocked as e:
        if _linux():
            raise
        raise Blocked("non-Linux launch cannot identify the current process. Make the host 'ps' with readable "
                      "stat and lstart fields available. %s" % str(e).rstrip(".")) from e
    if token is None:
        raise Blocked("cannot identify the current process. Make the host 'ps' with stat and lstart fields available.")
    return token


def _read_proc_stat(name, pid, *, ignore_permission=False):
    path = os.path.join(_PROC, str(name), "stat")
    try:
        with open(path, "rb") as f:
            record = f.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except PermissionError as e:
        if ignore_permission:
            return None
        raise _procfs_error("cannot read %s (%s)" % (path, e)) from e
    except OSError as e:
        raise _procfs_error("cannot read %s (%s)" % (path, e)) from e
    try:
        prefix, closing, suffix = record.rpartition(b") ")
        fields = suffix.split()
        if (not closing or not prefix.startswith(b"%d (" % pid)
                or len(fields[0]) != 1 or fields[0] not in b"RSDZTtWXxIKP"
                or any(not fields[i].isdigit() for i in (2, 17, 19))):
            raise ValueError("invalid process stat fields")
        return fields[0], int(fields[2]), int(fields[17]), fields[19].decode("ascii")
    except (IndexError, ValueError) as e:
        raise _procfs_error("malformed %s" % path) from e


def _procfs_error(reason):
    return Blocked("Linux procfs is unavailable (%s). Provide readable /proc process data for this PID namespace."
                   % reason)


def _require_procfs():
    record = _read_proc_stat("self", os.getpid())
    if record is None:
        raise _procfs_error("cannot read %s/self/stat" % _PROC)
    return record


def proc_token(pid):
    """Read a Linux start-time token without substituting a different token format."""
    _require_procfs()
    record = _read_proc_stat(pid, pid)
    if record is not None and (record[0] not in _EXITED_STATES or record[2] > 1):
        return record[3]
    if record is None:
        _confirm_pid_absent(pid, _procfs_error("cannot see PID %d" % pid))
    return None


def _confirm_pid_absent(pid, problem):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except OSError as e:
        raise problem from e
    raise problem


def _ps_token(pid):
    try:
        result = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise Blocked("cannot run host 'ps' for process identity. Install it and make it available on PATH: %s" % e) from e
    problem = Blocked("cannot identify PID %d with host 'ps'. Use a 'ps' with readable stat and lstart fields." % pid)
    if result.returncode == 1 and not result.stdout.strip():
        _confirm_pid_absent(pid, problem)
        return None
    fields = result.stdout.decode(errors="replace").split(None, 1)
    if result.returncode != 0 or len(fields) != 2 or len(fields[1].split()) != 5:
        raise problem
    return None if fields[0].startswith("Z") else fields[1].strip()


def pid_token(pid):
    return proc_token(pid) if _linux() else _ps_token(pid)


def supervisor_alive(meta):
    sup = meta.get("supervisor")
    if not isinstance(sup, dict) or type(sup.get("pid")) is not int or sup["pid"] <= 1 or sup.get("token") is None:
        return False
    try:
        current = pid_token(sup["pid"])
    except Blocked as e:
        _confirm_pid_absent(sup["pid"], e)
        return False
    return current is not None and current == sup["token"]


def is_proc_token(token):
    return isinstance(token, str) and token.isascii() and token.isdecimal()


def launch_supervisor(boot, rt_dir, store, sid, log, pass_fds):
    return subprocess.Popen([sys.executable, "-I", "-B", "-c", boot, rt_dir, store.root, sid, *map(str, pass_fds)],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=store.root,
                            start_new_session=True, pass_fds=pass_fds)


def launch_harness(argv, env, cwd, stderr, lease_fds):
    # The harness keeps write leases held if the supervisor dies before reconciliation.
    return subprocess.Popen(list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                            env=env, cwd=cwd, start_new_session=True, pass_fds=lease_fds,
                            universal_newlines=True, encoding="utf-8", errors="replace", bufsize=1)


def register_harness(store, sid, proc):
    token = None
    try:
        token = pid_token(proc.pid)
    finally:
        store.update(sid, child_pid=proc.pid, child_token=token)
    if token is None and not _child_exited(proc.pid):
        raise Blocked("cannot identify the harness process before sending the prompt")


def observe_exit(proc):
    exited = threading.Event()

    def observe():
        if _child_exited(proc.pid, block=True):
            exited.set()

    threading.Thread(target=observe, daemon=True).start()
    return exited


def startup_token(proc):
    for _ in range(40):
        token = pid_token(proc.pid)
        if token is not None or _child_exited(proc.pid):
            return token
        time.sleep(0.05)
    return None


def _probe_adapter(adapter):
    name = adapter.name
    try:
        probe = adapter.probe() or {}
    except Blocked:
        raise
    except Exception as e:
        raise Blocked("adapter %s probe failed: %s: %s" % (name, type(e).__name__, e))
    if not isinstance(probe, dict) or not probe.get("binary"):
        raise Blocked("adapter %s executable was not found" % name)
    if probe.get("usable") is False and probe.get("class") != "auth":
        raise Blocked("adapter %s is not usable: %s" % (name, probe.get("reason") or "unusable"))


def validate_spec(adapter, spec, sid, validated_executable=None):
    """Build launch argv/env and check the executable on dispatch and in the supervisor."""
    name = adapter.name
    if validated_executable is None:
        _probe_adapter(adapter)
    try:
        cred = adapter.credential_spec()
        argv, aenv = adapter.argv_env(spec)
    except Blocked:
        raise
    except Exception as e:
        raise Blocked("adapter %s rejected the session spec: %s: %s" % (name, type(e).__name__, e))
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(x, str) and "\0" not in x for x in argv):
        raise Blocked("adapter %s produced an invalid argv (need a non-empty list of NUL-free strings)" % name)
    if not argv[0]:
        raise Blocked("adapter %s produced an empty executable" % name)
    if spec.prompt and any(spec.prompt in x for x in argv):
        raise Blocked("adapter %s put the prompt into argv; prompts must be delivered over the adapter protocol" % name)
    if aenv is None:
        aenv = {}
    if not isinstance(aenv, dict) or not all(isinstance(k, str) and k and "=" not in k and "\0" not in k
                                             and isinstance(v, str) and "\0" not in v for k, v in aenv.items()):
        raise Blocked("adapter %s produced an invalid env (need str -> str, no '=' or NUL in names)" % name)
    env = policy.clean_env(cred, aenv, sid, account=getattr(spec, "account", None))
    exe = argv[0] if os.sep in argv[0] else shutil.which(argv[0], path=env.get("PATH"))
    if not exe or not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        raise Blocked("adapter %s executable %r was not found or is not executable" % (name, argv[0]))
    executable = os.path.realpath(exe)
    if validated_executable is not None and validated_executable != executable:
        _probe_adapter(adapter)
    return [os.path.abspath(exe), *argv[1:]], env, executable


def _child_exited(pid, block=False):
    try:
        flags = os.WEXITED | os.WNOWAIT | (0 if block else os.WNOHANG)
        return os.waitid(os.P_PID, pid, flags) is not None
    except (AttributeError, OSError):
        return False  # without waitid, use the full shutdown grace before sweeping


def _killpg(proc, sig):
    # Only the caller can reap this child. Its unreaped PID pins the group ID through the signal.
    try:
        if proc.returncode is None and proc.pid != os.getpgrp() and os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _stop_harness(proc, sid, grace, group_alive):
    _killpg(proc, signal.SIGKILL)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired as e:
        raise Blocked("harness leader of session %s has not stopped" % sid) from e
    _confirm_group_stopped(proc.pid, sid, grace, group_alive)


def _close_harness_pipes(proc):
    # A descendant can keep a pipe open. Closing while another thread is blocked on it can hang.
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None and not pipe.closed:
            with contextlib.suppress(AttributeError, OSError, ValueError):
                poller = select.poll()
                poller.register(pipe, select.POLLHUP | select.POLLERR)
                if poller.poll(0):
                    pipe.close()


def _group_exists(pgid):
    require_group_support()
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as e:
        raise Blocked("cannot check process group %d: %s" % (pgid, e)) from e
    return True


def _group_alive(pgid):
    if not _group_exists(pgid):
        return False
    if not _linux():
        raise Blocked("process group %d still exists. This host cannot inspect its members with Linux procfs." % pgid)
    _require_procfs()
    try:
        entries = os.listdir(_PROC)
    except OSError as e:
        raise _procfs_error("cannot list %s (%s)" % (_PROC, e)) from e
    if str(os.getpid()) not in entries:
        raise _procfs_error("cannot see the current PID under %s" % _PROC)
    found = False
    for name in entries:
        if not name.isdecimal():
            continue
        record = _read_proc_stat(name, int(name), ignore_permission=True)
        if record is not None and record[1] == pgid:
            found = True
            # An exited leader can still have other threads.
            if record[0] not in _EXITED_STATES or record[2] > 1:
                return True
    if not found and _group_exists(pgid):
        raise _procfs_error("cannot see members of process group %d" % pgid)
    return False


def _confirm_group_stopped(pid, sid, grace, group_alive):
    deadline = time.monotonic() + max(grace, 0)
    try:
        while True:
            if not group_alive(pid):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    except Blocked as e:
        raise Blocked("cannot confirm process group %d of session %s has stopped. %s "
                      "Verify and stop the group manually, then retry reconciliation." % (pid, sid, e)) from e
    raise Blocked("harness process group %d of session %s has not stopped. "
                  "Verify and stop the group manually, then retry reconciliation." % (pid, sid))
