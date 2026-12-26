"""Profile-local durable handoff for cron delivery through live gateway adapters.

A restart-safe cron worker executes outside the gateway cgroup.  It cannot own
relay/E2EE adapter objects, so it queues the final send here.  A gateway claims
each row at most once.  If that gateway dies after claiming, the outcome is
marked unknown and never retried: losing a delivery is safer than duplicating a
possibly-completed send.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Callable, Collection, Iterator, Optional, Union

from agent.deadline import poll_until
from agent.redact import redact_sensitive_text
from cron.executions import _owner_is_live, _process_start_time, touch_execution_progress
from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

logger = logging.getLogger(__name__)

DELIVERY_DB: Optional[Path] = None
_PROCESS_ID = uuid.uuid4().hex
_lock = threading.RLock()
_ACTIVE_DELIVERIES: set[str] = set()
_TERMINAL = ("delivered", "failed", "unknown", "suppressed")
MAX_TERMINAL_DELIVERIES = 1000
DEFAULT_DELIVERY_WAIT_TIMEOUT_SECONDS = 300.0
SCRIPT_REDELIVERY_SOURCE_KIND = "script_redelivery"
SCRIPT_REDELIVERY_EXPIRY_REASON = (
    "script_delivery_expired: pending delivery exceeded max age before platform became ready"
)
_DEFER_BASE_BACKOFF_SECONDS = 5.0
_DEFER_MAX_BACKOFF_SECONDS = 60.0


@dataclass(frozen=True)
class DeliveryDrainResult:
    """Typed drain send verdict distinguishing pre-send 'not_ready' from attempted delivery outcomes."""

    status: str  # "delivered" | "failed" | "not_ready"
    error: Optional[str] = None
    uncertain: bool = False
    retry_after_seconds: Optional[float] = None


def _parse_created_epoch(created_at: Any) -> Optional[float]:
    if not created_at or not isinstance(created_at, str):
        return None
    try:
        dt = datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _prune_terminal_unlocked(conn: sqlite3.Connection) -> None:
    """Redact terminal payloads and retain only bounded outcome metadata."""
    conn.execute(
        """UPDATE deliveries SET job_json='{}', content=''
           WHERE status IN ('delivered','failed','unknown','suppressed')
             AND (job_json != '{}' OR content != '')"""
    )
    keep = max(0, int(MAX_TERMINAL_DELIVERIES))
    terminal_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM deliveries "
            "WHERE status IN ('delivered','failed','unknown','suppressed')"
        ).fetchone()[0]
    )
    excess = terminal_count - keep
    if excess > 0:
        conn.execute(
            """INSERT OR IGNORE INTO delivery_tombstones
               (execution_id, terminal_status, finished_at)
               SELECT execution_id, status, finished_at FROM deliveries
               WHERE status IN ('delivered','failed','unknown','suppressed')
               ORDER BY julianday(finished_at), finished_at,
                        julianday(created_at), created_at, execution_id
               LIMIT ?""",
            (excess,),
        )
        conn.execute(
            """DELETE FROM deliveries WHERE execution_id IN (
                 SELECT execution_id FROM deliveries
                 WHERE status IN ('delivered','failed','unknown','suppressed')
                 ORDER BY julianday(finished_at), finished_at,
                          julianday(created_at), created_at, execution_id
                 LIMIT ?
               )""",
            (excess,),
        )


def queue_path(home: Optional[Path] = None) -> Path:
    """The queue file of ``home`` (the active home when None); a test override wins."""
    if DELIVERY_DB is not None:
        return DELIVERY_DB
    root = Path(home) if home is not None else get_hermes_home()
    return root.resolve() / "cron" / "deliveries.db"


def _path() -> Path:
    return queue_path()


def _initialize_schema(conn: sqlite3.Connection) -> None:
    from hermes_cli.sqlite_util import add_column_if_missing

    # SQLite cannot widen a CHECK in place. Preserve all old rows atomically,
    # including claimed sends, while admitting a distinct never-sent disposition.
    for table in ("deliveries", "delivery_tombstones"):
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if row and "'suppressed'" not in row[0]:
            conn.execute("SAVEPOINT notification_disposition")
            try:
                conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
                conn.execute(row[0].replace("'unknown'", "'unknown','suppressed'"))
                conn.execute(f"INSERT INTO {table} SELECT * FROM {table}_old")
                conn.execute(f"DROP TABLE {table}_old")
                conn.execute("RELEASE notification_disposition")
            except BaseException:
                conn.execute("ROLLBACK TO notification_disposition")
                conn.execute("RELEASE notification_disposition")
                raise

    conn.execute(
        """CREATE TABLE IF NOT EXISTS deliveries (
             execution_id TEXT PRIMARY KEY,
             job_json TEXT NOT NULL,
             content TEXT NOT NULL,
             for_failure INTEGER NOT NULL DEFAULT 0,
             status TEXT NOT NULL CHECK(status IN
               ('pending','delivering','delivered','failed','unknown','suppressed')),
             owner_process_id TEXT,
             owner_pid INTEGER,
             owner_started_at INTEGER,
             created_at TEXT NOT NULL,
             finished_at TEXT,
             error TEXT
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS delivery_tombstones (
             execution_id TEXT PRIMARY KEY,
             terminal_status TEXT NOT NULL CHECK(terminal_status IN
               ('delivered','failed','unknown','suppressed')),
             finished_at TEXT
           )"""
    )
    add_column_if_missing(
        conn, "deliveries", "for_failure",
        "for_failure INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "deliveries", "platform",
        "platform TEXT NOT NULL DEFAULT ''",
    )
    add_column_if_missing(
        conn, "deliveries", "not_before",
        "not_before REAL NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "deliveries", "defer_count",
        "defer_count INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "deliveries", "max_age_seconds",
        "max_age_seconds REAL DEFAULT NULL",
    )
    add_column_if_missing(
        conn, "deliveries", "source_kind",
        "source_kind TEXT NOT NULL DEFAULT 'ai_cron'",
    )
    add_column_if_missing(
        conn, "deliveries", "claim_token",
        "claim_token TEXT DEFAULT NULL",
    )


def _connect() -> sqlite3.Connection:
    # Late imports: a scheduler daemon that outlives an on-disk upgrade already has the OLD
    # ``hermes_cli.sqlite_util`` / ``cron.jobs`` cached, so new names must be resolved at call time,
    # not at import time (the guarantee cron/ledger.py used to carry, see e24c8499).
    from hermes_cli.sqlite_util import open_db

    path = _path()
    conn = open_db(path, db_label="cron/deliveries.db", synchronous_full=True, initialize=_initialize_schema)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return conn


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    # Pruning is done explicitly by the paths that create terminal
    # rows (_finish / recover_abandoned / _terminalize_wait_timeout);
    # read-only polls must not pay for a full-table UPDATE + COUNT.
    from hermes_cli.sqlite_util import transaction

    with _lock, transaction(_connect()) as conn:
        yield conn


def enqueue(
    execution_id: str,
    job: dict,
    content: str,
    *,
    for_failure: bool = False,
    platform: str = "",
    max_age_seconds: Optional[float] = None,
    source_kind: str = "ai_cron",
    not_before: float = 0.0,
) -> dict:
    """Persist one idempotent delivery request keyed to the real execution_id."""
    norm_platform = str(platform or "").strip().lower()
    norm_kind = str(source_kind or "ai_cron").strip() or "ai_cron"
    eff_max_age = float(max_age_seconds) if max_age_seconds is not None else None
    with _transaction() as conn:
        # Serialize the tombstone check and insert with retention in other
        # processes, which can move a terminal delivery into the tombstone table.
        conn.execute("BEGIN IMMEDIATE")
        tombstone = conn.execute(
            "SELECT terminal_status, finished_at FROM delivery_tombstones "
            "WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        if tombstone is not None:
            return {
                "execution_id": str(execution_id),
                "status": tombstone["terminal_status"],
                "finished_at": tombstone["finished_at"],
                "already_terminal": True,
            }
        conn.execute(
            """INSERT OR IGNORE INTO deliveries
               (execution_id, job_json, content, for_failure, status, created_at,
                platform, not_before, defer_count, max_age_seconds, source_kind)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, 0, ?, ?)""",
            (
                str(execution_id),
                json.dumps(job, ensure_ascii=False, sort_keys=True),
                str(content),
                int(bool(for_failure)),
                _hermes_now().isoformat(),
                norm_platform,
                float(not_before or 0.0),
                eff_max_age,
                norm_kind,
            ),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE execution_id=?", (str(execution_id),)
        ).fetchone()
    out = dict(row)
    out["already_terminal"] = out.get("status") in _TERMINAL
    return out


def get_status(execution_id: str) -> Optional[dict]:
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE execution_id=?", (str(execution_id),)
        ).fetchone()
        if row is not None:
            return dict(row)
        tombstone = conn.execute(
            "SELECT execution_id, terminal_status, finished_at "
            "FROM delivery_tombstones WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
    if tombstone is None:
        return None
    return {
        "execution_id": tombstone["execution_id"],
        "status": tombstone["terminal_status"],
        "finished_at": tombstone["finished_at"],
        "error": None,
    }


def expire_stale_script_deliveries(*, now_ts: Optional[float] = None) -> int:
    """Expire ONLY pending script-redelivery rows past max_age_seconds (even while platform is offline).

    AI cron rows (source_kind='ai_cron') are untouched so _terminalize_wait_timeout semantics stay intact.
    """
    now_epoch = time.time() if now_ts is None else float(now_ts)
    now_iso = _hermes_now().isoformat()
    expired: list[tuple[dict, str, bool]] = []
    with _transaction() as conn:
        rows = conn.execute(
            """SELECT execution_id, job_json, for_failure, created_at, max_age_seconds
               FROM deliveries
               WHERE status='pending'
                 AND source_kind=?
                 AND max_age_seconds IS NOT NULL""",
            (SCRIPT_REDELIVERY_SOURCE_KIND,),
        ).fetchall()
        for row in rows:
            created_epoch = _parse_created_epoch(row["created_at"])
            max_age = float(row["max_age_seconds"])
            if created_epoch is None or (now_epoch - created_epoch) <= max_age:
                continue
            cur = conn.execute(
                """UPDATE deliveries
                   SET status='failed', finished_at=?, error=?,
                       owner_process_id=NULL, owner_pid=NULL, owner_started_at=NULL, claim_token=NULL
                   WHERE execution_id=? AND status='pending'""",
                (now_iso, SCRIPT_REDELIVERY_EXPIRY_REASON, row["execution_id"]),
            )
            if cur.rowcount == 1:
                expired.append(
                    (json.loads(row["job_json"] or "{}"), row["execution_id"], bool(row["for_failure"]))
                )
        if expired:
            _prune_terminal_unlocked(conn)
    if expired:
        from cron.delivery_outcome import record_delivery_result, settle_quietly

        for job, exec_id, for_failure in expired:
            record_delivery_result(job, exec_id, SCRIPT_REDELIVERY_EXPIRY_REASON, for_failure=for_failure)
            settle_quietly(job.get("id"), exec_id)
    return len(expired)


def claim_next(
    *,
    execution_id: Optional[str] = None,
    now_ts: Optional[float] = None,
    ready_platforms: Optional[Collection[str]] = None,
    skip_execution_ids: Optional[Collection[str]] = None,
) -> Optional[dict]:
    """Atomically claim one eligible pending send without head-of-line stalling ready platforms."""
    pid = os.getpid()
    started = _process_start_time(pid)
    now_epoch = time.time() if now_ts is None else float(now_ts)
    claim_token = uuid.uuid4().hex
    clauses = ["status='pending'", "not_before <= ?"]
    params: list[Any] = [now_epoch]
    if execution_id is not None:
        clauses.append("execution_id=?")
        params.append(str(execution_id))
    if skip_execution_ids:
        skips = [str(s) for s in skip_execution_ids if s]
        if skips:
            placeholders = ",".join("?" for _ in skips)
            clauses.append(f"execution_id NOT IN ({placeholders})")
            params.extend(skips)
    if ready_platforms is not None:
        ready_norm = sorted({str(p).strip().lower() for p in ready_platforms if str(p).strip()})
        if ready_norm:
            placeholders = ",".join("?" for _ in ready_norm)
            clauses.append(
                f"(source_kind != ? OR platform = '' OR platform IN ({placeholders}))"
            )
            params.append(SCRIPT_REDELIVERY_SOURCE_KIND)
            params.extend(ready_norm)
        else:
            clauses.append("(source_kind != ? OR platform = '')")
            params.append(SCRIPT_REDELIVERY_SOURCE_KIND)
    where_sql = " AND ".join(clauses)
    with _transaction() as conn:
        # created_at carries a DST-varying offset: order by instant, not text.
        row = conn.execute(
            f"SELECT execution_id FROM deliveries WHERE {where_sql} "
            "ORDER BY julianday(created_at), created_at, execution_id LIMIT 1",
            tuple(params),
        ).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            """UPDATE deliveries SET status='delivering', owner_process_id=?,
               owner_pid=?, owner_started_at=?, claim_token=?
               WHERE execution_id=? AND status='pending' AND not_before <= ?""",
            (_PROCESS_ID, pid, started, claim_token, row["execution_id"], now_epoch),
        )
        if cur.rowcount != 1:
            return None
        claimed = conn.execute(
            "SELECT * FROM deliveries WHERE execution_id=?", (row["execution_id"],)
        ).fetchone()
        _ACTIVE_DELIVERIES.add(row["execution_id"])
    result = dict(claimed)
    result["job"] = json.loads(result.pop("job_json"))
    return result


def defer_claim(
    execution_id: str,
    claim_token: Optional[str],
    *,
    retry_after_seconds: Optional[float] = None,
    now_ts: Optional[float] = None,
) -> bool:
    """Atomically release a fenced pre-send claim back to pending with exponential not_before backoff.

    ONLY valid when zero transport I/O was attempted (typed DeliveryDrainResult(status='not_ready')).
    """
    now_epoch = time.time() if now_ts is None else float(now_ts)
    with _transaction() as conn:
        row = conn.execute(
            """SELECT defer_count FROM deliveries
               WHERE execution_id=? AND status='delivering'
                 AND owner_process_id=? AND owner_pid=?
                 AND (? IS NULL OR claim_token=?)""",
            (str(execution_id), _PROCESS_ID, os.getpid(), claim_token, claim_token),
        ).fetchone()
        if row is None:
            return False
        prior_defers = int(row["defer_count"] or 0)
        delay = (
            max(0.0, float(retry_after_seconds))
            if retry_after_seconds is not None
            else min(_DEFER_MAX_BACKOFF_SECONDS, _DEFER_BASE_BACKOFF_SECONDS * (2 ** min(prior_defers, 6)))
        )
        cur = conn.execute(
            """UPDATE deliveries
               SET status='pending',
                   not_before=?,
                   defer_count=?,
                   owner_process_id=NULL,
                   owner_pid=NULL,
                   owner_started_at=NULL,
                   claim_token=NULL
               WHERE execution_id=? AND status='delivering'
                 AND owner_process_id=? AND owner_pid=?
                 AND (? IS NULL OR claim_token=?)""",
            (
                now_epoch + delay,
                prior_defers + 1,
                str(execution_id),
                _PROCESS_ID,
                os.getpid(),
                claim_token,
                claim_token,
            ),
        )
    return cur.rowcount == 1


def _finish(
    execution_id: str,
    *,
    error: Optional[str],
    suppressed: bool = False,
    claim_token: Optional[str] = None,
) -> bool:
    status = "failed" if error else "suppressed" if suppressed else "delivered"
    safe_error = (
        redact_sensitive_text(str(error), force=True, redact_url_credentials=True)
        if error
        else None
    )
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE deliveries SET status=?, finished_at=?, error=?, claim_token=NULL
               WHERE execution_id=? AND status='delivering'
                 AND owner_process_id=? AND owner_pid=?
                 AND (? IS NULL OR claim_token=?)""",
            (
                status,
                _hermes_now().isoformat(),
                safe_error,
                execution_id,
                _PROCESS_ID,
                os.getpid(),
                claim_token,
                claim_token,
            ),
        )
        _prune_terminal_unlocked(conn)
    return cur.rowcount == 1


