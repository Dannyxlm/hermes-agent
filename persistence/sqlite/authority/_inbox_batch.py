"""Atomic Scheduled Inbox batch operations (read_all, settle, unsettle) on the authority store."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from persistence.core.errors import MUTATION_GUARD_REFUSALS, AuthorityRefusal
from persistence.sqlite._schema_ddl import _sql_json_extract
from persistence.sqlite._state.errors import (
    CompressionSessionBusyError,
    SessionCompressionInProgressError,
    SessionTurnLeaseLostError,
)

_BUSY_GUARD_ERRORS = (
    *MUTATION_GUARD_REFUSALS,
    SessionTurnLeaseLostError,
    SessionCompressionInProgressError,
    CompressionSessionBusyError,
)
from persistence.sqlite.conversation._store.compression import _compression_family_on
from persistence.sqlite.conversation._store.sessions import _parse_model_config, session_unread
from persistence.sqlite.conversation._store.sql_common import _placeholders, _sql_session_last_active

from ._runtime_guards import require_idle
from ._settle import _idle_check_ids

_CONTINUED_KEY = "cron_inbox_continued"


def _select_live_inbox_rows(conn, marker_key: str, limit: int) -> list[dict[str, Any]]:
    """Select the newest *limit* live, non-settled inbox rows before LIMIT (R9 / U5)."""
    rows = conn.execute(
        "WITH window AS ("
        " SELECT id, model_config, started_at, ended_at, last_read_at, last_activity_at, settled, archived"
        " FROM sessions"
        f" WHERE {_sql_json_extract('model_config', '$.' + marker_key)} IS NOT NULL"
        " AND COALESCE(end_reason, '') != 'compression'"
        " AND settled = 0"
        " ORDER BY started_at DESC, id DESC LIMIT ?"
        ") SELECT w.id, w.model_config, w.started_at, w.ended_at, w.last_read_at, w.settled, w.archived,"
        f" {_sql_session_last_active('w')} AS last_active"
        " FROM window w"
        " ORDER BY w.started_at DESC, w.id DESC",
        (int(limit),),
    ).fetchall()
    return [dict(r) for r in rows]


def _inbox_row_state(row: dict[str, Any], marker_key: str) -> tuple[bool, bool, bool] | None:
    """Return ``(continued, unread, running)`` for a row carrying a dict *marker_key*, else None."""
    cfg = _parse_model_config(row.get("model_config"))
    if not isinstance(cfg.get(marker_key), dict):
        return None
    continued = bool(cfg.get(_CONTINUED_KEY))
    unread = row.get("last_read_at") == 0 if continued else session_unread(row)
    running = row.get("ended_at") is None and not continued
    return continued, unread, running


def _load_marked_row(conn, session_id: str, marker_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT s.id, s.model_config, s.started_at, s.ended_at, s.last_read_at, s.last_activity_at,"
        f" s.settled, s.archived, {_sql_session_last_active('s')} AS last_active"
        " FROM sessions s WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    cfg = _parse_model_config(data.get("model_config"))
    if not isinstance(cfg.get(marker_key), dict):
        return None
    return data


def _mark_family_read(conn, family: list[str], stamp: float) -> None:
    marks = _placeholders(family)
    conn.execute(
        f"UPDATE sessions SET last_read_at = MAX(COALESCE(last_read_at, 0.0), ?) WHERE id IN ({marks})",
        (stamp, *family),
    )


def _settle_family(conn, family: list[str], now: float, read_stamp: float) -> None:
    marks = _placeholders(family)
    conn.execute(
        "UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0,"
        f" last_read_at = MAX(COALESCE(last_read_at, 0.0), ?) WHERE id IN ({marks})",
        (now, read_stamp, *family),
    )


def inbox_read_all(holder, marker_key: str, *, limit: int) -> list[str]:
    """Mark every currently unread non-settled inbox row within *limit* read across its full lineage in 1 tx."""
    if limit <= 0:
        return []

    def _do(conn) -> list[str]:
        now = time.time()
        updated: list[str] = []
        for row in _select_live_inbox_rows(conn, marker_key, limit):
            state = _inbox_row_state(row, marker_key)
            if state is None:
                continue
            _continued, unread, _running = state
            if not unread:
                continue
            sid = str(row["id"])
            family = _compression_family_on(holder, conn, sid) or [sid]
            read_stamp = max(now, float(row.get("last_active") or row.get("started_at") or 0.0))
            _mark_family_read(conn, family, read_stamp)
            updated.append(sid)
        return updated

    return holder._execute_write(_do)


def inbox_settle(
    holder,
    marker_key: str,
    *,
    session_id: str | None = None,
    mode: str | None = None,
    limit: int = 200,
    live_busy_check: Callable[[list[str]], bool] | None = None,
    session_ids: set[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Atomically settle one marked inbox item or all read idle ask-free inbox items (``mode='read'``).

    Returns ``(settled_ids, previous_unread_ids, skipped_ids)``.
    """
    if session_id is not None and mode is not None:
        raise AuthorityRefusal("invalid_params", detail="specify either session_id or mode, not both")
    if session_id is None and mode != "read":
        raise AuthorityRefusal("invalid_params", detail="session_id or mode='read' is required")

    def _do(conn) -> tuple[list[str], list[str], list[str]]:
        now = time.time()
        if session_id is not None:
            row = _load_marked_row(conn, session_id, marker_key)
            if row is None:
                raise AuthorityRefusal("not_found")
            if bool(row.get("settled")):
                return [], [], []
            state = _inbox_row_state(row, marker_key)
            if state is None:
                raise AuthorityRefusal("not_found")
            _continued, unread, running = state
            if running:
                raise AuthorityRefusal("session_busy")
            family = _compression_family_on(holder, conn, session_id) or [session_id]
            check_ids = _idle_check_ids(conn, session_id, family)
            try:
                require_idle(holder, conn, check_ids)
            except _BUSY_GUARD_ERRORS as exc:
                raise AuthorityRefusal("session_busy") from exc
            if live_busy_check is not None and live_busy_check(check_ids):
                raise AuthorityRefusal("session_busy")
            read_stamp = max(now, float(row.get("last_active") or row.get("started_at") or 0.0))
            _settle_family(conn, family, now, read_stamp)
            return [session_id], ([session_id] if unread else []), []

        settled_ids: list[str] = []
        skipped_ids: list[str] = []
        for row in _select_live_inbox_rows(conn, marker_key, limit):
            sid = str(row["id"])
            if session_ids is not None and sid not in session_ids:
                continue
            state = _inbox_row_state(row, marker_key)
            if state is None:
                continue
            _continued, unread, running = state
            if unread:
                continue
            if running:
                skipped_ids.append(sid)
                continue
            family = _compression_family_on(holder, conn, sid) or [sid]
            check_ids = _idle_check_ids(conn, sid, family)
            try:
                require_idle(holder, conn, check_ids)
            except (AuthorityRefusal, *_BUSY_GUARD_ERRORS):
                skipped_ids.append(sid)
                continue
            if live_busy_check is not None and live_busy_check(check_ids):
                skipped_ids.append(sid)
                continue
            read_stamp = max(now, float(row.get("last_active") or row.get("started_at") or 0.0))
            _settle_family(conn, family, now, read_stamp)
            settled_ids.append(sid)
        return settled_ids, [], skipped_ids

    return holder._execute_write(_do)


