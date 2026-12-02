"""Per-session supervisor: dispatch, run (the detached process), cancel, reconcile, wait.

No daemon: `dispatch` starts one detached supervisor per session; it exits when the session ends.
The harness is launched directly. There is no bubblewrap prefix and no ref restore.
"""
import calendar
import contextlib
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from . import adapters, config, events, notify, policy, state
from .adapters.base import RunSpec
from .policy import Blocked

GRACE = float(os.environ.get("QUINTET_RT_GRACE", "5"))  # seconds between graceful, SIGTERM, SIGKILL
BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); "
        "from quintet_rt import supervisor; "
        "supervisor.main(sys.argv[2], sys.argv[3], *map(int, sys.argv[4:]))")
TEXTS_CAP = 1 << 20     # chars of text kept as the fallback result_text
RAW_CAP = 64 << 20      # bytes of raw provider output kept in raw.jsonl; the rest is dropped with a marker
RT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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


ACTIVE_GRACE = 30  # seconds a session without a supervisor (or a claim without a session record) still counts as active
# Linux UAPI (linux/pidfd.h, since 6.9). Some Python versions expose the syscall but omit the flag.
_PIDFD_SIGNAL_PROCESS_GROUP = getattr(signal, "PIDFD_SIGNAL_PROCESS_GROUP", 1 << 2)


def _claims_dir(common):
    return os.path.join(common, "quintet-rt")


def claim_owned(common, sid, store_root, owned, cwd):
    """Record that session sid (in the store at store_root) owns the path patterns on this repository. The claim lives
    in the repository's git common dir (keyed by it, so every state dir / --project of one repository sees the same
    claims). Call under claim_guard."""
    d = os.path.join(_claims_dir(common), "claims")
    p = os.path.join(d, sid + ".json")
    tmp = p + ".tmp.%d" % os.getpid()
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump({"sid": sid, "store": store_root, "owned": list(owned),
                       "cwd": os.path.realpath(cwd), "t": time.time()}, f)
        os.replace(tmp, p)
    except OSError as e:
        raise Blocked("cannot record the ownership claim in %s: %s" % (d, e))
    return p


def release_claim(common, sid):
    try:
        os.unlink(os.path.join(_claims_dir(common), "claims", sid + ".json"))
    except OSError:
        pass


def _worktree_lease(common, cwd, sid):
    """Exclusive worktree flock in the git common dir, keyed by canonical common dir + realpath worktree."""
    d = os.path.join(_claims_dir(common), "leases")
    key = "wt-" + state.digest(common + "\0" + os.path.realpath(cwd))
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        return state.acquire_lease(os.path.join(d, key + ".lock"), key, sid)
    except Blocked:
        raise
    except OSError as e:
        raise Blocked("cannot acquire worktree lease in %s: %s" % (d, e))


def _hold_write_leases(stack, store, sid, common, cwd, role, stream):
    fds = [store.lease("cwd-" + state.digest(os.path.realpath(cwd)), sid)]
    stack.callback(os.close, fds[-1])
    fds.append(_worktree_lease(common, cwd, sid))
    stack.callback(os.close, fds[-1])
    if stream:
        fds.append(store.lease("stream-%s-%s" % (role, state.digest(stream)), sid))
        stack.callback(os.close, fds[-1])
    return fds


def claim_guard(common):
    """Serialize writer dispatch and terminal publication across all state dirs for one repository."""
    try:
        os.makedirs(_claims_dir(common), mode=0o700, exist_ok=True)
    except OSError as e:
        raise Blocked("cannot record ownership claims in %s: %s" % (_claims_dir(common), e))
    return state.file_guard(os.path.join(_claims_dir(common), "dispatch.guard"))


def _read_json(path):
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _claim_path(value):
    return isinstance(value, str) and os.path.isabs(value) and "\0" not in value


