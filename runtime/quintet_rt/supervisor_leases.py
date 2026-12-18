"""Repository ownership claims and inherited write leases."""
import calendar
import contextlib
import json
import os
import threading
import time

from . import events, policy, state
from .policy import Blocked
from .supervisor_process import supervisor_alive

ACTIVE_GRACE = 30  # seconds an unregistered session or claim still counts as active
_HELD_GUARDS = threading.local()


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


def _lease_held_by_other(err, sid):
    """Return True when a Blocked lease error proves a different named session holds the exclusive flock."""
    marker = " is held by live session "
    msg = str(err)
    if marker not in msg:
        return False
    holder = msg.rsplit(marker, 1)[1].strip()
    return bool(holder) and holder != sid and holder != "unknown"


def _hold_write_leases(stack, store, sid, common, cwd, role, stream, *, ignore_other_holder=False):
    def take(fn):
        try:
            fd = fn()
        except Blocked as e:
            if ignore_other_holder and _lease_held_by_other(e, sid):
                return None
            raise
        stack.callback(os.close, fd)
        return fd

    acquirers = [
        lambda: store.lease("cwd-" + state.digest(os.path.realpath(cwd)), sid),
        lambda: _worktree_lease(common, cwd, sid),
    ]
    if stream:
        acquirers.append(lambda: store.lease("stream-%s-%s" % (role, state.digest(stream)), sid))
    fds = []
    for fn in acquirers:
        fd = take(fn)
        if fd is not None:
            fds.append(fd)
    return fds


@contextlib.contextmanager
def claim_guard(common):
    """Serialize writer dispatch and terminal publication across all state dirs for one repository."""
    key = os.path.realpath(common)
    held = getattr(_HELD_GUARDS, "paths", None)
    if held is None:
        held = _HELD_GUARDS.paths = set()
    if key in held:
        yield None
        return
    try:
        os.makedirs(_claims_dir(common), mode=0o700, exist_ok=True)
    except OSError as e:
        raise Blocked("cannot record ownership claims in %s: %s" % (_claims_dir(common), e))
    with state.file_guard(os.path.join(_claims_dir(common), "dispatch.guard")) as fd:
        held.add(key)
        try:
            yield fd
        finally:
            held.discard(key)


def _read_json(path):
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _claim_path(value):
    return isinstance(value, str) and os.path.isabs(value) and "\0" not in value


def _owned_conflict(sid, owned, common, *, read_json, reconcile_one):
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
            c = read_json(path)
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
            m = read_json(os.path.join(root, "sessions", other, "session.json"))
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
            active = fresh or supervisor_alive(m)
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
            # When the claimed session is already terminal, a different live writer holding the worktree lease
            # proves `other` does not hold it, so do not false-block on the disjoint active writer.
            try:
                fd = _worktree_lease(common, cwd, other)
            except Blocked as e:
                if not (m is not None and m["status"] in events.TERMINAL and _lease_held_by_other(e, other)):
                    raise
            else:
                os.close(fd)
        release_claim(common, other)


@contextlib.contextmanager
def release_for_publication(meta, lease_fds):
    git = meta["git"]
    guard = claim_guard(git["common"]) if git else contextlib.nullcontext()
    with guard:
        # The caller has confirmed the group stopped. Keep new writers out until publication finishes.
        for fd in lease_fds:
            os.close(fd)
        yield
        if git:
            release_claim(git["common"], meta["id"])


def _age(iso):
    return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
