"""Transactional task SQLite store and lazy check-recovery.py wrapper (Python 3.8+ stdlib)."""
from contextlib import closing, contextmanager, nullcontext
import json
import os
import sqlite3
import subprocess
import sys
import uuid

from . import events, gates, state

DEFAULT_LIMIT = 8
STAGNATION_LIMIT = 2
_LEDGER_EFFECTS = (
    "record_failure",
    "finish_recovery_pass",
    "_finish_ledger_pass",
    "abandon_recovery_attempt",
    "record_strategy_change",
    "record_replan",
)
_ATTEMPT_EFFECTS = ("update_attempt", "bind_native_session")
_ALLOWED_OUTBOX_METHODS = frozenset(_LEDGER_EFFECTS + _ATTEMPT_EFFECTS)


def _validate_outbox(outbox):
    if not outbox:
        return
    effects = outbox.get("effects") if isinstance(outbox, dict) else None
    if not isinstance(effects, list):
        raise RecoveryBlocked("invalid recovery outbox")
    for effect in effects:
        if not (isinstance(effect, (list, tuple)) and len(effect) == 3):
            raise RecoveryBlocked("invalid recovery outbox effect: %r" % (effect,))
        method = effect[0]
        if method not in _ALLOWED_OUTBOX_METHODS:
            raise RecoveryBlocked("disallowed outbox method: %r" % (method,))


class RecoveryBlocked(Exception):
    pass