def recover_abandoned() -> int:
    """Fence dead delivery owners as unknown; never replay uncertain sends.

    The firer settled long ago against a ``queued`` row, so each fenced row's outcome is written
    back here (job ``delivery_failed`` + error, ledger ``failed``) instead of leaving the run at
    ``delivery_queued`` forever."""
    fenced: list[tuple[dict, str, str, bool]] = []
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT execution_id, job_json, for_failure, owner_process_id, owner_pid, owner_started_at "
            "FROM deliveries WHERE status='delivering'"
        ).fetchall()
        for row in rows:
            same_process = row["owner_process_id"] == _PROCESS_ID
            if same_process:
                with _lock:
                    if row["execution_id"] in _ACTIVE_DELIVERIES:
                        continue
            elif _owner_is_live(int(row["owner_pid"]), row["owner_started_at"]):
                continue
            error = (
                "Gateway finished delivery but could not persist its outcome; "
                "send was not retried."
                if same_process
                else "Gateway exited during delivery; send outcome is unknown and was not retried."
            )
            cur = conn.execute(
                """UPDATE deliveries SET status='unknown', finished_at=?, error=?
                   WHERE execution_id=? AND status='delivering'""",
                (
                    _hermes_now().isoformat(),
                    error,
                    row["execution_id"],
                ),
            )
            if cur.rowcount:
                # Retain routing until the failure notice is queued; pruning redacts job_json.
                fenced.append((json.loads(row["job_json"] or "{}"), row["execution_id"],
                               error, bool(row["for_failure"])))
        _prune_terminal_unlocked(conn)
    from cron.delivery_outcome import record_delivery_result, settle_quietly

    for job, execution_id, error, for_failure in fenced:
        record_delivery_result(job, execution_id, error, for_failure=for_failure, uncertain=True)
        settle_quietly(job.get("id"), execution_id)
    return len(fenced)


