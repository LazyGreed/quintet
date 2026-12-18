"""Session entry points and detached-supervisor orchestration."""
import contextlib
import contextvars
import os
import signal
import socket
import subprocess
import sys
import threading

from . import adapters, config, events, notify, policy, quota, state
from . import supervisor_cancel, supervisor_output, supervisor_process, supervisor_recovery
from .adapters.base import RunSpec
from .policy import Blocked
from .supervisor_cancel import _request_cancel, _stop_requested
from .supervisor_leases import (ACTIVE_GRACE, _hold_write_leases, _owned_conflict as _check_owned_conflict,
                                _read_json, _worktree_lease, claim_guard, claim_owned,
                                release_claim, release_for_publication)
from .supervisor_output import RAW_CAP, TEXTS_CAP, _err, _finish, _spawn_file_redactor, _terminate
from .supervisor_process import _group_alive, validate_spec
from .supervisor_recovery import _PIDFD_SIGNAL_PROCESS_GROUP

GRACE = float(os.environ.get("QUINTET_RT_GRACE", "5"))
BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); "
        "from quintet_rt import supervisor; "
        "supervisor.main(sys.argv[2], sys.argv[3], *map(int, sys.argv[4:]))")
RT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
time = supervisor_process.time  # shared clock used by claim age checks
_SCOPED_LIMITS = contextvars.ContextVar("quintet_rt_scoped_limits", default=None)


@contextlib.contextmanager
def scoped_limits(cfg, project_id=None, quota_pool=None):
    """Bind config limits and project context for downstream start_session calls."""
    token = _SCOPED_LIMITS.set((cfg, project_id, quota_pool))
    try:
        yield
    finally:
        _SCOPED_LIMITS.reset(token)


def _pid_alive(slot):
    pid = slot.get("pid")
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class Emitter(supervisor_output.Emitter):
    def _limits(self):
        return (
            self._raw_cap if self._raw_cap is not None else RAW_CAP,
            self._texts_cap if self._texts_cap is not None else TEXTS_CAP,
        )


def _owned_conflict(store, sid, owned, common):
    return _check_owned_conflict(sid, owned, common, read_json=_read_json, reconcile_one=reconcile_one)


def start_session(store, role, binding, cwd, prompt, stream=None, timeout=None, owned=(),
                  resume_of=None, resume_id=None, session_id=None, operation=None,
                  limits=None, project_id=None, quota_pool=None):
    """Start a session or adopt the supervisor already launched for a task operation."""
    scoped = _SCOPED_LIMITS.get()
    if scoped is not None:
        s_cfg, s_proj, s_pool = scoped
        if limits is None and s_cfg is not None:
            limits = config.limits(s_cfg)
        if project_id is None:
            project_id = s_proj
        if quota_pool is None:
            quota_pool = s_pool
    sid = session_id or state.new_id()
    store.sdir(sid)
    with store.guard("start-" + sid):
        if operation:
            meta = adopt_session(store, sid, operation, role, cwd, stream)
            if meta:
                return meta
            if os.path.isfile(store.path(sid, "session.json")):
                meta = store.read(sid)
                if (meta["owned_paths"] != list(owned or ())
                        or any(meta.get(k) != binding.get(k) for k in ("harness", "model", "effort", "account"))
                        or (meta.get("permissions") or "role") != (binding.get("permissions") or "role")
                        or _read(store.path(sid, "prompt.txt")) != prompt):
                    raise Blocked("pending session %s no longer matches its launch configuration" % sid)
        return _start_session(store, role, binding, cwd, prompt, stream, timeout, owned, resume_of,
                              resume_id, sid, operation, limits=limits, project_id=project_id,
                              quota_pool=quota_pool)


def adopt_session(store, sid, operation, role, cwd, stream):
    """Return an already launched task session without requiring its current adapter configuration."""
    if not os.path.isfile(store.path(sid, "session.json")):
        return None
    meta = store.read(sid)
    if (meta.get("operation") != operation or meta["role"] != role or meta["cwd"] != cwd
            or meta["stream"] != stream):
        raise Blocked("existing session %s does not match its dispatch intent" % sid)
    if store.launch_busy(sid):
        return meta
    meta = store.read(sid)
    return meta if meta["status"] != "starting" or meta["supervisor"] else None


