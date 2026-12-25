"""Activity heartbeat coalescer for ``sessions.py``: one flusher per ``state.db``.

A touch whose labels differ from the session's last written ones commits at once, so a viewer never sees
a late label. A pure heartbeat (same labels, newer clock) only marks its session dirty; one timer per
:class:`StoreHolder` (one holder per database file and process) writes every dirty session in one
transaction, each under its own savepoint. The timer exists only while something is dirty.

Clearing or ending a session bumps its generation and drains an in-flight flush first, and the flush
checks the generation again inside its transaction, so a queued heartbeat never revives a finished session.
"""

from dataclasses import dataclass
import logging
import math
import sqlite3
import threading
import time
import weakref
from typing import Any, Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.errors import classify_persistence_error
from session_rules.activity import ActivityProvenance

logger = logging.getLogger("hermes_state")

_FALLBACK_ACTIVITY_LOCK = threading.Lock()


@dataclass
class _ActivityCoalesceEntry:
    generation: int = 0
    last_shape: Optional[tuple] = None
    pending_ts: Optional[float] = None
    pending_payload: Optional[dict[str, Any]] = None
    flushing: bool = False
    prune_after_flush: bool = False


@dataclass(frozen=True)
class _DirtyTouch:
    session_id: str
    state: _ActivityCoalesceEntry
    generation: int
    payload: dict[str, Any]


def _activity_coalesce_state(holder) -> tuple[threading.Condition, dict[str, _ActivityCoalesceEntry]]:
    cond = getattr(holder, "_activity_coalesce_cond", None)
    entries = getattr(holder, "_activity_coalesce_entries", None)
    if cond is not None and entries is not None:
        return cond, entries
    with _FALLBACK_ACTIVITY_LOCK:
        cond = getattr(holder, "_activity_coalesce_cond", None)
        entries = getattr(holder, "_activity_coalesce_entries", None)
        if cond is None or entries is None:
            cond = threading.Condition(threading.Lock())
            entries = {}
            holder._activity_coalesce_cond = cond
            holder._activity_coalesce_entries = entries
            holder._activity_flush_timer = None
            holder._activity_coalesce_closed = False
        return cond, entries


def _reset_coalesced_entry(state: _ActivityCoalesceEntry, *, prune: bool = False) -> Optional[float]:
    pending_ts = state.pending_ts
    state.pending_ts = state.pending_payload = state.last_shape = None
    state.generation += 1
    if prune:
        state.prune_after_flush = True
    return pending_ts


def _arm_flusher(holder: StoreHolder, interval_s: float) -> Optional[threading.Timer]:
    """Register the database's flush timer unless one is already waiting. Caller holds the condition.
    Caller must start the returned timer outside the condition via :func:`_start_flusher`."""
    if holder._activity_flush_timer is not None or holder._activity_coalesce_closed:
        return None
    timer = threading.Timer(interval_s, _flush_dirty_touches, args=(weakref.ref(holder), interval_s))
    timer.name, timer.daemon = "activity-heartbeat-flush", True
    holder._activity_flush_timer = timer
    return timer


def _start_flusher(holder: StoreHolder, cond: threading.Condition, timer: Optional[threading.Timer]) -> None:
    """Start *timer* outside *cond*, clearing the slot if spawning the thread fails."""
    if timer is None or timer.finished.is_set():
        return
    try:
        timer.start()
    except BaseException:
        with cond:
            if holder._activity_flush_timer is timer:
                holder._activity_flush_timer = None
        raise


def _disarm_flusher_if_clean(holder, entries: dict[str, _ActivityCoalesceEntry]) -> None:
    """Cancel the flush timer once no session is dirty. Caller holds the condition."""
    timer = holder._activity_flush_timer
    if timer is not None and all(state.pending_payload is None for state in entries.values()):
        timer.cancel()
        holder._activity_flush_timer = None


def _cancel_coalesced_activity_nonblocking(
    holder, session_id: Optional[str], *, prune: bool = False,
) -> Optional[float]:
    """Drop the queued touch and invalidate its generation without waiting (safe inside holder._lock)."""
    if not session_id:
        return None
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        state = entries.get(session_id)
        if state is None:
            return None
        pending_ts = _reset_coalesced_entry(state, prune=prune)
        _disarm_flusher_if_clean(holder, entries)
        if prune and not state.flushing:
            entries.pop(session_id, None)
        return pending_ts


def _cancel_and_drain_coalesced_activity(
    holder, session_id: Optional[str], *, prune: bool = False,
) -> Optional[float]:
    """Drop the queued touch and wait for an in-flight flush before clearing/ending a session."""
    if not session_id:
        return None
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        state = entries.get(session_id)
        if state is None:
            return None
        pending_ts = _reset_coalesced_entry(state, prune=prune)
        _disarm_flusher_if_clean(holder, entries)
        deadline = time.monotonic() + 5.0
        while state.flushing and (remaining := deadline - time.monotonic()) > 0:
            cond.wait(timeout=remaining)
        if prune and not state.flushing and entries.get(session_id) is state and state.pending_payload is None:
            entries.pop(session_id, None)
        return pending_ts