def drain(
    send: Callable[[dict, str, bool], Union[Optional[str], DeliveryDrainResult]],
    *,
    limit: int = 20,
    execution_id: Optional[str] = None,
    ready_platforms: Optional[Collection[str]] = None,
    now_fn: Optional[Callable[[], float]] = None,
) -> int:
    """Deliver eligible pending rows through *send* without head-of-line stalling unready platforms."""
    clock = now_fn or time.time
    recover_abandoned()
    expire_stale_script_deliveries(now_ts=clock())
    processed = 0
    skipped_ids: set[str] = set()
    max_scans = max(0, int(limit))
    scans = 0
    while processed < max_scans and scans < max(max_scans * 4, max_scans):
        scans += 1
        now_epoch = float(clock())
        row = claim_next(
            execution_id=execution_id,
            now_ts=now_epoch,
            ready_platforms=ready_platforms,
            skip_execution_ids=skipped_ids,
        )
        if row is None:
            break
        exec_id = row["execution_id"]
        claim_token = row.get("claim_token")
        with _lock:
            _ACTIVE_DELIVERIES.add(exec_id)
        try:
            # Recheck max_age_seconds at dispatch time for script_redelivery rows.
            max_age = row.get("max_age_seconds")
            if row.get("source_kind") == SCRIPT_REDELIVERY_SOURCE_KIND and max_age is not None:
                created_epoch = _parse_created_epoch(row.get("created_at"))
                if created_epoch is not None and (now_epoch - created_epoch) > float(max_age):
                    if _finish(exec_id, error=SCRIPT_REDELIVERY_EXPIRY_REASON, claim_token=claim_token):
                        from cron.delivery_outcome import record_delivery_result, settle_quietly

                        record_delivery_result(
                            row["job"], exec_id, SCRIPT_REDELIVERY_EXPIRY_REASON,
                            for_failure=bool(row["for_failure"]),
                        )
                        settle_quietly(row["job"].get("id"), exec_id)
                    processed += 1
                    continue
            uncertain = False
            try:
                verdict = send(
                    row["job"], row["content"], bool(row["for_failure"])
                )
            except BaseException as exc:
                verdict = f"{type(exc).__name__}: {exc}"
            if isinstance(verdict, DeliveryDrainResult) and verdict.status == "not_ready":
                defer_claim(
                    exec_id,
                    claim_token,
                    retry_after_seconds=verdict.retry_after_seconds,
                    now_ts=now_epoch,
                )
                skipped_ids.add(exec_id)
                continue
            if isinstance(verdict, DeliveryDrainResult):
                error = verdict.error
                uncertain = bool(verdict.uncertain)
            else:
                error = verdict
            if _finish(
                exec_id,
                error=error,
                suppressed=bool(row["job"].get("_notification_all_targets_suppressed")),
                claim_token=claim_token,
            ):
                from cron.delivery_outcome import record_delivery_result, settle_quietly

                if error or not row["job"].get("_notification_all_targets_suppressed"):
                    record_delivery_result(
                        row["job"],
                        exec_id,
                        error,
                        for_failure=bool(row["for_failure"]),
                        uncertain=uncertain,
                    )
                settle_quietly(row["job"].get("id"), exec_id)
            processed += 1
        finally:
            with _lock:
                _ACTIVE_DELIVERIES.discard(exec_id)
    return processed