def _start_session(store, role, binding, cwd, prompt, stream, timeout, owned, resume_of,
                   resume_id, sid, operation, limits=None, project_id=None, quota_pool=None):
    supervisor_process.require_launch_support()
    access = config.ACCESS[role]
    owned = list(owned or ())
    if access == "write" and (not owned or not all(policy._comps(o) for o in owned)):
        raise Blocked("write roles need --owned with only non-empty path patterns (use `**` to claim the whole "
                      "worktree): a session that declares no ownership cannot be checked for overlap with other "
                      "active write sessions")
    adapter = adapters.get(binding["harness"])
    if resume_id and not adapter.capabilities().get("resume"):
        raise Blocked("harness %s adapter cannot resume sessions" % binding["harness"])
    if resume_id and not events.valid_native_id(resume_id):
        raise Blocked("malformed native session id %r; refusing to pass it to a harness" % (resume_id,))
    if binding["effort"] and binding["effort"] not in adapter.harness_effort_map():
        raise Blocked("harness %s does not support effort %r" % (binding["harness"], binding["effort"]))
    acct = binding.get("account")
    permissions = binding.get("permissions") or "role"
    if permissions not in ("role", "bypass"):
        raise Blocked("permissions must be role or bypass, got %r" % (permissions,))
    problem = policy.binding_problem(adapter, permissions, acct)
    if problem:
        raise Blocked(problem)
    if acct and not os.path.isdir(acct):
        raise config.ConfigError("account dir %s does not exist" % acct)
    if acct and policy.inside(acct, cwd):
        raise Blocked("account directory %s is inside the worker cwd %s" % (acct, cwd))
    if policy.inside(store.root, cwd):
        raise Blocked("operator-owned path %s lies inside the worker cwd" % store.root)
    if policy.inside(cwd, store.root):
        raise Blocked("worker cwd lies inside the state dir")
    policy.check_cwd(cwd)
    git = None
    if access == "write":
        gitdir, common, branch = policy.require_linked_worktree(cwd)
        git = {"common": common, "branch": branch}
    spec = RunSpec(role=role, access=access, cwd=cwd, prompt=prompt, model=binding["model"],
                   effort=binding["effort"], session_id=sid, resume_id=resume_id,
                   permissions=permissions, account=acct, owned_paths=tuple(owned), timeout=timeout)
    _, env, executable = validate_spec(adapter, spec, sid)
    config_dir = policy.credential_dir(adapter.credential_spec(), env, acct, cwd)
    if resume_of:
        previous = store.read(resume_of)
        if "config_dir" in previous and previous["config_dir"] != config_dir:
            raise Blocked("effective harness config directory changed since session %s; restore it to resume" % resume_of)
    if operation and os.path.isfile(store.path(sid, "session.json")):
        pending = store.read(sid)
        if "config_dir" in pending and pending["config_dir"] != config_dir:
            raise Blocked("pending session %s no longer matches its effective harness config directory" % sid)
        store.update(sid, validated_executable=executable, config_dir=config_dir)
    raw_limits = (limits.get("limits") if isinstance(limits, dict) and "limits" in limits else limits) or {}
    if not isinstance(raw_limits, dict):
        raw_limits = {}
    max_output_bytes = int(raw_limits.get("max_output_bytes") or 0)
    max_stderr_bytes = int(raw_limits.get("max_stderr_bytes") or 0)
    q_limits = quota.limits_from_config(limits)
    pool = None
    quota_acquired = False
    if quota.has_active_limits(q_limits):
        pool = quota_pool or quota.GlobalResourcePool(db_path=os.environ.get("QUINTET_QUOTA_DB") or None)
        proj_id = project_id or os.path.realpath(store.root)
        pool.reclaim_stale(_pid_alive)
        qres = pool.acquire(
            sid, proj_id, harness=binding["harness"], account=acct or "", pid=os.getpid(), limits=q_limits,
        )
        if not qres["acquired"]:
            raise Blocked("quota limit reached (%s): active=%d" % (qres["reason"], qres["active"]))
        quota_acquired = True
    guard = claim_guard(git["common"]) if git else contextlib.nullcontext()
    # Close the dispatcher's copies before a fast supervisor can acquire the guard and finish.
    with guard, contextlib.ExitStack() as launch:
        lease_fds = []
        launch_fd = store.lease("launch-" + sid, sid)
        launch.callback(os.close, launch_fd)
        if git:
            try:
                _owned_conflict(store, sid, owned, git["common"])
                lease_fds = _hold_write_leases(launch, store, sid, git["common"], cwd, role, stream)
                claim_owned(git["common"], sid, store.root, owned, cwd)
            except BaseException:
                if quota_acquired and pool is not None:
                    pool.release(sid)
                raise
        sock_path, _ = notify.sock_path_for(store, sid)
        created = False
        try:
            meta = {"id": sid, "role": role, "access": access, "stream": stream, "harness": binding["harness"],
                    "model": binding["model"], "effort": binding["effort"], "account": acct,
                    "permissions": permissions, "config_dir": config_dir, "validated_executable": executable,
                    "cwd": cwd, "owned_paths": list(owned), "timeout": timeout, "resume_of": resume_of,
                    "resume_id": resume_id, "native_session_id": resume_id, "supervisor": None,
                    "child_pid": None, "child_token": None, "status": "starting", "git": git, "notify_sock": sock_path,
                    "created_at": events.now(), "started_at": None, "finished_at": None,
                    "operation": operation}
            if max_output_bytes > 0:
                meta["max_output_bytes"] = max_output_bytes
            if max_stderr_bytes > 0:
                meta["max_stderr_bytes"] = max_stderr_bytes
            if quota_acquired and pool is not None:
                meta["quota_db"] = pool.db_path
            if not operation or not os.path.isfile(store.path(sid, "session.json")):
                store.create(sid, meta, prompt)
            created = True
            srv_sock = launch.enter_context(notify.bind_listener(sock_path))
            pass_fds = [srv_sock.fileno(), launch_fd, *lease_fds]
            log = launch.enter_context(open(store.path(sid, "supervisor.log"), "ab"))
            proc = supervisor_process.launch_supervisor(BOOT, RT_DIR, store, sid, log, pass_fds)
            if quota_acquired and pool is not None:
                pool.update_pid(sid, proc.pid)
        except OSError as e:
            launch.close()
            if created:
                _terminate(store, sid, "failed", "unavailable", "cannot start supervisor: %s" % e)
            if git:
                release_claim(git["common"], sid)
            if quota_acquired and pool is not None:
                pool.release(sid)
            raise
        except BaseException:
            if git:
                release_claim(git["common"], sid)
            if quota_acquired and pool is not None:
                pool.release(sid)
            raise
    identity_error = None
    try:
        token = supervisor_process.startup_token(proc)
    except Blocked as e:
        token, identity_error = None, e
    if token is not None:
        store.update(sid, supervisor={"pid": proc.pid, "token": token})
        return store.read(sid)
    current = store.read(sid)
    if current["status"] in events.TERMINAL:
        return current
    supervisor_process._killpg(proc, signal.SIGKILL)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass
    else:
        # Once running, the supervisor may have launched a harness in its own group.
        reconcile_one(store, sid, force=True)
    if quota_acquired and pool is not None:
        pool.release(sid)
    if identity_error is not None:
        raise identity_error
    raise Blocked("supervisor for session %s exited or could not be identified at startup" % sid)


