"""Definition reuse for dashboard cron reads. Live state is never memoized.

Every dashboard read of the run ledger goes through ``open_execution_ledger``.
"""
from collections import OrderedDict
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Lock, RLock

from fastapi import HTTPException

from hermes_cli.read_plane_mode import is_read_plane_only
from hermes_cli.sqlite_safe_read import LiveConnectionError, connect_tracked, offline_file_access
from sqlite_support import read_only_db_uri
from utils import mtime_is_racy


logger = logging.getLogger(__name__)
_definitions: OrderedDict[tuple, tuple[tuple, bytes]] = OrderedDict()
_lock = Lock()
_ledgers: OrderedDict[tuple, tuple[tuple, bytes]] = OrderedDict()
_MAX_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_LEDGER_COPY_BYTES = 8 * 1024 * 1024  # a full ledger (1,000 finished runs) is under 1 MB
_READER_BUSY_TIMEOUT_S = 0.25
# The read plane opens one ledger at a time: its raw copy may not overlap another connection to the same
# file. Reentrant, so a nested read is refused by ``offline_file_access`` instead of deadlocking.
_reader_lock = RLock()


class ExecutionLedgerUnavailable(HTTPException):
    """The run ledger could not be read with certainty, which is never the same as "no runs" or "idle".

    A 503: on the read plane nginx hands the request to the gateway, which owns the ledger.
    """

    def __init__(self, reason: str):
        super().__init__(status_code=503, detail="Cron run history is temporarily unavailable")
        self.reason = reason


def _ledger_path() -> Path:
    from cron import executions
    from hermes_constants import get_hermes_home
    return (executions.EXECUTIONS_FILE or get_hermes_home().resolve() / "cron" / "executions.db").resolve()


def _sidecars(path: Path) -> tuple[bool, bool]:
    return os.path.lexists(f"{path}-wal"), os.path.lexists(f"{path}-shm")