def _owned_conflict(store, sid, owned, common):
    """Check claims under claim_guard, before acquiring the new writer's worktree lease."""
    cdir = os.path.join(_claims_dir(common), "claims")
    try:
        names = sorted(os.listdir(cdir))
    except FileNotFoundError:
        return
    except OSError as e:
        raise Blocked("cannot list ownership claims in %s: %s" % (cdir, e)) from e
    now = time.time()
    for n in names:
        if not n.endswith(".json"):
            continue
        path = os.path.join(cdir, n)
        try:
            c = _read_json(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as e:
            raise Blocked("cannot read ownership claim %s: %s" % (path, e)) from e
        other, root, cwd, patterns, created = (c.get(k) for k in ("sid", "store", "cwd", "owned", "t"))
        if (not isinstance(other, str) or other != n[:-5] or not state.ID_RE.fullmatch(other)
                or not _claim_path(root) or ("cwd" in c and not _claim_path(cwd))
                or not isinstance(patterns, list) or not patterns
                or not all(isinstance(p, str) and policy._comps(p) for p in patterns)
                or type(created) not in (int, float) or not 0 < created < float("inf")):
            raise Blocked("invalid ownership claim %s" % path)
        if other == sid:
            continue
        overlap = next(((a, b) for a in owned for b in patterns if policy.owned_overlap(a, b)), None)
        if overlap is None:
            continue
        try:
            m = _read_json(os.path.join(root, "sessions", other, "session.json"))
        except FileNotFoundError:
            m = None
        except (OSError, ValueError, RecursionError) as e:
            raise Blocked("cannot read session %s for ownership claim %s: %s" % (other, path, e)) from e
        if m is None:
            active = now - created < ACTIVE_GRACE
        elif m.get("access") != "write" or not isinstance(m.get("status"), str):
            raise Blocked("invalid session %s for ownership claim %s" % (other, path))
        elif m["status"] in events.TERMINAL:
            active = False
        else:
            try:
                fresh = not m.get("supervisor") and now - _age(m["created_at"]) < ACTIVE_GRACE
            except (KeyError, ValueError, TypeError):
                fresh = True  # an unparseable creation time cannot prove the session is old
            active = store.alive(m) or fresh
        if active:
            a, b = overlap
            raise Blocked("--owned %r overlaps %r owned by active session %s; owned paths of concurrent "
                          "write sessions must be disjoint" % (a, b, other))
        if m and m.get("child_pid") and m["status"] not in events.TERMINAL:
            other_store = state.Store(root)
            reconcile_one(other_store, other)
            if other_store.read(other)["status"] not in events.TERMINAL:
                raise Blocked("cannot confirm cleanup of write session %s before releasing its claim" % other)
        if cwd is None and m is not None:
            cwd = m.get("cwd")  # claims written before trusted execution stored cwd only in the session
            if not _claim_path(cwd):
                raise Blocked("cannot verify the worktree for ownership claim %s" % path)
        if cwd is not None:
            # Even an unregistered harness can inherit the worktree lease.
            fd = _worktree_lease(common, cwd, other)
            os.close(fd)
        release_claim(common, other)


def start_session(store, role, binding, cwd, prompt, stream=None, timeout=None, owned=(),
                  resume_of=None, resume_id=None, session_id=None, operation=None):
    """Start a session or adopt the supervisor already launched for a task operation."""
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
                              resume_id, sid, operation)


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
                   resume_id, sid, operation):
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
    guard = claim_guard(git["common"]) if git else contextlib.nullcontext()
    # Close the dispatcher's copies before a fast supervisor can acquire the guard and finish.
    with guard, contextlib.ExitStack() as launch:
        lease_fds = []
        launch_fd = store.lease("launch-" + sid, sid)
        launch.callback(os.close, launch_fd)
        if git:
            _owned_conflict(store, sid, owned, git["common"])
            lease_fds = _hold_write_leases(launch, store, sid, git["common"], cwd, role, stream)
            claim_owned(git["common"], sid, store.root, owned, cwd)
        sock_path, _ = notify.sock_path_for(store, sid)
        try:
            meta = {"id": sid, "role": role, "access": access, "stream": stream, "harness": binding["harness"],
                    "model": binding["model"], "effort": binding["effort"], "account": acct,
                    "permissions": permissions, "config_dir": config_dir, "validated_executable": executable,
                    "cwd": cwd, "owned_paths": list(owned), "timeout": timeout, "resume_of": resume_of,
                    "resume_id": resume_id, "native_session_id": resume_id, "supervisor": None,
                    "child_pid": None, "child_token": None, "status": "starting", "git": git, "notify_sock": sock_path,
                    "created_at": events.now(), "started_at": None, "finished_at": None,
                    "operation": operation}
            if not operation or not os.path.isfile(store.path(sid, "session.json")):
                store.create(sid, meta, prompt)
        except BaseException:
            if git:
                release_claim(git["common"], sid)
            raise
        srv_sock = launch.enter_context(notify.bind_listener(sock_path))
        pass_fds = [srv_sock.fileno(), launch_fd, *lease_fds]
        log = launch.enter_context(open(store.path(sid, "supervisor.log"), "ab"))
        try:
            proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", BOOT, RT_DIR, store.root, sid,
                                     *map(str, pass_fds)],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=store.root,
                                    start_new_session=True, pass_fds=pass_fds)
        except OSError as e:
            launch.close()
            _terminate(store, sid, "failed", "unavailable", "cannot start supervisor: %s" % e)
            raise
    token = None
    for _ in range(40):  # the identity token is mandatory: without it reconcile could never tell dead from alive
        token = state.pid_token(proc.pid)
        if token is not None or _child_exited(proc.pid):
            break
        time.sleep(0.05)
    if token is None:
        current = store.read(sid)
        if current["status"] in events.TERMINAL:
            return current
        _killpg(proc, signal.SIGKILL)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        else:
            # Once running, the supervisor may have launched a harness in its own group.
            reconcile_one(store, sid)
        raise Blocked("supervisor for session %s exited or could not be identified at startup" % sid)
    store.update(sid, supervisor={"pid": proc.pid, "token": token})
    return store.read(sid)


