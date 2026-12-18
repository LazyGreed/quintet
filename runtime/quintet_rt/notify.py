"""Event-driven AF_UNIX + selectors notifications and cross-harness handoff formatting (Python 3.8+ stdlib)."""
import json
import os
import selectors
import socket
import stat
import threading
import time

from . import events, state

SUN_PATH_LIMIT = 100


def sock_path_for(store, sid):
    """Return (sock_path, is_external) keeping sun_path safely under Linux's 108-byte limit."""
    direct = store.path(sid, "notify.sock")
    if len(direct.encode("utf-8")) <= SUN_PATH_LIMIT:
        return direct, False
    uid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()
    base = os.path.join("/tmp", "qrt-n-%d" % uid)
    os.makedirs(base, mode=0o700, exist_ok=True)
    info = os.lstat(base)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise OSError("notification socket directory must be private and owned by this user: %s" % base)
    tag = state.digest(store.root + "\0" + sid)
    return os.path.join(base, tag + ".sock"), True


def bind_listener(sock_path):
    """Create and bind a non-blocking AF_UNIX stream listener socket at sock_path."""
    parent = os.path.dirname(sock_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.setblocking(False)
        srv.bind(sock_path)
        os.chmod(sock_path, 0o600)
        srv.listen(32)
    except BaseException:
        srv.close()
        raise
    return srv


class Server:
    """In-supervisor AF_UNIX notification server. Closing or SIGKILL delivers instant EOF/POLLHUP to waiters."""

    def __init__(self, listener_sock, sock_path):
        self.listener = listener_sock
        self.sock_path = sock_path
        self.listener.setblocking(False)
        self._lock = threading.Lock()
        self._clients = []
        self._closed = False
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._sel = selectors.DefaultSelector()
        self._sel.register(self.listener, selectors.EVENT_READ, data="accept")
        self._sel.register(self._wake_r, selectors.EVENT_READ, data="wake")
        self._thread = threading.Thread(target=self._loop, name="qrt-notify", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._closed:
            try:
                ready = self._sel.select(timeout=None)
            except (OSError, ValueError):
                break
            for key, _ in ready:
                if key.data == "wake":
                    try:
                        self._wake_r.recv(1024)
                    except OSError:
                        pass
                    if self._closed:
                        return
                elif key.data == "accept":
                    while True:
                        try:
                            conn, _ = self.listener.accept()
                        except BlockingIOError:
                            break
                        except OSError:
                            return
                        conn.setblocking(False)
                        with self._lock:
                            if self._closed:
                                conn.close()
                            else:
                                try:
                                    # Wake once on accept to cover events published while connect was queued.
                                    conn.sendall(b"r\n")
                                except OSError:
                                    conn.close()
                                else:
                                    self._clients.append(conn)

    def notify(self, kind="e"):
        """Broadcast a lightweight wakeup byte to all connected waiters."""
        msg = (kind + "\n").encode("ascii")
        dead = []
        with self._lock:
            for c in self._clients:
                try:
                    c.sendall(msg)
                except OSError:
                    dead.append(c)
            for c in dead:
                self._clients.remove(c)
                try:
                    c.close()
                except OSError:
                    pass

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            clients = list(self._clients)
            self._clients.clear()
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass
        self._thread.join(timeout=1.0)
        for c in clients:
            try:
                c.close()
            except OSError:
                pass
        for s in (self._sel, self.listener, self._wake_r, self._wake_w):
            try:
                s.close()
            except OSError:
                pass
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


def _resolve_sock_path(store, sid, meta):
    p = meta.get("notify_sock")
    if isinstance(p, str) and p:
        return p
    return sock_path_for(store, sid)[0]


def _connect(sock_path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.setblocking(False)
        try:
            s.connect(sock_path)
        except BlockingIOError:
            pass
        return s
    except OSError:
        s.close()
        return None


def _drain_sock(sock):
    """Returns False on EOF/disconnect, True if still connected."""
    while True:
        try:
            data = sock.recv(4096)
        except BlockingIOError:
            return True
        except OSError:
            return False
        if not data:
            return False


def wait_multi_sessions(entries, timeout=None, reconcile_fn=None, *, any_mode=False):
    """Multiplex AF_UNIX session sockets across multiple stores in one DefaultSelector loop.

    entries: sequence of (store, sid) pairs across distinct state_dirs.
    timeout: None or 0 means unlimited wait (no deadline).
    Returns (done_keys, pending_keys) where each key is (store.root, sid).
    """
    end = time.monotonic() + timeout if (timeout is not None and timeout != 0) else None
    pending = {}  # (store.root, sid) -> (store, sid), insertion-ordered
    for store, sid in entries:
        key = (store.root, sid)
        if key not in pending:
            pending[key] = (store, sid)
    done = []
    sel = selectors.DefaultSelector()
    conns = {}  # key -> socket

    def _close_conn(entry_key):
        sock = conns.pop(entry_key, None)
        if sock is not None:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _check_one(entry_key):
        pair = pending.get(entry_key)
        if pair is None:
            return
        store, sid = pair
        if reconcile_fn is not None:
            reconcile_fn(store, sid)
        meta = store.read(sid)
        if meta["status"] in events.TERMINAL:
            del pending[entry_key]
            done.append(entry_key)
            _close_conn(entry_key)

    def _check_keys(keys):
        for entry_key in list(keys):
            _check_one(entry_key)

    try:
        _check_keys(pending)
        last_fallback = time.monotonic()
        while True:
            if not pending or (any_mode and done):
                return done, list(pending)
            now = time.monotonic()
            if end is not None and now >= end:
                return done, list(pending)

            # Subscribe before re-checking newly registered keys to prevent missed wakeups.
            need_fallback_slice = False
            newly_registered = []
            for entry_key, (store, sid) in list(pending.items()):
                if entry_key in conns:
                    continue
                meta = store.read(sid)
                sock = _connect(_resolve_sock_path(store, sid, meta))
                if sock is not None:
                    conns[entry_key] = sock
                    sel.register(sock, selectors.EVENT_READ, data=entry_key)
                    newly_registered.append(entry_key)
                else:
                    need_fallback_slice = True

            if newly_registered:
                _check_keys(newly_registered)
                if not pending or (any_mode and done):
                    return done, list(pending)

            left = (end - time.monotonic()) if end is not None else None
            if left is not None and left <= 0:
                return done, list(pending)
            wait_for = left
            if need_fallback_slice:
                # Only if a session lacks a notify socket (e.g., unit-test mock without supervisor).
                wait_for = 0.05 if wait_for is None else min(wait_for, 0.05)

            events_ready = sel.select(timeout=wait_for)
            for sel_key, _ in events_ready:
                entry_key = sel_key.data
                if not _drain_sock(sel_key.fileobj):
                    _close_conn(entry_key)
                _check_one(entry_key)
            if need_fallback_slice and (not events_ready or (time.monotonic() - last_fallback) >= 0.05):
                _check_keys(k for k in list(pending) if k not in conns)
                last_fallback = time.monotonic()
    finally:
        for entry_key in list(conns):
            _close_conn(entry_key)
        sel.close()


def wait_sessions(store, ids, any_mode=False, timeout=None, reconcile_fn=None):
    """Block using selectors + AF_UNIX sockets until sessions terminate. Returns (done, pending)."""
    done_keys, pending_keys = wait_multi_sessions(
        [(store, sid) for sid in ids], timeout=timeout, reconcile_fn=reconcile_fn, any_mode=any_mode,
    )
    return [sid for _, sid in done_keys], [sid for _, sid in pending_keys]


def follow_events(store, sid, after, out, reconcile_fn=None):
    """Stream events from events.jsonl to out using AF_UNIX + selectors wakeups (no polling)."""
    seq = after
    offset = 0
    ev_path = store.path(sid, "events.jsonl")
    sel = selectors.DefaultSelector()
    sock = None

    def _emit_line(line):
        nonlocal seq
        try:
            ev = json.loads(line)
        except ValueError:
            return False
        if isinstance(ev, dict) and isinstance(ev.get("seq"), int) and ev["seq"] > seq:
            out.write(json.dumps(ev, separators=(",", ":")) + "\n")
            seq = ev["seq"]
            return True
        return False

    def _flush_new(final=False):
        nonlocal offset
        try:
            with open(ev_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                if size < offset:
                    offset = 0
                if size == offset:
                    return False
                f.seek(offset)
                chunk = f.read()
        except FileNotFoundError:
            return False
        emitted = False
        last_nl = chunk.rfind(b"\n")
        if last_nl >= 0:
            complete = chunk[:last_nl + 1]
            offset += len(complete)
            for line in complete.splitlines():
                if _emit_line(line):
                    emitted = True
            tail = chunk[last_nl + 1:]
        else:
            tail = chunk
        if final and tail.strip():
            if _emit_line(tail):
                offset += len(tail)
                emitted = True
        if emitted:
            out.flush()
        return emitted

    def _drop_sock():
        nonlocal sock
        if sock is not None:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass
            try:
                sock.close()
            except OSError:
                pass
            sock = None

    try:
        while True:
            _flush_new()
            if reconcile_fn is not None:
                reconcile_fn(store, sid)
            meta = store.read(sid)
            if meta["status"] in events.TERMINAL:
                if not _flush_new(final=True):
                    return 0
                continue
            if sock is None:
                sock = _connect(_resolve_sock_path(store, sid, meta))
                if sock is not None:
                    sel.register(sock, selectors.EVENT_READ, data=sid)
                    # Check-after-subscribe in case events arrived before connect.
                    _flush_new()
                    if reconcile_fn is not None:
                        reconcile_fn(store, sid)
                    if store.read(sid)["status"] in events.TERMINAL:
                        continue
            ready = sel.select(timeout=None if sock is not None else 0.05)
            for key, _ in ready:
                if not _drain_sock(key.fileobj):
                    _drop_sock()
    finally:
        _drop_sock()
        sel.close()


def build_handoff_brief(stream_id, base_ref, owned=(), read_paths=(), upstream_records=(),
                        base_brief="", stage="felix", integration_ref=None, checkout=None):
    """Format a deterministic cross-harness handoff brief with pinned refs and upstream summaries."""
    parts = [base_brief.strip()] if base_brief and base_brief.strip() else []
    meta_lines = ["## Automated Handoff Context"]
    if checkout:
        meta_lines.append("WORKFLOW: v2 | STREAM: %s | CHECKOUT: %s" % (stream_id, checkout))
    else:
        meta_lines.extend(("WORKFLOW: v2", "STREAM: %s" % stream_id))
    meta_lines.append("BASE: %s" % base_ref)
    if owned:
        meta_lines.append("WRITE_OWNERSHIP: %s" % ", ".join(owned))
    if read_paths:
        meta_lines.append("READ_PATHS: %s" % ", ".join(read_paths))
    if integration_ref:
        meta_lines.append("INTEGRATION_REF: %s" % integration_ref)
    if stage == "combined":
        meta_lines.append("INPUT_REFS: %s" % ",".join("%s=%s" % (up["id"], up["ref"]) for up in upstream_records))
    if upstream_records:
        meta_lines.append("")
        meta_lines.append("### Upstream Inputs")
        for up in upstream_records:
            line = "- %s (%s): REF=%s" % (up["id"], up.get("edge", "depends"), up["ref"])
            if up.get("verdict"):
                line += " VERDICT=%s" % up["verdict"]
            meta_lines.append(line)
            if up.get("diff_stat"):
                meta_lines.append("  diff_stat: %s" % up["diff_stat"].replace("\n", "; "))
            if up.get("result_text"):
                summary = " ".join(str(up["result_text"]).split())[:400]
                meta_lines.append("  result: %s" % summary)
    if stage == "vera":
        meta_lines.append("")
        meta_lines.append(
            "Respond with exact binding line: "
            "STREAM %s; VERDICT <PASS|FAIL|NOT RUN|BLOCKED>; REF <branch@sha>; BASE <sha>; VERIFIED_AGAINST <none|id=ref,...>"
            % stream_id
        )
    elif stage == "combined":
        meta_lines.append("")
        meta_lines.append(
            "Report the combined check commands, exit statuses, and observed results for INTEGRATION_REF, BASE, "
            "and INPUT_REFS. Use JOIN for this review. The runtime runs check-graph.sh join against your "
            "observed result and the existing stream verdicts after you report."
        )
        meta_lines.append(
            "Respond with exact combined binding line: "
            "JOIN; VERDICT <PASS|FAIL|NOT RUN|BLOCKED>; INTEGRATION_REF <branch@sha>; BASE <sha>; INPUT_REFS <id=branch@sha,...>"
        )
    parts.append("\n".join(meta_lines))
    return "\n\n".join(parts) + "\n"