def _close_activity_coalescer(holder) -> None:
    """Cancel the flush timer and drain an in-flight flush when closing a StoreHolder."""
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        holder._activity_coalesce_closed = True
        for state in entries.values():
            _reset_coalesced_entry(state, prune=True)
        _disarm_flusher_if_clean(holder, entries)
        deadline = time.monotonic() + 5.0
        while any(s.flushing for s in entries.values()) and (remaining := deadline - time.monotonic()) > 0:
            cond.wait(timeout=remaining)
        entries.clear()


def _take_dirty_touches(entries: dict[str, _ActivityCoalesceEntry]) -> list[_DirtyTouch]:
    """Move every dirty session into one batch. Caller holds the condition."""
    batch = []
    for session_id, state in entries.items():
        # A session still in an overlapping flush keeps its newer touch for the next one.
        if state.pending_payload is None or state.flushing:
            continue
        batch.append(_DirtyTouch(session_id, state, state.generation, state.pending_payload))
        state.pending_payload = state.pending_ts = None
        state.flushing = True
    return batch


def _spoils_transaction(conn: sqlite3.Connection, exc: Exception) -> bool:
    """Whether *exc* concerns the whole database, not one row: SQLite already rolled the transaction back,
    or the holder must see it to retry (lock), repair (FTS index) or quarantine (corruption, disk)."""
    return not conn.in_transaction or (
        isinstance(exc, sqlite3.Error)
        and classify_persistence_error(exc) in {"locked", "disk", "corrupt", "fts_index", "replaced", "deleted_wal"}
    )


def _write_dirty_touches(holder: StoreHolder, conn: sqlite3.Connection, batch: list[_DirtyTouch]) -> None:
    """Write *batch* on the open transaction, one savepoint per session: a row that fails loses only itself."""
    from ...workers._lifecycle import worker_activity

    cond, _entries = _activity_coalesce_state(holder)
    with cond:
        if holder._activity_coalesce_closed:
            return
        valid = [touch for touch in batch if touch.state.generation == touch.generation]
    for touch in valid:
        conn.execute("SAVEPOINT activity_touch")
        try:
            # Compression and other processes end a row without passing this process's coalescer.
            if conn.execute("SELECT 1 FROM sessions WHERE id=? AND ended_at IS NULL", (touch.session_id,)).fetchone():
                worker_activity(holder, conn, touch.session_id, touch.payload)
        except Exception as exc:  # health: allow BLE001 -- one session's failure must not lose the other heartbeats
            if _spoils_transaction(conn, exc):
                raise
            conn.execute("ROLLBACK TO activity_touch")
            logger.debug("Activity heartbeat skipped for %s", touch.session_id, exc_info=True)
        conn.execute("RELEASE activity_touch")


def _flush_dirty_touches(holder_ref: "weakref.ref[StoreHolder]", interval_s: float) -> None:
    """The timer's body: write every dirty session in one transaction."""
    holder = holder_ref()
    if holder is None:
        return
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        # A cancelled timer that had already fired must not drop its successor's registration.
        if holder._activity_flush_timer is not threading.current_thread():
            return
        holder._activity_flush_timer = None
        batch = _take_dirty_touches(entries)
    next_timer: Optional[threading.Timer] = None
    try:
        if batch:
            holder._execute_write(
                lambda conn: _write_dirty_touches(holder, conn, batch), patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)
    except Exception:  # health: allow BLE001 -- a heartbeat is observation-only; the next one writes again
        logger.debug("Activity heartbeat flush of %d sessions failed", len(batch), exc_info=True)
    finally:
        with cond:
            for touch in batch:
                state = touch.state
                state.flushing = False
                if (state.prune_after_flush and state.pending_payload is None
                        and entries.get(touch.session_id) is state):
                    entries.pop(touch.session_id)
            if any(state.pending_payload is not None for state in entries.values()):
                next_timer = _arm_flusher(holder, interval_s)
            cond.notify_all()
        _start_flusher(holder, cond, next_timer)


def _valid_coalesce_args(
    ts: Optional[float], description: Optional[str], provenance: Optional[ActivityProvenance | str],
    step_kind, step_tool,
) -> Optional[tuple[float, tuple]]:
    from agent.session_activity import validate_step

    if ts is not None and (type(ts) not in (float, int) or not math.isfinite(ts)):
        return None
    if description is not None and not isinstance(description, str):
        return None
    if provenance is not None and not isinstance(provenance, (str, ActivityProvenance)):
        return None
    try:
        kind, tool = validate_step(step_kind, step_tool)
    except (ValueError, TypeError):
        return None
    when = time.time() if ts is None else float(ts)
    prov_key = provenance.value if isinstance(provenance, ActivityProvenance) else provenance
    return when, (description, prov_key, kind, tool)


