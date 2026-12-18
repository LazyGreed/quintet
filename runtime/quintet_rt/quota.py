"""Host-wide V2 resource admission pool backed by flock + SQLite WAL (stdlib only).

All numeric limits follow ADR 0009 unlimited-by-zero semantics: 0 disables
enforcement on that dimension while still recording active slots for observability.
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import os
import sqlite3
import time

DEFAULT_DB_PATH = os.path.join(
    os.path.expanduser("~"), ".local", "state", "quintet", "global", "quota.sqlite3"
)

_LIMIT_FIELDS = (
    "max_workers",
    "max_per_project",
    "max_per_account",
    "cpu_cap_pct",
    "max_memory_mb",
    "cooldown_sec",
)


def _validate_nonneg_int(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


@dataclass(frozen=True)
class QuotaLimits:
    """Numeric admission limits where 0 means unlimited / disabled."""

    max_workers: int = 0
    max_per_project: int = 0
    max_per_account: int = 0
    cpu_cap_pct: int = 0
    max_memory_mb: int = 0
    cooldown_sec: int = 0

    def __post_init__(self):
        for field in _LIMIT_FIELDS:
            _validate_nonneg_int(field, getattr(self, field))


def _account_key(harness, account):
    if harness and account:
        return f"{harness}:{account}"
    return harness or account


class GlobalResourcePool:
    """Flock-serialized SQLite WAL admission pool shared across V2 repositories."""

    def __init__(self, db_path=None):
        raw = DEFAULT_DB_PATH if db_path is None else os.path.expanduser(os.fspath(db_path))
        self.db_path = os.path.abspath(raw)
        self.lock_path = self.db_path + ".lock"
        self._init_storage()

    def _init_storage(self):
        parent = os.path.dirname(self.db_path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        with self._locked() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS active_slots ("
                "slot_id TEXT PRIMARY KEY, "
                "project_id TEXT NOT NULL, "
                "harness TEXT NOT NULL, "
                "account TEXT NOT NULL, "
                "pid INTEGER, "
                "acquired_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_active_project ON active_slots (project_id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_active_account ON active_slots (harness, account)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS account_releases ("
                "harness TEXT NOT NULL, "
                "account TEXT NOT NULL, "
                "released_at REAL NOT NULL, "
                "PRIMARY KEY (harness, account))"
            )
        if os.path.exists(self.db_path):
            os.chmod(self.db_path, 0o600)

    @contextmanager
    def _locked(self):
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.chmod(self.lock_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with closing(sqlite3.connect(self.db_path, timeout=30.0)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("PRAGMA busy_timeout=5000")
                with db:
                    yield db
        finally:
            os.close(fd)

    def acquire(self, slot_id, project_id, harness="", account="", pid=None, limits=None):
        """Attempt to acquire an execution slot under the given QuotaLimits."""
        t0 = time.perf_counter_ns()
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise ValueError("slot_id must be a non-empty string")
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        if limits is None:
            limits = QuotaLimits()
        elif not isinstance(limits, QuotaLimits):
            raise ValueError(f"limits must be a QuotaLimits instance, got {type(limits).__name__}")
        harness = "" if harness is None else str(harness)
        account = "" if account is None else str(account)
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0):
            raise ValueError(f"pid must be a positive integer or None, got {pid!r}")

        with self._locked() as db:
            db.execute("BEGIN IMMEDIATE")
            (total_active,) = db.execute("SELECT COUNT(*) FROM active_slots").fetchone()

            if db.execute("SELECT 1 FROM active_slots WHERE slot_id = ?", (slot_id,)).fetchone():
                return {
                    "acquired": False,
                    "reason": "slot_already_active",
                    "active": total_active,
                    "elapsed_ns": time.perf_counter_ns() - t0,
                }

            if limits.max_workers > 0 and total_active >= limits.max_workers:
                return {
                    "acquired": False,
                    "reason": "max_workers",
                    "active": total_active,
                    "elapsed_ns": time.perf_counter_ns() - t0,
                }

            if limits.max_per_project > 0:
                (project_active,) = db.execute(
                    "SELECT COUNT(*) FROM active_slots WHERE project_id = ?", (project_id,)
                ).fetchone()
                if project_active >= limits.max_per_project:
                    return {
                        "acquired": False,
                        "reason": "max_per_project",
                        "active": total_active,
                        "elapsed_ns": time.perf_counter_ns() - t0,
                    }

            if limits.max_per_account > 0:
                (account_active,) = db.execute(
                    "SELECT COUNT(*) FROM active_slots WHERE harness = ? AND account = ?",
                    (harness, account),
                ).fetchone()
                if account_active >= limits.max_per_account:
                    return {
                        "acquired": False,
                        "reason": "max_per_account",
                        "active": total_active,
                        "elapsed_ns": time.perf_counter_ns() - t0,
                    }

            now = time.time()
            if limits.cooldown_sec > 0:
                row = db.execute(
                    "SELECT released_at FROM account_releases WHERE harness = ? AND account = ?",
                    (harness, account),
                ).fetchone()
                if row is not None and (now - row[0]) < limits.cooldown_sec:
                    return {
                        "acquired": False,
                        "reason": "cooldown_sec",
                        "active": total_active,
                        "elapsed_ns": time.perf_counter_ns() - t0,
                    }

            db.execute(
                "INSERT INTO active_slots (slot_id, project_id, harness, account, pid, acquired_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, project_id, harness, account, pid, now),
            )
            return {
                "acquired": True,
                "reason": "ok",
                "active": total_active + 1,
                "elapsed_ns": time.perf_counter_ns() - t0,
            }

    def release(self, slot_id):
        """Release an active slot and record its account release timestamp."""
        with self._locked() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT harness, account FROM active_slots WHERE slot_id = ?", (slot_id,)
            ).fetchone()
            if row is None:
                return False
            harness, account = row
            db.execute("DELETE FROM active_slots WHERE slot_id = ?", (slot_id,))
            db.execute(
                "INSERT INTO account_releases (harness, account, released_at) VALUES (?, ?, ?) "
                "ON CONFLICT(harness, account) DO UPDATE SET released_at = excluded.released_at",
                (harness, account, time.time()),
            )
            return True

    def reclaim_stale(self, alive_fn):
        """Remove active slots where alive_fn(slot) returns False; return reclaimed slot IDs."""
        with self._locked() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT slot_id, project_id, harness, account, pid, acquired_at "
                "FROM active_slots ORDER BY acquired_at, slot_id"
            ).fetchall()
            reclaimed = []
            for slot_id, project_id, harness, account, pid, acquired_at in rows:
                slot = {
                    "slot_id": slot_id,
                    "project_id": project_id,
                    "harness": harness,
                    "account": account,
                    "pid": pid,
                    "acquired_at": acquired_at,
                }
                if not alive_fn(slot):
                    db.execute("DELETE FROM active_slots WHERE slot_id = ?", (slot_id,))
                    reclaimed.append(slot_id)
            return reclaimed

    def status(self):
        """Return active slots plus per-project and per-account counts."""
        with self._locked() as db:
            rows = db.execute(
                "SELECT slot_id, project_id, harness, account, pid, acquired_at "
                "FROM active_slots ORDER BY acquired_at, slot_id"
            ).fetchall()
        slots = []
        by_project = {}
        by_account = {}
        for slot_id, project_id, harness, account, pid, acquired_at in rows:
            slots.append(
                {
                    "slot_id": slot_id,
                    "project_id": project_id,
                    "harness": harness,
                    "account": account,
                    "pid": pid,
                    "acquired_at": acquired_at,
                }
            )
            by_project[project_id] = by_project.get(project_id, 0) + 1
            key = _account_key(harness, account)
            by_account[key] = by_account.get(key, 0) + 1
        return {
            "active": len(slots),
            "slots": slots,
            "by_project": by_project,
            "by_account": by_account,
        }
