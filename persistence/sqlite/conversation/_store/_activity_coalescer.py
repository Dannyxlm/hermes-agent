"""Per-session activity heartbeat coalescer for ``sessions.py``."""

from dataclasses import dataclass
import logging
import math
import sqlite3
import threading
import time
import weakref
from typing import Any, Optional

from persistence.sqlite._holder import StoreHolder
from session_rules.activity import ActivityProvenance

logger = logging.getLogger("hermes_state")

_FALLBACK_ACTIVITY_LOCK = threading.Lock()


@dataclass
class _ActivityCoalesceEntry:
    generation: int = 0
    last_flush_mono: float = -1e18
    last_shape: Optional[tuple] = None
    pending_ts: Optional[float] = None
    pending_payload: Optional[dict[str, Any]] = None
    timer: Optional[threading.Timer] = None
    flushing: bool = False
    prune_after_flush: bool = False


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
            holder._activity_coalesce_closed = False
        return cond, entries


def _reset_coalesced_entry(state: _ActivityCoalesceEntry, *, prune: bool = False) -> Optional[float]:
    if state.timer is not None:
        state.timer.cancel()
        state.timer = None
    pending_ts = state.pending_ts
    state.pending_ts = state.pending_payload = state.last_shape = None
    state.generation += 1
    state.last_flush_mono = -1e18
    if prune:
        state.prune_after_flush = True
    return pending_ts


def _cancel_coalesced_activity_nonblocking(
    holder, session_id: Optional[str], *, prune: bool = False,
) -> Optional[float]:
    """Cancel queued touch timer and invalidate generation without waiting (safe inside holder._lock)."""
    if not session_id:
        return None
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        state = entries.get(session_id)
        if state is None:
            return None
        pending_ts = _reset_coalesced_entry(state, prune=prune)
        if prune and not state.flushing:
            entries.pop(session_id, None)
        return pending_ts


def _cancel_and_drain_coalesced_activity(
    holder, session_id: Optional[str], *, prune: bool = False,
) -> Optional[float]:
    """Cancel queued timer and wait for an in-flight flush before clearing/ending a session."""
    if not session_id:
        return None
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        state = entries.get(session_id)
        if state is None:
            return None
        pending_ts = _reset_coalesced_entry(state, prune=prune)
        deadline = time.monotonic() + 5.0
        while state.flushing and (remaining := deadline - time.monotonic()) > 0:
            cond.wait(timeout=remaining)
        if prune and not state.flushing and entries.get(session_id) is state and state.pending_payload is None and state.timer is None:
            entries.pop(session_id, None)
        return pending_ts


def _close_activity_coalescer(holder) -> None:
    """Cancel and drain all pending coalesced activity timers when closing a StoreHolder."""
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        holder._activity_coalesce_closed = True
        for state in entries.values():
            _reset_coalesced_entry(state, prune=True)
        deadline = time.monotonic() + 5.0
        while any(s.flushing for s in entries.values()) and (remaining := deadline - time.monotonic()) > 0:
            cond.wait(timeout=remaining)
        entries.clear()


def _flush_coalesced_touch(holder_ref: "weakref.ref[StoreHolder]", session_id: str, expected_gen: int) -> None:
    from ...workers._lifecycle import worker_activity

    holder = holder_ref()
    if holder is None:
        return
    cond, entries = _activity_coalesce_state(holder)
    with cond:
        if getattr(holder, "_activity_coalesce_closed", False):
            return
        state = entries.get(session_id)
        if (
            state is None
            or state.generation != expected_gen
            or state.pending_payload is None
            or state.flushing
        ):
            return
        payload = dict(state.pending_payload)
        shape = state.last_shape
        state.pending_payload = None
        state.pending_ts = None
        state.timer = None
        state.flushing = True

    def _write(conn):
        with cond:
            if state.generation != expected_gen or getattr(holder, "_activity_coalesce_closed", False):
                return None
        return worker_activity(holder, conn, session_id, payload)

    try:
        holder._execute_write(_write, patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)
    except Exception:
        logger.debug("Coalesced activity flush deferred/failed for %s", session_id, exc_info=True)
    finally:
        with cond:
            state.flushing = False
            if state.generation == expected_gen and not getattr(holder, "_activity_coalesce_closed", False):
                state.last_flush_mono = time.monotonic()
                state.last_shape = shape
            if state.prune_after_flush and entries.get(session_id) is state and state.pending_payload is None and state.timer is None:
                entries.pop(session_id, None)
            cond.notify_all()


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


def _queue_within_window(
    holder: StoreHolder, session_id: str, state: _ActivityCoalesceEntry,
    payload: dict[str, Any], when: float, now_mono: float, interval_s: float,
) -> None:
    effective_ts = max(state.pending_ts, when) if state.pending_ts is not None else when
    payload["ts"] = effective_ts
    state.pending_ts = effective_ts
    state.pending_payload = payload
    if state.timer is None:
        delay = max(0.0, interval_s - (now_mono - state.last_flush_mono))
        timer = threading.Timer(
            delay,
            _flush_coalesced_touch,
            args=(weakref.ref(holder), session_id, state.generation),
        )
        timer.daemon = True
        state.timer = timer
        timer.start()


def _prepare_immediate_write(
    cond: threading.Condition, state: _ActivityCoalesceEntry,
    payload: dict[str, Any], when: float, shape: tuple,
) -> int:
    if state.timer is not None:
        state.timer.cancel()
        state.timer = None
    if state.pending_ts is not None and state.pending_ts > when and state.last_shape == shape:
        when = state.pending_ts
        payload["ts"] = when
    state.pending_ts = None
    state.pending_payload = None
    state.generation += 1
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
    now_mono = time.monotonic()

    with cond:
        state = entries.setdefault(session_id, _ActivityCoalesceEntry())
        state.prune_after_flush = False
        within_window = (
            state.last_shape == shape
            and (now_mono - state.last_flush_mono) < interval_s
            and not getattr(holder, "_activity_coalesce_closed", False)
        )
        if within_window:
            _queue_within_window(holder, session_id, state, payload, when, now_mono, interval_s)
            return
        write_gen = _prepare_immediate_write(cond, state, payload, when, shape)

    holder._execute_write(
        lambda conn: worker_activity(holder, conn, session_id, payload),
        patience_s=holder._ACTIVITY_WRITE_PATIENCE_S,
    )
    with cond:
        if state.generation == write_gen and entries.get(session_id) is state:
            state.last_flush_mono = time.monotonic()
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