def _queue_heartbeat(
    holder: StoreHolder, state: _ActivityCoalesceEntry, payload: dict[str, Any], when: float, interval_s: float,
) -> Optional[threading.Timer]:
    state.pending_ts = payload["ts"] = when if state.pending_ts is None else max(state.pending_ts, when)
    state.pending_payload = payload
    return _arm_flusher(holder, interval_s)


def _prepare_immediate_write(
    holder: StoreHolder, cond: threading.Condition, entries: dict[str, _ActivityCoalesceEntry],
    state: _ActivityCoalesceEntry,
) -> int:
    """Supersede the session's queued heartbeat and drain an in-flight one. Caller holds the condition."""
    state.pending_ts = None
    state.pending_payload = None
    state.generation += 1
    _disarm_flusher_if_clean(holder, entries)
    deadline = time.monotonic() + 5.0
    while state.flushing and (remaining := deadline - time.monotonic()) > 0:
        cond.wait(timeout=remaining)
    return state.generation


def touch_session_activity_coalesced(
    holder: StoreHolder, session_id: str, ts: Optional[float] = None, *, description: Optional[str] = None,
    provenance: Optional[ActivityProvenance | str] = None, step_kind=None, step_tool=None,
    interval_s: float = 3.0,
) -> None:
    if not session_id:
        return
    from ...workers._lifecycle import worker_activity

    parsed = _valid_coalesce_args(ts, description, provenance, step_kind, step_tool)
    if (
        parsed is None
        or interval_s <= 0
        or getattr(holder, "_activity_coalesce_closed", False)
    ):
        _cancel_and_drain_coalesced_activity(holder, session_id)
        holder._execute_write(
            lambda conn: worker_activity(holder, conn, session_id, {
                "ts": ts, "description": description, "provenance": provenance,
                "step_kind": step_kind, "step_tool": step_tool,
            }),
            patience_s=holder._ACTIVITY_WRITE_PATIENCE_S,
        )
        return

    when, shape = parsed
    cond, entries = _activity_coalesce_state(holder)
    payload: dict[str, Any] = {
        "ts": when, "description": description, "provenance": provenance,
        "step_kind": step_kind, "step_tool": step_tool,
    }

    queued = False
    queued_timer: Optional[threading.Timer] = None
    with cond:
        state = entries.setdefault(session_id, _ActivityCoalesceEntry())
        state.prune_after_flush = False
        if state.last_shape == shape and not holder._activity_coalesce_closed:
            queued_timer = _queue_heartbeat(holder, state, payload, when, interval_s)
            queued = True
        else:
            write_gen = _prepare_immediate_write(holder, cond, entries, state)
    if queued:
        _start_flusher(holder, cond, queued_timer)
        return

    holder._execute_write(
        lambda conn: worker_activity(holder, conn, session_id, payload),
        patience_s=holder._ACTIVITY_WRITE_PATIENCE_S,
    )
    with cond:
        if state.generation == write_gen and entries.get(session_id) is state:
            state.last_shape = shape


def _apply_pending_ts(conn, session_id: str, pending_ts: Optional[float]) -> None:
    if pending_ts is not None:
        from ..._schema_ddl import SESSIONS_LIST_REVISION_KEY
        before_row = None
        try:
            before_row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?",
                (SESSIONS_LIST_REVISION_KEY,),
            ).fetchone()
        except sqlite3.Error:
            before_row = None
        cur = conn.execute(
            "UPDATE sessions SET last_activity_at=? WHERE id=? AND (last_activity_at IS NULL OR last_activity_at<?)",
            (pending_ts, session_id, pending_ts),
        )
        if cur.rowcount > 0:
            try:
                after_row = conn.execute(
                    "SELECT value FROM state_meta WHERE key = ?",
                    (SESSIONS_LIST_REVISION_KEY,),
                ).fetchone()
                if after_row == before_row:
                    conn.execute(
                        "INSERT INTO state_meta(key, value) VALUES (?, 1) "
                        "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                        (SESSIONS_LIST_REVISION_KEY,),
                    )
            except sqlite3.Error:
                pass


def clear_session_activity_labels_coalesced(holder: StoreHolder, session_id: str) -> None:
    if not session_id:
        return
    from ...workers._lifecycle import worker_activity_clear
    from .activity_steps import read_step

    pending_ts = _cancel_and_drain_coalesced_activity(holder, session_id, prune=True)
    with holder._read_ctx() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return
        labels = dict(row)
        kind, tool = read_step(conn, session_id, labels)
        already_idle = (
            not labels["last_activity_description"]
            and labels["last_activity_provenance"] in (None, "", "unknown")
            and kind in (None, "idle")
            and tool is None
        )
    if already_idle:
        if pending_ts is not None:
            holder._execute_write(
                lambda conn: _apply_pending_ts(conn, session_id, pending_ts),
                patience_s=holder._ACTIVITY_WRITE_PATIENCE_S,
            )
        return

    def _clear(conn):
        _apply_pending_ts(conn, session_id, pending_ts)
        return worker_activity_clear(holder, conn, session_id, {})

    holder._execute_write(_clear, patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)