class TaskStore:
    """Transactional SQLite store for task DAG state and session/REF attempt bindings."""

    def __init__(self, task_dir, project=None, quintet_root=None, retry_limit=DEFAULT_LIMIT):
        self.task_dir = os.path.realpath(task_dir)
        os.makedirs(self.task_dir, mode=0o700, exist_ok=True)
        self.db_path = os.path.join(self.task_dir, "task.sqlite3")
        self.ledger_path = os.path.join(self.task_dir, "recovery.sqlite3")
        self.project = project
        self.quintet_root = quintet_root
        self.retry_limit = retry_limit
        self._write_db = None
        self._attempt_writes = ()
        self._recovery_status = None
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _write(self):
        if self._write_db is not None:
            yield self._write_db
            return
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._write_db = db
            try:
                yield db
            finally:
                self._write_db = None

    def _init_db(self):
        with closing(self._connect()) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(attempt_bindings)")}
            if "ledger_attempt" in columns and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_meta'"
            ).fetchone():
                return
        with self._write() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS task_meta ("
                "tid TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempt_bindings ("
                "scope TEXT NOT NULL, attempt INTEGER NOT NULL, "
                "session_id TEXT, role TEXT, stage TEXT, ref TEXT, base_sha TEXT, ledger_attempt INTEGER, "
                "status TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY (scope, attempt))"
            )
            if "ledger_attempt" not in [c[1] for c in db.execute("PRAGMA table_info(attempt_bindings)")]:
                db.execute("ALTER TABLE attempt_bindings ADD COLUMN ledger_attempt INTEGER")

    def save_task(self, tid, doc):
        _validate_outbox(doc.get("recovery_outbox"))
        now = events.now()
        payload = json.dumps(doc, sort_keys=True)
        with self._write() as db:
            for method, args, kwargs in self._attempt_writes:
                getattr(self, method)(*args, **kwargs)
            db.execute(
                "INSERT INTO task_meta (tid, data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tid) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                (tid, payload, now),
            )

    def load_task(self, tid):
        with self._read() as db:
            row = db.execute("SELECT data FROM task_meta WHERE tid = ?", (tid,)).fetchone()
        if row is None:
            raise ValueError("unknown task %r" % (tid,))
        return json.loads(row["data"])

    def record_attempt(self, scope, attempt, session_id, role, stage, ref, base_sha,
                       status="in_flight", detail=None, ledger_attempt=None):
        now = events.now()
        with self._write() as db:
            db.execute(
                "INSERT INTO attempt_bindings "
                "(scope, attempt, session_id, role, stage, ref, base_sha, ledger_attempt, status, detail, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope, attempt) DO UPDATE SET "
                "session_id=excluded.session_id, role=excluded.role, stage=excluded.stage, "
                "ref=excluded.ref, base_sha=excluded.base_sha, ledger_attempt=excluded.ledger_attempt, status=excluded.status, "
                "detail=excluded.detail, updated_at=excluded.updated_at",
                (scope, attempt, session_id, role, stage, ref, base_sha, ledger_attempt, status, detail, now, now),
            )

    def bind_native_session(self, scope, attempt, session_id):
        if session_id:
            with self._write() as db:
                db.execute("UPDATE attempt_bindings SET session_id = ? WHERE scope = ? AND attempt = ?",
                           (session_id, scope, attempt))

    def update_attempt(self, scope, attempt, status, ref=None, detail=None):
        now = events.now()
        with self._write() as db:
            if ref is not None:
                db.execute(
                    "UPDATE attempt_bindings SET status = ?, ref = ?, detail = ?, updated_at = ? "
                    "WHERE scope = ? AND attempt = ?",
                    (status, ref, detail, now, scope, attempt),
                )
            else:
                db.execute(
                    "UPDATE attempt_bindings SET status = ?, detail = ?, updated_at = ? "
                    "WHERE scope = ? AND attempt = ?",
                    (status, detail, now, scope, attempt),
                )

    def attempts(self, scope=None):
        with self._read() as db:
            if scope is None:
                rows = db.execute(
                    "SELECT * FROM attempt_bindings ORDER BY scope, attempt"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM attempt_bindings WHERE scope = ? ORDER BY attempt",
                    (scope,),
                ).fetchall()
        return [dict(r) for r in rows]

    @contextmanager
    def _read(self):
        if self._write_db is not None:
            yield self._write_db
        else:
            with closing(self._connect()) as db:
                yield db

    def in_flight_attempts(self):
        with self._read() as db:
            rows = db.execute(
                "SELECT * FROM attempt_bindings WHERE status = 'in_flight' ORDER BY scope, attempt"
            ).fetchall()
        return [dict(r) for r in rows]

    def next_binding_attempt(self, scope):
        with self._read() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(attempt), 0) AS m FROM attempt_bindings WHERE scope = ?",
                (scope,),
            ).fetchone()
        return int(row["m"]) + 1

    @contextmanager
    def publish(self, doc):
        """Persist a state transition and its ledger effects before applying them."""
        if doc.get("recovery_outbox"):
            self.flush_outbox(doc)
        outcome = Outcome(self.task_dir)
        yield outcome
        for effect in outcome.effects:
            if effect[0] not in _ALLOWED_OUTBOX_METHODS:
                raise RecoveryBlocked("disallowed outbox method: %r" % (effect[0],))
        ledger = [effect for effect in outcome.effects if effect[0] in _LEDGER_EFFECTS]
        if ledger:
            if doc.get("recovery_outbox"):
                self.flush_outbox(doc)
            doc["recovery_outbox"] = {"id": uuid.uuid4().hex, "effects": ledger}
        _validate_outbox(doc.get("recovery_outbox"))
        self._attempt_writes = [effect for effect in outcome.effects if effect[0] in _ATTEMPT_EFFECTS]
        try:
            self.save_task(doc["tid"], doc)
        finally:
            self._attempt_writes = ()
        self.flush_outbox(doc)

    def flush_outbox(self, doc):
        outbox = doc.get("recovery_outbox")
        if not outbox:
            return
        _validate_outbox(outbox)
        # Older outboxes may include attempt writes. Replay them together when present.
        legacy = any(method in (*_ATTEMPT_EFFECTS, "finish_recovery_pass") for method, _, _ in outbox["effects"])
        with self._write() if legacy else nullcontext():
            for index, (method, args, kwargs) in enumerate(outbox["effects"]):
                if method not in _ALLOWED_OUTBOX_METHODS:
                    raise RecoveryBlocked("disallowed outbox method: %r" % (method,))
                if method in _LEDGER_EFFECTS:
                    kwargs = dict(kwargs, operation="%s/%d" % (outbox["id"], index))
                getattr(self, method)(*args, **kwargs)
        # The next task save acknowledges the applied effects. A crash before
        # that save replays the same operation IDs from the durable outbox.
        del doc["recovery_outbox"]

    # ---- check-recovery.py lazy wrapper ----
    def _script(self):
        return gates.find_script("check-recovery.py", project=self.project, quintet_root=self.quintet_root)

    def _run_recovery(self, *args):
        argv = [sys.executable, "-B", self._script(), "--ledger", self.ledger_path]
        if args[0] != "status":
            argv.append("--all-scopes")
        argv.extend(args)
        self._recovery_status = None
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                           pass_fds=state.ADVANCE_FDS.get(), timeout=60)
        if r.returncode != 0:
            raise RecoveryBlocked(r.stderr.strip() or r.stdout.strip() or ("check-recovery failed rc=%d" % r.returncode))
        out = json.loads(r.stdout)
        if args[0] != "status" or len(args) == 1:
            self._recovery_status = dict(out, initialized=out.get("initialized", True))
        return out

    def recovery_status(self, scope=None, *, reuse=False):
        if not reuse or self._recovery_status is None:
            if os.path.isfile(self.ledger_path):
                self._run_recovery("status")
            else:
                self._recovery_status = {"limit": None, "stagnation_limit": STAGNATION_LIMIT,
                                         "scopes": {}, "initialized": False}
        out = self._recovery_status
        if scope is not None:
            if scope in out["scopes"]:
                return dict(out, scopes={scope: out["scopes"][scope]})
            return dict(out, scopes={})
        return out

    def _has_ledger_schema(self):
        if not os.path.isfile(self.ledger_path):
            return False
        with closing(sqlite3.connect(self.ledger_path)) as db:
            return db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None

    def ensure_ledger(self):
        if not self._has_ledger_schema():
            self._run_recovery("init", "--limit", str(self.retry_limit))

    def record_failure(self, scope, evidence, failures, check_set=None, assumption=False,
                       session_id=None, ref=None, base_sha=None, operation=None):
        """Lazily initialize ledger and record baseline / reopen / finish(fail) for `scope`."""
        flist = list(failures or ["unspecified_failure"])
        fargs = []
        for f in flist:
            fargs += ["--failure", f]
        if check_set:
            fargs += ["--check-set", check_set]
        if assumption:
            fargs.append("--assumption")

        ev_str = evidence
        if session_id or ref:
            ev_str = "%s (session=%s ref=%s)" % (evidence, session_id or "-", ref or "-")

        if operation:
            fargs += ["--operation", operation]
        return self._run_recovery("baseline", scope, "--record-observed", "--limit", str(self.retry_limit),
                                  "--evidence", ev_str, *fargs)

    def begin_recovery_attempt(self, scope, kind, evidence, session_id=None, role="felix",
                               stage="felix", ref=None, base_sha=None):
        """Reserve an attempt if the scope is under recovery; enforces retry limit and stagnation=2."""
        att = self.next_binding_attempt(scope)
        status = self.reserve_attempt(scope, att, kind, evidence, session_id, role, stage, ref, base_sha)
        return att, status

    def reserve_attempt(self, scope, attempt, kind, evidence, session_id, role, stage, ref, base_sha):
        """Replay a recorded dispatch intent, including a begin committed by an earlier process."""
        st = self.recovery_status()
        sc = st["scopes"].get(scope)
        previous = self.attempts(scope)
        row = next((row for row in previous if row["attempt"] == attempt), None)
        operation = "reserve/%s/%d" % (scope, attempt)
        if row is None:
            ledger_attempt = None
            if sc and sc["state"] != "complete":
                if sc["state"] == "ready":
                    ledger_attempt = sc["next_attempt"]
                elif sc["state"] == "in_flight" and stage == "vera":
                    if (previous and previous[-1]["stage"] == "felix"
                            and previous[-1]["status"] == "completed"
                            and previous[-1]["ledger_attempt"] == sc["pending_attempt"]):
                        ledger_attempt = sc["pending_attempt"]
                if ledger_attempt is None:
                    raise RecoveryBlocked("scope %s is in recovery state %s (%s); cannot begin retry"
                                          % (scope, sc["state"], sc["reason"]))
            self.record_attempt(scope, attempt, session_id, role, stage, ref, base_sha,
                                detail=evidence, ledger_attempt=ledger_attempt)
        else:
            if (row["stage"] != stage or row["role"] != role or row["session_id"] != session_id
                    or row["base_sha"] != base_sha or row["status"] != "in_flight"):
                raise RecoveryBlocked("attempt binding changed for %s/%d" % (scope, attempt))
            ledger_attempt = row["ledger_attempt"]
        if ledger_attempt is None:
            return st
        if sc and sc["state"] == "ready" and sc["next_attempt"] == ledger_attempt:
            return self._run_recovery("begin", scope, "--attempt", str(ledger_attempt), "--kind", kind,
                                      "--evidence", _operation_evidence(evidence, operation))
        if (sc and sc["state"] == "in_flight" and sc["pending_attempt"] == ledger_attempt
                and (_has_operation(sc, operation) or stage == "vera")):
            return st
        raise RecoveryBlocked("recovery reservation changed for %s/%d" % (scope, attempt))

    def finish_recovery_pass(self, scope, attempt, evidence, session_id=None, ref=None, operation=None):
        self.update_attempt(scope, attempt, "completed", ref=ref, detail=evidence)
        return self._finish_ledger_pass(scope, attempt, evidence, session_id, ref, operation)

    def _finish_ledger_pass(self, scope, attempt, evidence, session_id=None, ref=None, operation=None):
        row = next((row for row in self.attempts(scope) if row["attempt"] == attempt), None)
        if row and row["ledger_attempt"] is not None:
            ev_str = "%s (session=%s ref=%s)" % (evidence, session_id or "-", ref or "-")
            if operation:
                ev_str = _operation_evidence(ev_str, operation)
            return self._run_recovery("finish", scope, "--attempt", str(row["ledger_attempt"]),
                                      "--if-pending", "--result", "pass", "--evidence", ev_str)
        return self.recovery_status(reuse=True)

    def abandon_recovery_attempt(self, scope, evidence, attempt=None, operation=None):
        if attempt is None:
            sc = self.recovery_status()["scopes"].get(scope)
            if not sc or sc["pending_attempt"] is None or _has_operation(sc, operation):
                return
            attempt = sc["pending_attempt"]
        ev_str = _operation_evidence(evidence, operation) if operation else evidence
        self._run_recovery("finish", scope, "--attempt", str(attempt), "--if-pending",
                           "--result", "abandoned", "--evidence", ev_str)

    def record_strategy_change(self, scope, evidence, operation=None):
        self.ensure_ledger()
        if operation:
            sc = self.recovery_status()["scopes"].get(scope)
            if _has_operation(sc, operation):
                return self.recovery_status(reuse=True)
            evidence = _operation_evidence(evidence, operation)
        return self._run_recovery("strategy", scope, "--evidence", evidence)

    def record_replan(self, scope, evidence, operation=None):
        self.ensure_ledger()
        if operation:
            sc = self.recovery_status()["scopes"].get(scope)
            if _has_operation(sc, operation):
                return self.recovery_status(reuse=True)
            evidence = _operation_evidence(evidence, operation)
        return self._run_recovery("replan", scope, "--evidence", evidence)