class Emitter:
    """Callable handed to adapters. Injects session.started first, tracks the native id, rejects bad events."""

    def __init__(self, store, sid, harness, writer, on_write=None):
        self.store, self.sid, self.harness, self.writer = store, sid, harness, writer
        self.on_write = on_write
        self.native = store.read(sid).get("native_session_id")
        self.started, self.texts, self.lock = False, [], threading.Lock()
        self.text_len, self.text_cut = 0, False
        self.rawlock, self.raw_len, self.raw_cut = threading.Lock(), 0, False
        self.redactor = events.DEFAULT_REDACTOR  # replaced by the run's redactor once the credentials are known
        self.rawfd = os.open(store.path(sid, "raw.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def raw(self, line):
        data = (self.redactor.text(line) + "\n").encode("utf-8", "replace")
        with self.rawlock:
            if self.raw_len + len(data) > RAW_CAP:
                if not self.raw_cut:
                    self.raw_cut = True
                    os.write(self.rawfd, b'{"qrt":"raw.jsonl truncated: size cap reached"}\n')
                return
            self.raw_len += len(data)
            os.write(self.rawfd, data)

    def ensure_started(self):
        if not self.started:
            self._write({"type": "session.started", "harness": self.harness, "native_session_id": self.native})

    def __call__(self, ev):
        with self.lock:
            try:
                ev = dict(ev)
                if ev.get("type") == "session.started":
                    ev.setdefault("harness", self.harness)
                if ev.get("type") == "error" and ev.get("class") is None:
                    ev["class"] = events.classify_message(ev.get("message"))  # fallback: the adapter gave no class
                ev = events.normalize(ev)
                if ev["type"] == "session.finished":
                    raise ValueError("adapters must not emit session.finished")
            except (ValueError, TypeError, AttributeError) as e:
                ev = {"type": "error", "class": "unknown", "message": "invalid adapter event: %s" % e, "retry_at": None}
            if ev["type"] != "session.started":
                self.ensure_started()
            self._write(ev)

    def _write(self, ev):
        if ev["type"] == "session.started":
            self.started = True
            if ev["native_session_id"]:
                self.native = ev["native_session_id"]
                self.store.update(self.sid, native_session_id=self.native)
        elif ev["type"] == "text":
            room = TEXTS_CAP - self.text_len
            if room > 0:
                self.texts.append(ev["text"][:room])
                self.text_len += len(self.texts[-1])
            if len(ev["text"]) > max(room, 0):
                self.text_cut = True
        self.writer.write(ev)
        if self.on_write is not None:
            self.on_write("e")


def _stop_requested(store, sid, stop):
    return stop.is_set() or os.path.exists(store.path(sid, "cancel"))


def _write_all(fd, data):
    while data:
        n = os.write(fd, data)
        if n <= 0:
            break
        data = data[n:]


def _emit_redacted(fd, redactor, data):
    try:
        _write_all(fd, redactor.text(data.decode("utf-8", "replace")).encode("utf-8", "replace"))
    except OSError:
        pass


def _redact_fd(read_fd, write_fd, redactor):
    """Line-buffer bytes so a secret is redacted before it is written. Closes read_fd."""
    buf = b""
    try:
        while True:
            try:
                chunk = os.read(read_fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                if buf:
                    _emit_redacted(write_fd, redactor, buf)
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                _emit_redacted(write_fd, redactor, line + b"\n")
    finally:
        os.close(read_fd)


def _splice_stderr(redactor):
    """Point fd 2 at a pipe whose reader writes redacted bytes to the original log."""
    try:
        sys.stderr.flush()
    except Exception:
        pass
    saved = os.dup(2)
    read_fd, write_fd = os.pipe()
    os.dup2(write_fd, 2)
    os.close(write_fd)
    thread = threading.Thread(target=_redact_fd, args=(read_fd, saved, redactor), name="qrt-stderr", daemon=True)
    thread.start()
    return saved, thread


def _unsplice_stderr(saved, thread):
    try:
        sys.stderr.flush()
    except Exception:
        pass
    try:
        os.dup2(saved, 2)
    except OSError:
        pass
    if thread is not None:
        thread.join(2)
    try:
        os.close(saved)
    except OSError:
        pass


def _spawn_file_redactor(read_fd, path, redactor):
    out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def go():
        try:
            _redact_fd(read_fd, out, redactor)
        finally:
            os.close(out)

    thread = threading.Thread(target=go, name="qrt-harness-err", daemon=True)
    thread.start()
    return thread


def run(store, sid, notify_fd=None, lease_fds=()):
    meta = store.read(sid)
    sock_path = meta.get("notify_sock") or notify.sock_path_for(store, sid)[0]
    srv = None
    try:
        srv_sock = socket.socket(fileno=notify_fd) if notify_fd is not None else notify.bind_listener(sock_path)
        srv = notify.Server(srv_sock, sock_path)
    except OSError:
        srv = None
    writer = events.EventWriter(store.path(sid, "events.jsonl"))
    emit = Emitter(store, sid, meta["harness"], writer, on_write=(srv.notify if srv else None))
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # keep exited children waitable until cleanup
    cancel_ev, reason, failure = threading.Event(), None, None
    proc, t = None, None
    box = {}
    splice = None
    err_thread = None
    violated = False
    try:
        adapter = adapters.get(meta["harness"])
        cred = adapter.credential_spec()
        red = events.Redactor(policy.credential_values(cred, os.environ, meta.get("account"), meta["cwd"]))
        writer.redactor = emit.redactor = red
        splice = _splice_stderr(red)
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
                store.update(sid, status="running", started_at=events.now(),
                             supervisor={"pid": os.getpid(), "token": state.pid_token(os.getpid())})
                err_r, err_w = os.pipe()
                err_thread = _spawn_file_redactor(err_r, store.path(sid, "harness.stderr"), red)
                try:
                    # The harness keeps write leases held if the supervisor dies before reconciliation.
                    proc = subprocess.Popen(list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_w,
                                            env=env, cwd=meta["cwd"], start_new_session=True,
                                            pass_fds=lease_fds, universal_newlines=True, encoding="utf-8",
                                            errors="replace", bufsize=1)
                finally:
                    os.close(err_w)
                child_token = state.pid_token(proc.pid)
                store.update(sid, child_pid=proc.pid, child_token=child_token)
                if child_token is None and not _child_exited(proc.pid):
                    raise Blocked("cannot identify the harness process before sending the prompt")
                exited = threading.Event()

                def observe_exit():
                    if _child_exited(proc.pid, block=True):
                        exited.set()

                def drive():
                    try:
                        box["result"] = adapter.drive(proc, spec, emit, cancel_ev)
                    except BaseException as e:
                        box["error"] = e

                threading.Thread(target=observe_exit, daemon=True).start()
                t = threading.Thread(target=drive, daemon=True)
                t.start()
                deadline = time.monotonic() + meta["timeout"] if meta["timeout"] else None
                shutdown_deadline = None
                t0, termed = None, False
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
                    elif now - t0 >= 2 * GRACE:
                        break  # final cleanup sends SIGKILL even if the adapter is stuck
                    elif now - t0 >= GRACE and not termed:
                        termed = True
                        _killpg(proc, signal.SIGTERM)
                    if t.is_alive():
                        t.join(0.1)
                        continue
                    if shutdown_deadline is None:
                        shutdown_deadline = now + getattr(adapter, "shutdown_grace", GRACE)
                    if exited.is_set() or now >= shutdown_deadline:
                        break
                    exited.wait(min(0.1, shutdown_deadline - now))
    except BaseException as e:
        failure = "supervisor error: %s: %s" % (type(e).__name__, e)
        if isinstance(e, Blocked):
            _err(emit, "policy_violation", str(e))
    finally:
        try:
            if proc is not None:
                _stop_harness(proc, sid)
                if t is not None and t.ident is not None:
                    t.join(GRACE)
                if t is None or not t.is_alive():
                    _close_harness_pipes(proc)
            if err_thread is not None:
                err_thread.join(2)
            if "error" in box:
                failure = "adapter error: %r" % (box["error"],)
            _publish_finish(store, meta, lease_fds, emit, writer, box.get("result"),
                            reason or ("cancelled" if stop.is_set() else None), failure, proc, violated)
        finally:
            if splice is not None:
                _unsplice_stderr(*splice)
            if srv is not None:
                srv.close()


def _stop_harness(proc, sid):
    _killpg(proc, signal.SIGKILL)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired as e:
        raise Blocked("harness leader of session %s has not stopped" % sid) from e
    _confirm_group_stopped(proc.pid, sid)


def _publish_finish(store, meta, lease_fds, emit, writer, result, reason, failure, proc, violated):
    sid, git = meta["id"], meta["git"]
    guard = claim_guard(git["common"]) if git else contextlib.nullcontext()
    with guard:
        # The group has stopped. Serialize lease release and terminal publication with new writers.
        for fd in lease_fds:
            os.close(fd)
        _finish(store, sid, emit, writer, result, reason, failure, proc, violated)


def _close_harness_pipes(proc):
    # A descendant can keep a pipe open. Closing while another thread is blocked on it can hang.
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None and not pipe.closed:
            with contextlib.suppress(AttributeError, OSError, ValueError):
                poller = select.poll()
                poller.register(pipe, select.POLLHUP | select.POLLERR)
                if poller.poll(0):
                    pipe.close()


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


def _finish(store, sid, emit, writer, result, reason, failure, proc, violated=False):
    """Always write a terminal session.finished, whatever happened.

    Precedence, strongest first: a policy violation (failed) > timeout > cancelled > the adapter's own verdict
    (failed, completed) > crashed. A `completed` result that arrives after a timeout or cancel was already recorded
    (the harness finished during the escalation grace) therefore never wins: the operator's stop request stands."""
    rc = proc.returncode if proc is not None else None
    if reason == "timeout":
        _err(emit, "timeout", "session exceeded its timeout")
    if violated:
        status = "failed"
    elif reason:
        status = reason
    elif result and result.get("status") in ("completed", "failed"):
        status = result["status"]
    else:
        status = "crashed"
        _err(emit, "crash", failure or "harness ended without a result (exit code %s)" % rc)
    if failure and status != "crashed":
        _err(emit, "unknown", failure)
    emit.ensure_started()
    text = (result or {}).get("result_text")
    if text is None:
        text = "".join(emit.texts) + ("\n[truncated: text size cap reached]" if emit.text_cut else "")
    native = (result or {}).get("native_session_id")
    if not events.valid_native_id(native):
        native = emit.native
    writer.write({"type": "session.finished", "status": status, "result_text": text, "native_session_id": native})
    store.update(sid, status=status, native_session_id=native, finished_at=events.now(), exit_code=rc)


def _err(emit, cls, msg):
    emit({"type": "error", "class": cls, "message": msg})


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


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def main(root, sid, notify_fd=None, launch_fd=None, *lease_fds):
    try:
        run(state.Store(root), sid, notify_fd=notify_fd, lease_fds=lease_fds)
    finally:
        if launch_fd is not None:
            os.close(launch_fd)


def _terminate(store, sid, status, cls, msg):
    """Write a terminal record for a session whose supervisor is gone (never started, or died)."""
    with store.locked(sid):
        _terminate_locked(store, sid, status, cls, msg)


def _terminate_locked(store, sid, status, cls, msg):
    path = store.path(sid, "events.jsonl")
    meta = store.read(sid)
    w = events.EventWriter(path)
    native = meta["native_session_id"] if events.valid_native_id(meta["native_session_id"]) else None
    try:
        if not any(e["type"] == "session.started" for e in events.read_events(path)):
            w.write({"type": "session.started", "harness": meta["harness"], "native_session_id": native})
        w.write({"type": "error", "class": cls, "message": msg})
        w.write({"type": "session.finished", "status": status, "result_text": None, "native_session_id": native})
    finally:
        w.close()
    store.write(sid, dict(meta, status=status, finished_at=events.now()))
    sock_path = meta.get("notify_sock") or notify.sock_path_for(store, sid)[0]
    try:
        os.unlink(sock_path)
    except OSError:
        pass


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Orphans can remain as zombies until their new parent reaps them.
    try:
        entries = os.listdir("/proc")
        for name in entries:
            if name.isdecimal():
                try:
                    with open("/proc/%s/stat" % name) as f:
                        line = f.read()
                    fields = line[line.rindex(")") + 2:].split()
                    # An exited leader can still have other threads (num_threads is field 20).
                    if int(fields[2]) == pgid and (fields[0] not in ("Z", "X") or int(fields[17]) > 1):
                        return True
                except (FileNotFoundError, ProcessLookupError):
                    continue
    except (OSError, IndexError, ValueError):
        return True  # the group exists and we cannot rule out live members
    return False


def _confirm_group_stopped(pid, sid):
    if _group_alive(pid):
        time.sleep(min(GRACE, 0.2))
        if _group_alive(pid):
            raise Blocked("harness process group of session %s has not stopped" % sid)


def _reconcile_child(meta):
    pid, token = meta.get("child_pid"), meta.get("child_token")
    if type(pid) is not int or pid <= 1:
        return
    current = state.pid_token(pid)
    if current is not None and token is not None and current != token:
        return  # PID reuse means the original group no longer holds that ID.
    try:
        if current is None or token is None:
            raise Blocked("the recorded harness leader cannot be identified")
        pidfd_open = getattr(os, "pidfd_open", None)
        pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
        if pidfd_open is None or pidfd_send_signal is None:
            raise Blocked("Python pidfd signaling is unavailable")
        fd = pidfd_open(pid)
        try:
            if (state.pid_token(pid) != token or pid == os.getpgrp()
                    or os.getpgid(pid) != pid or os.getsid(pid) != pid):
                raise Blocked("the recorded harness session leader could not be verified")
            # A live pidfd target binds the numeric PID checks above to this handle.
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if poller.poll(0):
                raise Blocked("the harness leader exited during verification")
            pidfd_send_signal(fd, signal.SIGKILL, None, _PIDFD_SIGNAL_PROCESS_GROUP)
        finally:
            os.close(fd)
    except (Blocked, OSError) as e:
        if _group_alive(pid):
            raise Blocked("cannot safely stop the orphan harness of session %s (process group %d): %s. "
                          "Verify and stop the orphan group manually, then retry reconciliation."
                          % (meta["id"], pid, e)) from e
        return
    _confirm_group_stopped(pid, meta["id"])


def reconcile_one(store, sid):
    """Mark a running/starting session crashed when its supervisor is gone. Returns True if changed."""
    with store.locked(sid), contextlib.ExitStack() as leases:
        meta = store.read(sid)
        if meta["status"] in events.TERMINAL or store.alive(meta):
            return False
        cancelled = os.path.exists(store.path(sid, "cancel"))
        if not meta.get("supervisor"):
            if meta.get("operation") and meta["status"] == "starting":
                return False  # The task can replay a launch that never recorded a supervisor.
            if time.time() - _age(meta["created_at"]) < ACTIVE_GRACE:
                return False  # Dispatch has not recorded the supervisor yet.
        _reconcile_child(meta)
        git = meta.get("git")
        if git:
            _hold_write_leases(leases, store, sid, git["common"], meta["cwd"], meta["role"], meta["stream"])
        evs = events.read_events(store.path(sid, "events.jsonl"))
        if evs and evs[-1]["type"] == "session.finished":  # died between journal and session.json
            store.write(sid, dict(meta, status=evs[-1]["status"], finished_at=events.now(),
                                  native_session_id=evs[-1]["native_session_id"]))
        elif cancelled:
            _terminate_locked(store, sid, "cancelled", "unknown", "cancel requested and the supervisor is gone")
        else:
            _terminate_locked(store, sid, "crashed", "crash", "supervisor process disappeared (pid/start-time token gone)")
        return True


def _age(iso):
    return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))


def reconcile(store, ids=None, *, blocked=None):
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


def cancel(store, sid):
    meta = store.read(sid)
    if meta["status"] in events.TERMINAL:
        return "already_finished"
    with open(store.path(sid, "cancel"), "w") as f:
        f.write(events.now())
    sup = meta.get("supervisor")
    if meta["status"] in ("starting", "running") and store.alive(meta):
        try:
            os.kill(sup["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    else:
        reconcile_one(store, sid)
    return "requested"


def wait(store, ids, any_mode=False, timeout=None):
    """Block on session state using event-driven AF_UNIX + selectors wakeups. Returns (done, pending)."""
    return notify.wait_sessions(store, ids, any_mode=any_mode, timeout=timeout, reconcile_fn=reconcile_one)
