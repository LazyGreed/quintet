"""Harness output, redaction and terminal journal publication."""
import os
import sys
import threading

from . import events, notify

TEXTS_CAP = 1 << 20  # characters retained for the fallback result
RAW_CAP = 64 << 20  # bytes retained in raw.jsonl before truncation
STDERR_CAP = 16 << 20  # bytes retained in harness.stderr before truncation
REDACT_BUF_CAP = 64 << 10  # max bytes buffered without newline before flushing
_STDERR_TRUNC_MARK = b"\n[truncated: stderr size cap reached]\n"


class Emitter:
    """Callable handed to adapters. Injects session.started first, tracks the native id, rejects bad events."""

    def __init__(self, store, sid, harness, writer, on_write=None, raw_cap=None, texts_cap=None):
        self.store, self.sid, self.harness, self.writer = store, sid, harness, writer
        self.on_write = on_write
        self._raw_cap = raw_cap
        self._texts_cap = texts_cap
        self.native = store.read(sid).get("native_session_id")
        self.started, self.texts, self.lock = False, [], threading.Lock()
        self.text_len, self.text_cut = 0, False
        self.rawlock, self.raw_len, self.raw_cut = threading.Lock(), 0, False
        self.redactor = events.DEFAULT_REDACTOR  # replaced by the run's redactor once the credentials are known
        self.rawfd = os.open(store.path(sid, "raw.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def _limits(self):
        return (
            self._raw_cap if self._raw_cap is not None else RAW_CAP,
            self._texts_cap if self._texts_cap is not None else TEXTS_CAP,
        )

    def raw(self, line):
        data = (self.redactor.text(line) + "\n").encode("utf-8", "replace")
        with self.rawlock:
            if self.rawfd is None:
                return
            if self.raw_len + len(data) > self._limits()[0]:
                if not self.raw_cut:
                    self.raw_cut = True
                    _write_all(self.rawfd, b'{"qrt":"raw.jsonl truncated: size cap reached"}\n')
                return
            self.raw_len += len(data)
            _write_all(self.rawfd, data)

    def close(self):
        with self.rawlock:
            fd = self.rawfd
            self.rawfd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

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
            room = self._limits()[1] - self.text_len
            if room > 0:
                self.texts.append(ev["text"][:room])
                self.text_len += len(self.texts[-1])
            if len(ev["text"]) > max(room, 0):
                self.text_cut = True
        self.writer.write(ev)
        if self.on_write is not None:
            self.on_write("e")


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


def _redact_fd(read_fd, write_fd, redactor, *, max_bytes=None, close_write=False):
    """Line-buffer bytes so a secret is redacted before it is written. Caps memory and optional total output."""
    max_lit = max((len(s.encode("utf-8", "replace")) for s in getattr(redactor, "literals", ())), default=0)
    overlap = max(max_lit, 512)
    buf_cap = max(REDACT_BUF_CAP, overlap * 2)
    buf = b""
    written = 0
    truncated = False

    def emit_bytes(out):
        nonlocal written, truncated
        if truncated or not out:
            return
        try:
            if max_bytes is None:
                _write_all(write_fd, out)
                return
            room = max_bytes - written
            if len(out) <= room:
                _write_all(write_fd, out)
                written += len(out)
            else:
                if room > 0:
                    _write_all(write_fd, out[:room])
                    written += room
                truncated = True
                _write_all(write_fd, _STDERR_TRUNC_MARK)
        except OSError:
            pass

    def emit_redacted(raw):
        emit_bytes(redactor.text(raw.decode("utf-8", "replace")).encode("utf-8", "replace"))

    try:
        while True:
            try:
                chunk = os.read(read_fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                if buf and not truncated:
                    emit_redacted(buf)
                break
            if truncated:
                continue  # keep draining pipe until EOF so child never stalls on stderr
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                emit_redacted(line + b"\n")
                if truncated:
                    buf = b""
                    break
            if not truncated and len(buf) > buf_cap:
                red = redactor.text(buf.decode("utf-8", "replace")).encode("utf-8", "replace")
                if len(red) > overlap:
                    cut = len(red) - overlap
                    while cut > 0 and (red[cut] & 0xC0) == 0x80:
                        cut -= 1
                    emit_bytes(red[:cut])
                    buf = b"" if truncated else red[cut:]
                else:
                    buf = red
    finally:
        try:
            os.close(read_fd)
        except OSError:
            pass
        if close_write:
            try:
                os.close(write_fd)
            except OSError:
                pass


def _splice_stderr(redactor):
    """Point fd 2 at a pipe whose reader writes redacted bytes to the original log."""
    try:
        sys.stderr.flush()
    except Exception:
        pass
    saved = write_target = read_fd = write_fd = None
    duped = False
    try:
        saved = os.dup(2)
        write_target = os.dup(saved)
        read_fd, write_fd = os.pipe()
        os.dup2(write_fd, 2)
        duped = True
        os.close(write_fd)
        write_fd = None
        thread = threading.Thread(
            target=_redact_fd,
            args=(read_fd, write_target, redactor),
            kwargs={"close_write": True},
            name="qrt-stderr",
            daemon=True,
        )
        thread.start()
        return saved, thread
    except BaseException:
        if duped and saved is not None:
            try:
                os.dup2(saved, 2)
            except OSError:
                pass
        for fd in (write_fd, read_fd, write_target, saved):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise


def _unsplice_stderr(saved, thread):
    try:
        sys.stderr.flush()
    except Exception:
        pass
    try:
        os.dup2(saved, 2)
    except OSError:
        pass
    try:
        os.close(saved)
    except OSError:
        pass
    if thread is not None:
        thread.join(2)


def _spawn_file_redactor(read_fd, path, redactor, max_bytes=None):
    out = None
    cap = STDERR_CAP if max_bytes is None else max_bytes
    try:
        out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        thread = threading.Thread(
            target=_redact_fd,
            args=(read_fd, out, redactor),
            kwargs={"max_bytes": cap, "close_write": True},
            name="qrt-harness-err",
            daemon=True,
        )
        thread.start()
        return thread
    except BaseException:
        if out is not None:
            try:
                os.close(out)
            except OSError:
                pass
        try:
            os.close(read_fd)
        except OSError:
            pass
        raise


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