def inbox_unsettle(
    holder,
    marker_key: str,
    session_ids: list[str],
    *,
    restore_unread_ids: set[str] | None = None,
) -> list[str]:
    """Validate inbox markers on every ID and atomically restore settled=0 (+ optional unread watermarks)."""
    deduped = list(dict.fromkeys(session_ids))
    if not deduped:
        return []
    restore_set = set(restore_unread_ids or ())

    def _do(conn) -> list[str]:
        now = time.time()
        validated: list[tuple[str, dict[str, Any]]] = []
        for sid in deduped:
            row = _load_marked_row(conn, sid, marker_key)
            if row is None:
                raise AuthorityRefusal("not_found")
            validated.append((sid, row))

        unsettled: list[str] = []
        for sid, row in validated:
            family = _compression_family_on(holder, conn, sid) or [sid]
            marks = _placeholders(family)
            was_settled = bool(row.get("settled"))
            restore_unread = sid in restore_set
            if was_settled:
                conn.execute(
                    "UPDATE sessions SET settled = 0, settled_at = NULL, unsettled_at = ?, "
                    f"settle_after_run = NULL WHERE id IN ({marks})",
                    (now, *family),
                )
            if restore_unread:
                conn.execute(f"UPDATE sessions SET last_read_at = 0.0 WHERE id IN ({marks})", family)
            if was_settled or restore_unread:
                unsettled.append(sid)
        return unsettled

    return holder._execute_write(_do)
