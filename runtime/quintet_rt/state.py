"""Session store: per-project 0700 state dir, atomic session.json, flock leases, pid identity tokens."""
import contextlib
import contextvars
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time

from .events import TERMINAL
from .policy import Blocked

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
ADVANCE_FDS = contextvars.ContextVar("advance_fds", default=())


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def state_path(project, env=None):
    env = os.environ if env is None else env
    if env.get("QUINTET_STATE_DIR"):
        root = os.path.abspath(env["QUINTET_STATE_DIR"])
    else:
        base = env.get("XDG_STATE_HOME") or ""
        if not os.path.isabs(base):
            base = os.path.join(os.path.expanduser("~"), ".local", "state")
        root = os.path.join(base, "quintet", digest(os.path.realpath(project)))
    return root


def state_dir(project, env=None):
    root = state_path(project, env)
    os.makedirs(root, mode=0o700, exist_ok=True)
    st = os.lstat(root)
    if not stat.S_ISDIR(st.st_mode):
        raise Blocked("state dir %s is not a directory" % root)
    if st.st_uid != os.geteuid():
        raise Blocked("state dir %s is not owned by the current user" % root)
    os.chmod(root, 0o700)
    return os.path.realpath(root)


def pid_token(pid):
    """Process identity (start time). None if the pid is gone or a zombie."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            data = f.read()
        rest = data[data.rindex(")") + 2:].split()
        return None if rest[0] in ("Z", "X") else rest[19]
    except (FileNotFoundError, ProcessLookupError):
        if os.path.isdir("/proc"):
            return None
    except (OSError, ValueError, IndexError):
        pass
    try:  # no /proc: fall back to ps
        out = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode().split(None, 1)
        return out[1].strip() if len(out) == 2 and not out[0].startswith("Z") else None
    except OSError:
        return None


def new_id():
    return "%s-%s" % (time.strftime("%Y%m%dT%H%M%S", time.gmtime()), secrets.token_hex(3))


@contextlib.contextmanager
def file_guard(path):
    """Blocking exclusive flock on path (created if needed): released on exit or when the process dies."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def advance_guard(path):
    with file_guard(path) as fd:
        token = ADVANCE_FDS.set(ADVANCE_FDS.get() + (fd,))
        try:
            yield
        finally:
            ADVANCE_FDS.reset(token)


def acquire_lease(path, label, sid):
    """Exclusive non-blocking flock lease at path. The supervisor inherits the fd, so a dead supervisor frees it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = os.read(fd, 100).decode(errors="replace").strip() or "unknown"
        os.close(fd)
        raise Blocked("duplicate dispatch: lease %s is held by live session %s" % (label, holder))
    os.ftruncate(fd, 0)
    os.write(fd, sid.encode())
    return fd


class Store:
    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "sessions"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(root, "leases"), mode=0o700, exist_ok=True)

    def sdir(self, sid):
        if not ID_RE.match(sid or ""):
            raise ValueError("invalid session id %r" % (sid,))
        return os.path.join(self.root, "sessions", sid)

    def path(self, sid, name):
        return os.path.join(self.sdir(sid), name)

    def ids(self):
        """Sessions that have a session.json (a dir mid-creation or left by a crash has none: skipped)."""
        base = os.path.join(self.root, "sessions")
        return sorted(n for n in os.listdir(base)
                      if ID_RE.match(n) and os.path.isfile(os.path.join(base, n, "session.json")))

    def create(self, sid, meta, prompt):
        d = self.sdir(sid)
        if meta.get("operation"):
            # The caller serializes creation and has already checked for committed metadata.
            os.makedirs(d, mode=0o700, exist_ok=True)
        else:
            os.mkdir(d, 0o700)
        path = os.path.join(d, "prompt.txt")
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prompt)
        os.replace(tmp, path)
        self.write(sid, meta)

    def launch_busy(self, sid):
        try:
            fd = self.lease("launch-" + sid, sid)
        except Blocked:
            return True
        os.close(fd)
        return False

    def read(self, sid):
        try:
            with open(self.path(sid, "session.json")) as f:
                return json.load(f)
        except FileNotFoundError:
            raise ValueError("unknown session %r" % sid)

    def write(self, sid, meta):
        p = self.path(sid, "session.json")
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(p),
                                             prefix="session.json.tmp.", delete=False) as f:
                tmp = f.name
                json.dump(meta, f, indent=1, sort_keys=True)
            os.replace(tmp, p)  # atomic
            tmp = None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    @contextlib.contextmanager
    def locked(self, sid):
        fd = os.open(self.path(sid, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def guard(self, name):
        """Blocking store-wide flock, to make check-then-create sequences atomic across dispatchers of this store."""
        return file_guard(os.path.join(self.root, "leases", name + ".guard"))

    def update(self, sid, **kw):
        with self.locked(sid):
            meta = self.read(sid)
            meta.update(kw)
            self.write(sid, meta)
            return meta

    def alive(self, meta):
        """Live only with an identity token: a missing token can never match (None == None would keep a dead or
        unidentifiable supervisor 'alive' forever), so such a session is reconciled as crashed."""
        sup = meta.get("supervisor")
        if not isinstance(sup, dict) or not isinstance(sup.get("pid"), int) or sup.get("token") is None:
            return False
        return pid_token(sup["pid"]) == sup["token"]

    def lease(self, name, sid):
        """Exclusive flock lease. The supervisor inherits the fd, so a dead supervisor frees it."""
        return acquire_lease(os.path.join(self.root, "leases", name + ".lock"), name, sid)


def is_terminal(meta):
    return meta.get("status") in TERMINAL