def _terminalize_wait_timeout(execution_id: str) -> str:
    """Fence a delivery whose worker can no longer wait for confirmation.

    A row still ``pending`` was provably never attempted, so it is left queued
    for whichever gateway comes up next (a restart that includes an update can
    easily exceed the worker's wait budget).  That is a deferral, not a
    failure: report success so the job is not recorded ``delivery_failed`` for
    a message the drain will still send.  Only a row caught mid-send is
    uncertain and gets fenced ``unknown``.
    """
    now = _hermes_now().isoformat()
    uncertain_error = (
        "timed out while gateway delivery was in progress; outcome is unknown and "
        "was not retried"
    )
    with _transaction() as conn:
        row = conn.execute(
            "SELECT status FROM deliveries WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        if row is not None and row["status"] == "pending":
            logger.warning(
                "Cron delivery %s: no live gateway within the wait budget; "
                "left queued for the next gateway",
                execution_id,
            )
            return ""
        conn.execute(
            """UPDATE deliveries SET status='unknown', finished_at=?, error=?
               WHERE execution_id=? AND status='delivering'""",
            (now, uncertain_error, str(execution_id)),
        )
        row = conn.execute(
            "SELECT status, error FROM deliveries WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        _prune_terminal_unlocked(conn)
    if row is None:
        return "timed out waiting for live gateway delivery"
    if row["status"] in {"delivered", "suppressed"}:
        return ""
    return str(row["error"] or f"delivery {row['status']}")


def enqueue_worker_delivery(execution_id: str, job: dict, content: str, *, for_failure: bool,
                            target_count: int) -> Optional[str]:
    # Keep the queue pickup budget separate from sequential per-target attachment sends.
    from cron.scheduler_script import _media_send_timeout_for
    from gateway.platforms.base import BasePlatformAdapter

    media, _ = BasePlatformAdapter.extract_media(content)
    if not media:
        return enqueue_and_wait(execution_id, job, content, for_failure=for_failure)
    uploads = sum(_media_send_timeout_for(path) for path, _ in BasePlatformAdapter.filter_media_delivery_paths(media))
    return enqueue_and_wait(execution_id, job, content, for_failure=for_failure,
                            upload_timeout=target_count * uploads)


def enqueue_and_wait(
    execution_id: str,
    job: dict,
    content: str,
    *,
    for_failure: bool = False,
    timeout: Optional[float] = None,
    upload_timeout: float = 0.0,
) -> Optional[str]:
    """Queue delivery and wait for a gateway's terminal at-most-once outcome."""
    queued = enqueue(execution_id, job, content, for_failure=for_failure)
    if queued["status"] in _TERMINAL:
        return None if queued["status"] in {"delivered", "suppressed"} else str(
            queued.get("error") or f"delivery {queued['status']}"
        )
    wait_timeout = (
        DEFAULT_DELIVERY_WAIT_TIMEOUT_SECONDS if timeout is None else max(0.0, timeout)
    )
    next_stamp = 0.0

    def _terminal_row() -> Optional[dict]:
        nonlocal next_stamp
        row = get_status(execution_id)
        # Only the owning worker can stamp the execution. Keep it live during a bounded
        # multi-upload wait; the gateway's claim and the job heartbeat do not refresh it.
        if row and row["status"] == "delivering" and time.monotonic() >= next_stamp:
            next_stamp = time.monotonic() + 60
            try:
                touch_execution_progress(execution_id)
            except Exception:
                logger.debug("Cron delivery %s: progress stamp failed", execution_id, exc_info=True)
        return row if row and row["status"] in _TERMINAL else None

    row = poll_until(_terminal_row, wait_timeout, 1.0)
    if row is None and upload_timeout > 0:
        # An offline gateway still gets only the normal pickup window. A pending row
        # stays queued; never fence a claim racing this last read.
        current = get_status(execution_id)
        if current and current["status"] == "pending":
            return None
        row = poll_until(_terminal_row, upload_timeout, 1.0)
    if row is None:
        return _terminalize_wait_timeout(execution_id) or None
    return None if row["status"] in {"delivered", "suppressed"} else str(
        row.get("error") or f"delivery {row['status']}"
    )
