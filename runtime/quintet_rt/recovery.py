"""Transactional task SQLite store and lazy check-recovery.py wrapper (Python 3.8+ stdlib)."""
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys

from . import events, gates

DEFAULT_LIMIT = 8
STAGNATION_LIMIT = 2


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
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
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
        now = events.now()
        payload = json.dumps(doc, sort_keys=True)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO task_meta (tid, data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tid) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                (tid, payload, now),
            )

    def load_task(self, tid):
        with closing(self._connect()) as db:
            row = db.execute("SELECT data FROM task_meta WHERE tid = ?", (tid,)).fetchone()
        if row is None:
            raise ValueError("unknown task %r" % (tid,))
        return json.loads(row["data"])

    def record_attempt(self, scope, attempt, session_id, role, stage, ref, base_sha,
                       status="in_flight", detail=None, ledger_attempt=None):
        now = events.now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO attempt_bindings "
                "(scope, attempt, session_id, role, stage, ref, base_sha, ledger_attempt, status, detail, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope, attempt) DO UPDATE SET "
                "session_id=excluded.session_id, role=excluded.role, stage=excluded.stage, "
                "ref=excluded.ref, base_sha=excluded.base_sha, status=excluded.status, "
                "detail=excluded.detail, updated_at=excluded.updated_at",
                (scope, attempt, session_id, role, stage, ref, base_sha, ledger_attempt, status, detail, now, now),
            )

    def bind_native_session(self, scope, attempt, session_id):
        if session_id:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE attempt_bindings SET session_id = ? WHERE scope = ? AND attempt = ?",
                           (session_id, scope, attempt))

    def update_attempt(self, scope, attempt, status, ref=None, detail=None):
        now = events.now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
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
        with closing(self._connect()) as db:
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

    def in_flight_attempts(self):
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM attempt_bindings WHERE status = 'in_flight' ORDER BY scope, attempt"
            ).fetchall()
        return [dict(r) for r in rows]

    def next_binding_attempt(self, scope):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COALESCE(MAX(attempt), 0) AS m FROM attempt_bindings WHERE scope = ?",
                (scope,),
            ).fetchone()
        return int(row["m"]) + 1

    # ---- check-recovery.py lazy wrapper ----
    def _script(self):
        return gates.find_script("check-recovery.py", project=self.project, quintet_root=self.quintet_root)

    def _run_recovery(self, *args):
        argv = [sys.executable, "-B", self._script(), "--ledger", self.ledger_path] + list(args)
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if r.returncode != 0:
            raise RecoveryBlocked(r.stderr.strip() or r.stdout.strip() or ("check-recovery failed rc=%d" % r.returncode))
        return json.loads(r.stdout)

    def recovery_status(self, scope=None):
        if not os.path.isfile(self.ledger_path):
            return {"limit": None, "stagnation_limit": STAGNATION_LIMIT, "scopes": {}, "initialized": False}
        args = ["status"] + ([scope] if scope else [])
        try:
            out = self._run_recovery(*args)
            out["initialized"] = True
            return out
        except RecoveryBlocked:
            if scope is not None:
                # Scope not yet recorded in recovery ledger.
                full = self._run_recovery("status")
                full["initialized"] = True
                return full
            raise

    def ensure_ledger(self):
        if not os.path.isfile(self.ledger_path):
            self._run_recovery("init", "--limit", str(self.retry_limit))

    def record_failure(self, scope, evidence, failures, check_set=None, assumption=False,
                       session_id=None, ref=None, base_sha=None):
        """Lazily initialize ledger and record baseline / reopen / finish(fail) for `scope`."""
        self.ensure_ledger()
        st = self._run_recovery("status")
        sc = st["scopes"].get(scope)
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

        if sc is None:
            return self._run_recovery("baseline", scope, "--evidence", ev_str, *fargs)
        if sc["state"] == "complete":
            return self._run_recovery("reopen", scope, "--evidence", ev_str, *fargs)
        if sc["state"] == "in_flight":
            att = sc["pending_attempt"]
            return self._run_recovery("finish", scope, "--attempt", str(att), "--result", "fail",
                                      "--evidence", ev_str, *fargs)
        return st

    def begin_recovery_attempt(self, scope, kind, evidence, session_id=None, role="felix",
                               stage="felix", ref=None, base_sha=None):
        """Reserve an attempt if the scope is under recovery; enforces retry limit and stagnation=2."""
        st = self.recovery_status()
        sc = st["scopes"].get(scope)
        ledger_attempt = None
        begin = False
        if sc and sc["state"] != "complete":
            if sc["state"] == "ready":
                ledger_attempt = sc["next_attempt"]
                begin = True
            elif sc["state"] == "in_flight" and stage == "vera":
                # The independent re-review completes the retry started by Felix.
                ledger_attempt = sc["pending_attempt"]
            else:
                raise RecoveryBlocked("scope %s is in recovery state %s (%s); cannot begin retry"
                                      % (scope, sc["state"], sc["reason"]))
        att = self.next_binding_attempt(scope)
        self.record_attempt(scope, att, session_id, role, stage, ref, base_sha,
                            detail=evidence, ledger_attempt=ledger_attempt)
        if begin:
            st = self._run_recovery("begin", scope, "--attempt", str(ledger_attempt),
                                    "--kind", kind, "--evidence", evidence)
        return att, st

    def finish_recovery_pass(self, scope, attempt, evidence, session_id=None, ref=None):
        self.update_attempt(scope, attempt, "completed", ref=ref, detail=evidence)
        st = self.recovery_status()
        sc = st["scopes"].get(scope)
        if sc and sc["state"] == "in_flight":
            att = sc["pending_attempt"]
            ev_str = "%s (session=%s ref=%s)" % (evidence, session_id or "-", ref or "-")
            return self._run_recovery("finish", scope, "--attempt", str(att), "--result", "pass", "--evidence", ev_str)
        return st

    def abandon_recovery_attempt(self, scope, evidence):
        sc = self.recovery_status()["scopes"].get(scope)
        if sc and sc["state"] == "in_flight":
            self._run_recovery("finish", scope, "--attempt", str(sc["pending_attempt"]),
                               "--result", "abandoned", "--evidence", evidence,
                               "--failure", "interrupted_dispatch")

    def record_strategy_change(self, scope, evidence):
        self.ensure_ledger()
        return self._run_recovery("strategy", scope, "--evidence", evidence)

    def record_replan(self, scope, evidence):
        self.ensure_ledger()
        return self._run_recovery("replan", scope, "--evidence", evidence)
