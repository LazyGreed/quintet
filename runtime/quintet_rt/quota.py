"""Host-wide V2 resource admission pool backed by flock + SQLite WAL (stdlib only).

All numeric limits follow ADR 0009 unlimited-by-zero semantics: 0 disables
enforcement on that dimension while still recording active slots for observability.
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import logging
import math
import os
import sqlite3
import time

logger = logging.getLogger(__name__)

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


def limits_from_config(cfg):
    """Build a QuotaLimits instance from a runtime config dict, limits dict, or QuotaLimits."""
    if isinstance(cfg, QuotaLimits):
        return cfg
    if cfg is None:
        return QuotaLimits()
    raw = cfg.get("limits") if isinstance(cfg, dict) and "limits" in cfg else cfg
    if not isinstance(raw, dict):
        return QuotaLimits()
    return QuotaLimits(**{k: raw.get(k, 0) for k in _LIMIT_FIELDS})


def has_active_limits(limits):
    """Return True if any admission dimension is non-zero (ADR 0009 unlimited-by-zero)."""
    if limits is None:
        return False
    return any(getattr(limits, f) > 0 for f in _LIMIT_FIELDS)


def _account_key(harness, account):
    if harness and account:
        return f"{harness}:{account}"
    return harness or account


def _read_cgroup_v2_dir(cgroup_self="/proc/self/cgroup", cgroup_root="/sys/fs/cgroup"):
    """Return the process's cgroup v2 directory path if mounted and readable, else None."""
    try:
        with open(cgroup_self, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("0::"):
                    rel = line[3:].strip().lstrip("/")
                    candidate = os.path.join(cgroup_root, rel) if rel else cgroup_root
                    if os.path.isdir(candidate):
                        return candidate
                    return None
    except OSError:
        return None
    return None


def _read_cgroup_int(cgroup_dir, filename):
    """Read a non-negative integer from a cgroup v2 control file, or None if 'max'/unreadable."""
    if not cgroup_dir:
        return None
    try:
        with open(os.path.join(cgroup_dir, filename), "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        if not raw or raw == "max":
            return None
        val = int(raw)
        return val if val >= 0 else None
    except (OSError, ValueError):
        return None


def _cgroup_hierarchy(cgroup_dir, cgroup_root="/sys/fs/cgroup"):
    """Yield cgroup_dir and its parent directories up to cgroup_root (inclusive)."""
    if not cgroup_dir:
        return
    root_real = os.path.realpath(cgroup_root)
    cur = os.path.realpath(cgroup_dir)
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        if cur != root_real and not cur.startswith(root_real + os.sep):
            break
        yield cur
        if cur == root_real:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent


def _read_cgroup_stat(cgroup_dir, filename):
    """Parse a cgroup v2 key-value stat file (e.g. memory.stat, cpu.stat) into {key: int}."""
    out = {}
    if not cgroup_dir:
        return out
    try:
        with open(os.path.join(cgroup_dir, filename), "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        out[parts[0]] = int(parts[1])
                    except ValueError:
                        continue
    except OSError:
        return {}
    return out


def _read_cgroup_cpu_quota(cgroup_dir, cgroup_root="/sys/fs/cgroup"):
    """Read effective cgroup v2 cpu.max across the hierarchy as CPU count, or None if unlimited."""
    best = None
    for d in _cgroup_hierarchy(cgroup_dir, cgroup_root):
        try:
            with open(os.path.join(d, "cpu.max"), "r", encoding="utf-8") as fh:
                parts = fh.read().strip().split()
            if len(parts) < 2 or parts[0] == "max":
                continue
            quota = int(parts[0])
            period = int(parts[1])
            if quota > 0 and period > 0:
                val = quota / float(period)
                best = val if best is None else min(best, val)
        except (OSError, ValueError):
            continue
    return best


def _read_cgroup_cpu_usage_usec(cgroup_dir):
    """Read cgroup v2 cpu.stat usage_usec (microseconds), or None if unavailable."""
    stat = _read_cgroup_stat(cgroup_dir, "cpu.stat")
    val = stat.get("usage_usec")
    return val if isinstance(val, int) and val >= 0 else None


def _find_cgroup_memory_limit(cgroup_dir, cgroup_root="/sys/fs/cgroup"):
    """Walk up cgroup v2 hierarchy to find the tightest finite memory.max limit in bytes, or None."""
    best = None
    for d in _cgroup_hierarchy(cgroup_dir, cgroup_root):
        val = _read_cgroup_int(d, "memory.max")
        if val is not None and val > 0:
            best = val if best is None else min(best, val)
    return best


def _read_proc_stat_totals(proc_stat="/proc/stat"):
    """Return (busy_jiffies, total_jiffies) from Linux /proc/stat aggregate cpu line, or None."""
    try:
        with open(proc_stat, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("cpu "):
                    fields = [int(tok) for tok in line.split()[1:]]
                    if len(fields) < 4:
                        return None
                    # user, nice, system, idle, [iowait, irq, softirq, steal]
                    core = fields[:8]
                    idle_all = core[3] + (core[4] if len(core) > 4 else 0)
                    total = sum(core)
                    busy = total - idle_all
                    return (busy, total)
    except (OSError, ValueError):
        return None
    return None


def read_cpu_usage_pct(
    proc_stat="/proc/stat",
    cgroup_self="/proc/self/cgroup",
    cgroup_root="/sys/fs/cgroup",
    prev_stat=None,
    loadavg_fn=None,
    cpu_count_fn=None,
    prev_cgroup_cpu=None,
    now_fn=None,
):
    """Estimate current CPU utilization percentage using cgroup v2 cpu.stat, /proc/stat delta, or host loadavg.

    Never mixes host loadavg with a cgroup CPU quota (unit mismatch); host loadavg is always
    normalized by host CPU count, while cgroup CPU caps are measured via cgroup v2 cpu.stat usage_usec.
    Returns a non-negative float percentage, or None when metrics cannot be read.
    """
    get_cpu_count = os.cpu_count if cpu_count_fn is None else cpu_count_fn
    try:
        raw_host_cpus = get_cpu_count()
    except Exception:
        raw_host_cpus = None
    host_cpus = float(raw_host_cpus) if (isinstance(raw_host_cpus, int) and raw_host_cpus > 0) else 1.0

    if prev_cgroup_cpu is not None:
        cgroup_dir = _read_cgroup_v2_dir(cgroup_self, cgroup_root)
        quota_cpus = _read_cgroup_cpu_quota(cgroup_dir, cgroup_root)
        if cgroup_dir and quota_cpus is not None and quota_cpus > 0:
            curr_usec = _read_cgroup_cpu_usage_usec(cgroup_dir)
            now = (time.monotonic if now_fn is None else now_fn)()
            prev_usec, prev_ts = prev_cgroup_cpu
            dt = now - prev_ts
            if curr_usec is not None and dt > 0:
                effective_cg_cpus = min(host_cpus, quota_cpus)
                used_cpus = max(0, curr_usec - prev_usec) / (dt * 1_000_000.0)
                return max(0.0, min(100.0, (used_cpus / effective_cg_cpus) * 100.0))

    if prev_stat is not None:
        curr = _read_proc_stat_totals(proc_stat)
        if curr is not None:
            total_delta = curr[1] - prev_stat[1]
            busy_delta = curr[0] - prev_stat[0]
            if total_delta > 0:
                return max(0.0, min(100.0, (busy_delta / float(total_delta)) * 100.0))

    get_loadavg = os.getloadavg if loadavg_fn is None else loadavg_fn
    try:
        load_1m = float(get_loadavg()[0])
    except (AttributeError, OSError, TypeError, ValueError, IndexError):
        return None
    if math.isnan(load_1m) or math.isinf(load_1m) or load_1m < 0:
        return None

    return max(0.0, (load_1m / host_cpus) * 100.0)


def read_memory_usage_mb(
    proc_meminfo="/proc/meminfo",
    cgroup_self="/proc/self/cgroup",
    cgroup_root="/sys/fs/cgroup",
):
    """Read current memory usage in MiB from cgroup v2 (when capped in hierarchy) or Linux /proc/meminfo.

    Subtracts reclaimable page cache (inactive_file / file from memory.stat) from cgroup memory.current
    when available. Returns a non-negative float in MiB, or None when metrics cannot be read.
    """
    cgroup_dir = _read_cgroup_v2_dir(cgroup_self, cgroup_root)
    cg_current = _read_cgroup_int(cgroup_dir, "memory.current")
    cg_max = _find_cgroup_memory_limit(cgroup_dir, cgroup_root)
    if cg_current is not None and cg_max is not None and cg_max > 0:
        mem_stat = _read_cgroup_stat(cgroup_dir, "memory.stat")
        reclaimable = mem_stat.get("inactive_file", mem_stat.get("file", 0))
        return max(0, cg_current - reclaimable) / (1024.0 * 1024.0)

    mem_kb = {}
    try:
        with open(proc_meminfo, "r", encoding="utf-8") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if not parts:
                    continue
                if key in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"):
                    mem_kb[key] = int(parts[0])
    except (OSError, ValueError):
        mem_kb = {}

    if "MemTotal" in mem_kb:
        total_kb = mem_kb["MemTotal"]
        if "MemAvailable" in mem_kb:
            used_kb = max(0, total_kb - mem_kb["MemAvailable"])
            return used_kb / 1024.0
        if "MemFree" in mem_kb:
            reclaimable = mem_kb["MemFree"] + mem_kb.get("Buffers", 0) + mem_kb.get("Cached", 0)
            used_kb = max(0, total_kb - reclaimable)
            return used_kb / 1024.0

    if cg_current is not None:
        mem_stat = _read_cgroup_stat(cgroup_dir, "memory.stat")
        reclaimable = mem_stat.get("inactive_file", mem_stat.get("file", 0))
        return max(0, cg_current - reclaimable) / (1024.0 * 1024.0)
    return None


def _coerce_metric(value):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if math.isnan(fval) or math.isinf(fval) or fval < 0:
        return None
    return fval


class GlobalResourcePool:
    """Flock-serialized SQLite WAL admission pool shared across V2 repositories."""

    def __init__(self, db_path=None, cpu_probe=None, memory_probe=None):
        if cpu_probe is not None and not callable(cpu_probe):
            raise ValueError(f"cpu_probe must be callable or None, got {type(cpu_probe).__name__}")
        if memory_probe is not None and not callable(memory_probe):
            raise ValueError(f"memory_probe must be callable or None, got {type(memory_probe).__name__}")
        raw = DEFAULT_DB_PATH if db_path is None else os.path.expanduser(os.fspath(db_path))
        self.db_path = os.path.abspath(raw)
        self.lock_path = self.db_path + ".lock"
        self._cpu_probe = cpu_probe
        self._memory_probe = memory_probe
        self._last_cpu_stat = None
        self._last_cgroup_cpu = None
        self._init_storage()

    def _sample_cpu_pct(self):
        if self._cpu_probe is not None:
            try:
                return _coerce_metric(self._cpu_probe())
            except (OSError, ValueError, TypeError, AttributeError):
                return None

        cgroup_dir = _read_cgroup_v2_dir()
        quota_cpus = _read_cgroup_cpu_quota(cgroup_dir)
        if cgroup_dir and quota_cpus is not None and quota_cpus > 0:
            curr_usec = _read_cgroup_cpu_usage_usec(cgroup_dir)
            if curr_usec is not None:
                now = time.monotonic()
                prev_cg = self._last_cgroup_cpu
                if prev_cg is None:
                    prev_cg = (curr_usec, now)
                    time.sleep(0.05)
                    curr_usec = _read_cgroup_cpu_usage_usec(cgroup_dir)
                    now = time.monotonic()
                if curr_usec is not None:
                    self._last_cgroup_cpu = (curr_usec, now)
                    pct = read_cpu_usage_pct(prev_cgroup_cpu=prev_cg, now_fn=lambda: now)
                    if pct is not None:
                        return _coerce_metric(pct)

        curr_stat = _read_proc_stat_totals()
        prev_stat = self._last_cpu_stat
        if prev_stat is None and curr_stat is not None:
            prev_stat = curr_stat
            time.sleep(0.05)
            curr_stat = _read_proc_stat_totals()
        if curr_stat is not None:
            self._last_cpu_stat = curr_stat
        if prev_stat is not None and curr_stat is not None:
            total_delta = curr_stat[1] - prev_stat[1]
            busy_delta = curr_stat[0] - prev_stat[0]
            if total_delta > 0:
                return max(0.0, min(100.0, (busy_delta / float(total_delta)) * 100.0))
        return _coerce_metric(read_cpu_usage_pct())

    def _sample_memory_mb(self):
        probe = read_memory_usage_mb if self._memory_probe is None else self._memory_probe
        try:
            return _coerce_metric(probe())
        except (OSError, ValueError, TypeError, AttributeError):
            return None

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

            probe_warnings = []
            if limits.cpu_cap_pct > 0:
                cpu_pct = self._sample_cpu_pct()
                if cpu_pct is None:
                    msg = "cpu_cap_pct=%d configured but CPU usage probe is unavailable" % limits.cpu_cap_pct
                    probe_warnings.append(msg)
                    logger.warning(msg)
                elif cpu_pct >= limits.cpu_cap_pct:
                    return {
                        "acquired": False,
                        "reason": "cpu_cap_pct",
                        "active": total_active,
                        "cpu_pct": round(cpu_pct, 2),
                        "elapsed_ns": time.perf_counter_ns() - t0,
                    }

            if limits.max_memory_mb > 0:
                memory_mb = self._sample_memory_mb()
                if memory_mb is None:
                    msg = "max_memory_mb=%d configured but memory usage probe is unavailable" % limits.max_memory_mb
                    probe_warnings.append(msg)
                    logger.warning(msg)
                elif memory_mb >= limits.max_memory_mb:
                    return {
                        "acquired": False,
                        "reason": "max_memory_mb",
                        "active": total_active,
                        "memory_mb": round(memory_mb, 2),
                        "elapsed_ns": time.perf_counter_ns() - t0,
                    }

            db.execute(
                "INSERT INTO active_slots (slot_id, project_id, harness, account, pid, acquired_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, project_id, harness, account, pid, now),
            )
            out = {
                "acquired": True,
                "reason": "ok",
                "active": total_active + 1,
                "elapsed_ns": time.perf_counter_ns() - t0,
            }
            if probe_warnings:
                out["probe_unavailable"] = True
                out["warnings"] = probe_warnings
            return out

    def update_pid(self, slot_id, pid):
        """Update the tracked PID for an active slot."""
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0):
            raise ValueError(f"pid must be a positive integer or None, got {pid!r}")
        with self._locked() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("UPDATE active_slots SET pid = ? WHERE slot_id = ?", (pid, slot_id))
            return cur.rowcount > 0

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
            now = time.time()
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
                    db.execute(
                        "INSERT INTO account_releases (harness, account, released_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(harness, account) DO UPDATE SET released_at = excluded.released_at",
                        (harness, account, now),
                    )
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