def _connect_reader(path: Path, timeout: float) -> sqlite3.Connection:
    conn = connect_tracked(read_only_db_uri(path), uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def _closed_wal_copy(path: Path) -> bytes | None:
    """The whole ledger if it is a closed WAL database, or None if it uses a rollback journal.

    SQLite cannot open a closed WAL database without creating sidecars, and ``immutable=1`` would miss a
    writer that arrives. So the file is copied, and the copy counts only if nobody can have written
    meanwhile: no sidecar before or after, the same file, size and modification time, and that time old
    enough that a second write in the same clock tick could not hide behind it.
    """
    with offline_file_access(path, what="copy"), open(path, "rb") as handle:
        before = os.fstat(handle.fileno())
        header = handle.read(100)
        if len(header) < 100 or not header.startswith(b"SQLite format 3\0"):
            raise ExecutionLedgerUnavailable("not a complete SQLite file")
        journal = tuple(header[18:20])
        if journal == (1, 1):
            return None
        if journal != (2, 2):
            raise ExecutionLedgerUnavailable("unknown journal format")
        if before.st_size > _MAX_LEDGER_COPY_BYTES:
            raise ExecutionLedgerUnavailable("too large to copy")
        if mtime_is_racy(before.st_mtime_ns):
            raise ExecutionLedgerUnavailable("written moments ago")
        raw = header + handle.read(_MAX_LEDGER_COPY_BYTES)
        after = path.stat()
        same_file = all(getattr(before, field) == getattr(after, field)
                        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns"))
        if not same_file or len(raw) != before.st_size or any(_sidecars(path)):
            raise ExecutionLedgerUnavailable("written during the copy")
        return raw


@contextmanager
def _readable_file(path: Path):
    """The file a read-plane read may open: the ledger itself, or a private copy of a closed WAL one."""
    sidecars = _sidecars(path)
    if any(sidecars) and not all(sidecars):
        raise ExecutionLedgerUnavailable("incomplete WAL sidecars")
    raw = None if all(sidecars) else _closed_wal_copy(path)
    if raw is None:
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="hermes-cron-ledger-") as private:
        copy = Path(private) / "executions.db"
        copy.write_bytes(raw)
        yield copy


@contextmanager
def _read_plane_connection(path: Path):
    """A read that writes nothing beside the ledger and refuses every state it cannot vouch for."""
    with (_reader_lock, _readable_file(path) as readable,
          closing(_connect_reader(readable, _READER_BUSY_TIMEOUT_S)) as conn):
        conn.execute("BEGIN")  # the owner check and the caller's queries see the same moment
        # Without a process start time, whether the owner is alive depends on the caller's own PID.
        # Only the gateway can answer that.
        if conn.execute("SELECT 1 FROM executions WHERE status IN ('claimed','running') "
                        "AND process_started_at IS NULL LIMIT 1").fetchone():
            raise ExecutionLedgerUnavailable("unverifiable run owner")
        yield conn


@contextmanager
def open_execution_ledger():
    """The current profile's run ledger as a read-only connection, or None when no run was ever recorded.

    Any doubt or error raises ``ExecutionLedgerUnavailable``. The gateway reads through SQLite's own
    locking: it holds writer connections to this file, which a raw copy would silently unlock.
    """
    from cron import executions
    path = _ledger_path()
    try:
        try:
            path.stat()
        except FileNotFoundError:
            yield None
            return
        if is_read_plane_only():
            with _read_plane_connection(path) as conn:
                yield conn
        else:
            with closing(_connect_reader(path, executions.LEDGER_BUSY_TIMEOUT_MS / 1000)) as conn:
                yield conn
    except ExecutionLedgerUnavailable as exc:
        logger.debug("Cron run ledger not served: %s", exc.reason)
        raise
    except (OSError, sqlite3.Error, LiveConnectionError) as exc:
        logger.warning("Cron run ledger could not be read: %s", exc)
        raise ExecutionLedgerUnavailable(type(exc).__name__) from exc


def ledger_stamp(path: Path) -> tuple:
    """Cache identity of a ledger: its own stamp, its WAL's, and whether the shared-memory file exists."""
    return _stamp(path), _stamp(Path(f"{path}-wal")), os.path.lexists(f"{path}-shm")


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (None,)
    except OSError:
        return None
    if mtime_is_racy(stat.st_mtime_ns):
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _retain(cache, key, stamp, raw):
    if stamp is not None and all(part is not None for part in stamp) and len(raw) <= _MAX_BYTES:
        with _lock:
            cache[key] = stamp, raw
            cache.move_to_end(key)
            while len(cache) > 32 or sum(len(entry[1]) for entry in cache.values()) > _MAX_TOTAL_BYTES:
                cache.popitem(last=False)


def execution_snapshot(ids):
    from cron import executions
    clean = list(dict.fromkeys(str(job_id) for job_id in ids if job_id))
    if not clean:
        return {}, []
    path = _ledger_path()
    key = str(path), tuple(clean)
    before = ledger_stamp(path)
    with _lock:
        saved = _ledgers.get(key)
        raw = saved[1] if saved is not None and saved[0] == before else None
    if raw is None:
        marks = ",".join("?" for _ in clean)
        with open_execution_ledger() as conn:
            if conn is None:
                latest, rows = {}, []
            else:
                latest = executions.latest_executions(clean, conn=conn)
                try:
                    rows = [dict(row) for row in conn.execute(
                        f"SELECT * FROM executions WHERE job_id IN ({marks}) AND status IN ('claimed','running') "
                        "ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC", clean).fetchall()]
                except sqlite3.OperationalError as exc:
                    if "no such table" in str(exc).lower():
                        rows = []
                    else:
                        raise
        if before == ledger_stamp(path):
            _retain(_ledgers, key, before, json.dumps((latest, rows)).encode())
    else:
        latest, rows = json.loads(raw)
    return latest, rows


def _execution_observation(ids):
    from cron import executions
    latest, rows = execution_snapshot(ids)
    live = {}
    for row in rows:
        if row["job_id"] not in live and executions._row_owner_live(row):
            live[row["job_id"]] = row
    return latest, live


def list_dashboard_jobs(store, include_disabled, with_executions=True):
    """Reuse normalized definitions, refreshing ledger state and liveness separately.

    Raises ``ExecutionLedgerUnavailable`` when the runs cannot be read. ``with_executions=False`` leaves
    them out, for callers that only look a job up and must work whatever state the ledger is in.
    """
    path = store._current_cron_store().jobs_file
    key = str(path.resolve()), bool(include_disabled)
    before = _stamp(path)
    with _lock:
        cached = _definitions.get(key)
        raw = cached[1] if before is not None and cached is not None and cached[0] == before else None
        if raw is not None:
            _definitions.move_to_end(key)
    if raw is not None:
        jobs = json.loads(raw)
    else:
        jobs = [store._normalize_job_record(job) for job in store.load_jobs()]
        if not include_disabled:
            jobs = [job for job in jobs if job.get("enabled", True)]
        definitions = [{**job, "latest_execution": None, "live_execution": None} for job in jobs]
        raw = json.dumps(definitions, ensure_ascii=False, separators=(",", ":")).encode()
        if before is not None and before == _stamp(path):
            _retain(_definitions, key, before, raw)
    latest, live = _execution_observation([job.get("id", "") for job in jobs]) if with_executions else ({}, {})
    for job in jobs:
        job["latest_execution"] = latest.get(job.get("id", ""))
        job["live_execution"] = live.get(job.get("id", ""))
    return jobs