def run(store, sid, notify_fd=None, lease_fds=()):
    meta = store.read(sid)
    sock_path = meta.get("notify_sock") or notify.sock_path_for(store, sid)[0]
    srv = None
    try:
        srv_sock = socket.socket(fileno=notify_fd) if notify_fd is not None else notify.bind_listener(sock_path)
        srv = notify.Server(srv_sock, sock_path)
    except OSError:
        srv = None
    raw_cap = meta.get("max_output_bytes") or None
    stderr_cap = meta.get("max_stderr_bytes") or None
    writer = events.EventWriter(store.path(sid, "events.jsonl"))
    emit = Emitter(store, sid, meta["harness"], writer, on_write=(srv.notify if srv else None), raw_cap=raw_cap)
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # keep exited children waitable until cleanup
    cancel_ev, reason, failure = threading.Event(), None, None
    proc, t = None, None
    box = {}
    splice = None
    err_thread = None
    try:
        adapter = adapters.get(meta["harness"])
        cred = adapter.credential_spec()
        red = events.Redactor(policy.credential_values(cred, os.environ, meta.get("account"), meta["cwd"]))
        writer.redactor = emit.redactor = red
        splice = supervisor_output._splice_stderr(red)
        if _stop_requested(store, sid, stop):
            reason = "cancelled"
        else:
            spec = RunSpec(role=meta["role"], access=meta["access"], cwd=meta["cwd"],
                           prompt=_read(store.path(sid, "prompt.txt")),
                           model=meta["model"], effort=meta["effort"], session_id=sid, resume_id=meta["resume_id"],
                           permissions=meta.get("permissions") or "role", account=meta.get("account"),
                           owned_paths=tuple(meta["owned_paths"]), timeout=meta["timeout"])
            argv, env, _ = validate_spec(adapter, spec, sid, meta.get("validated_executable"))
            if "config_dir" in meta and meta["config_dir"] != policy.credential_dir(cred, env, spec.account, spec.cwd):
                raise Blocked("effective harness config directory changed before launching session %s" % sid)
            if _stop_requested(store, sid, stop):
                reason = "cancelled"
            else:
                token = supervisor_process.require_launch_support()
                store.update(sid, status="running", started_at=events.now(),
                             supervisor={"pid": os.getpid(), "token": token})
                err_r, err_w = os.pipe()
                try:
                    err_thread = _spawn_file_redactor(
                        err_r, store.path(sid, "harness.stderr"), red, max_bytes=stderr_cap,
                    )
                    proc = supervisor_process.launch_harness(argv, env, meta["cwd"], err_w, lease_fds)
                finally:
                    os.close(err_w)
                supervisor_process.register_harness(store, sid, proc)
                exited = supervisor_process.observe_exit(proc)

                def drive():
                    try:
                        box["result"] = adapter.drive(proc, spec, emit, cancel_ev)
                    except BaseException as e:
                        box["error"] = e

                t = threading.Thread(target=drive, daemon=True)
                t.start()
                reason = supervisor_cancel.supervise_until_exit(store, sid, adapter, proc, t, exited,
                                                                stop, cancel_ev, meta["timeout"], GRACE)
    except BaseException as e:
        failure = "supervisor error: %s: %s" % (type(e).__name__, e)
        if isinstance(e, Blocked):
            _err(emit, "policy_violation", str(e))
    finally:
        try:
            if proc is not None:
                supervisor_process._stop_harness(proc, sid, GRACE, _group_alive)
                if t is not None and t.ident is not None:
                    t.join(GRACE)
                if t is None or not t.is_alive():
                    supervisor_process._close_harness_pipes(proc)
            if err_thread is not None:
                err_thread.join(2)
            final_reason = reason or ("cancelled" if _stop_requested(store, sid, stop) else None)
            if "error" in box and failure is None and final_reason is None:
                failure = "adapter error: %r" % (box["error"],)
            _publish_finish(store, meta, lease_fds, emit, writer, box.get("result"),
                            final_reason, failure, proc)
        finally:
            if splice is not None:
                supervisor_output._unsplice_stderr(*splice)
            if srv is not None:
                srv.close()
            try:
                writer.close()
            except OSError:
                pass
            emit.close()
            quota_db = meta.get("quota_db")
            if quota_db:
                try:
                    quota.GlobalResourcePool(db_path=quota_db).release(sid)
                except Exception:
                    pass


def _publish_finish(store, meta, lease_fds, emit, writer, result, reason, failure, proc):
    with release_for_publication(meta, lease_fds):
        _finish(store, meta["id"], emit, writer, result, reason, failure, proc)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def main(root, sid, notify_fd=None, launch_fd=None, *lease_fds):
    try:
        run(state.Store(root), sid, notify_fd=notify_fd, lease_fds=lease_fds)
    finally:
        if launch_fd is not None:
            os.close(launch_fd)


def _reconcile_child(meta):
    return supervisor_recovery._reconcile_child(meta, GRACE, _group_alive)


def reconcile_one(store, sid, force=False):
    return supervisor_recovery.reconcile_one(store, sid, GRACE, _group_alive, force=force)


def reconcile(store, ids=None, *, blocked=None):
    return supervisor_recovery.reconcile(store, ids, blocked, reconcile_one)


def cancel(store, sid):
    return supervisor_cancel.cancel(store, sid, reconcile_one)


def wait(store, ids, any_mode=False, timeout=None):
    """Block on session state using event-driven AF_UNIX + selectors wakeups. Returns (done, pending)."""
    return notify.wait_sessions(store, ids, any_mode=any_mode, timeout=timeout, reconcile_fn=reconcile_one)