def _operation_evidence(evidence, operation):
    return "%s [qrt-operation:%s]" % (evidence, operation)


def _has_operation(scope, operation):
    suffix = _operation_evidence("", operation)
    return bool(scope and operation and any(event.get("evidence", "").endswith(suffix) for event in scope["history"]))


class Outcome:
    def __init__(self, task_dir):
        self.task_dir = task_dir
        self.effects = []

    def _queue(self, method, args, kwargs):
        self.effects.append((method, args, kwargs))

    def record_failure(self, *args, **kwargs):
        self._queue("record_failure", args, kwargs)

    def update_attempt(self, *args, **kwargs):
        self._queue("update_attempt", args, kwargs)

    def finish_recovery_pass(self, scope, attempt, evidence, session_id=None, ref=None):
        self.update_attempt(scope, attempt, "completed", ref=ref, detail=evidence)
        self._queue("_finish_ledger_pass", (scope, attempt, evidence), {"session_id": session_id, "ref": ref})

    def abandon_recovery_attempt(self, *args, **kwargs):
        self._queue("abandon_recovery_attempt", args, kwargs)

    def bind_native_session(self, *args, **kwargs):
        self._queue("bind_native_session", args, kwargs)

    def record_strategy_change(self, scope, evidence):
        self._queue("record_strategy_change", (scope, evidence), {})

    def record_replan(self, scope, evidence):
        self._queue("record_replan", (scope, evidence), {})
