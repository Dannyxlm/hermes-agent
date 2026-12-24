"""Atomic Unified Inbox batch operations for ordinary user chats on the authority store."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from typing import Any

from persistence.core.errors import MUTATION_GUARD_REFUSALS, AuthorityRefusal
from persistence.sqlite._state.errors import (
    CompressionSessionBusyError,
    SessionCompressionInProgressError,
    SessionTurnLeaseLostError,
)
from persistence.sqlite.conversation._store.compression import _compression_family_on
from persistence.sqlite.conversation._store.core import CANONICAL_BOT_CHAT_TITLE
from persistence.sqlite.conversation._store.launch_waits import open_wait_root_on_conn
from persistence.sqlite.conversation._store.sql_common import _placeholders

from ._runtime_guards import require_idle
from ._settle import _has_live_turn_lease, _idle_check_ids, _is_canonical_bot_chat_rows

_BUSY_GUARD_ERRORS = (
    *MUTATION_GUARD_REFUSALS,
    SessionTurnLeaseLostError,
    SessionCompressionInProgressError,
    CompressionSessionBusyError,
)


def _latest_reply_ts(conn, family: list[str]) -> float | None:
    """Latest non-empty assistant reply timestamp across *family* (matches ``page_replies``)."""
    marks = _placeholders(family)
    row = conn.execute(
        f"SELECT timestamp FROM messages "
        f"WHERE session_id IN ({marks}) AND role = 'assistant' "
        f"  AND (content IS NOT NULL AND TRIM(content) != '') "
        f"ORDER BY id DESC LIMIT 1",
        family,
    ).fetchone()
    if row is None or row[0] is None:
        return None
    ts = float(row[0])
    return ts if math.isfinite(ts) else None


def _chat_is_unread(last_read_at: Any, reply_ts: float | None) -> bool:
    """Exact same read-watermark rule as ``tui_gateway/inbox_summaries.py::page_replies``."""
    return (
        isinstance(last_read_at, (int, float))
        and math.isfinite(last_read_at)
        and last_read_at >= 0
        and reply_ts is not None
        and reply_ts > float(last_read_at)
    )


def _load_family_rows(holder, conn, session_id: str) -> tuple[list[str], list[dict[str, Any]]]:
    family = _compression_family_on(holder, conn, session_id) or [session_id]
    marks = _placeholders(family)
    rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT id, title, source, hidden, archived, settled, pinned, last_read_at, "
            f"last_activity_at, started_at FROM sessions WHERE id IN ({marks})",
            family,
        ).fetchall()
    ]
    return family, rows


def _effective_read_watermark(rows: list[dict[str, Any]]) -> float | None:
    """Match listing projection: root/tip carry the lineage watermark; prefer the smallest non-None or target's."""
    values = [
        float(r["last_read_at"])
        for r in rows
        if isinstance(r.get("last_read_at"), (int, float)) and math.isfinite(r["last_read_at"])
    ]
    return max(values) if values else None


def _lineage_max_activity(rows: list[dict[str, Any]], reply_ts: float | None) -> float:
    best = float(reply_ts or 0.0)
    for row in rows:
        for col in ("last_activity_at", "started_at"):
            val = row.get(col)
            if isinstance(val, (int, float)) and math.isfinite(val) and float(val) > best:
                best = float(val)
    return best


def _session_is_running_on_conn(holder, conn, sid: str) -> bool:
    family = _compression_family_on(holder, conn, sid) or [sid]
    check_ids = _idle_check_ids(conn, sid, family)
    marks = _placeholders(check_ids)
    has_adm = conn.execute(
        f"SELECT 1 FROM session_admissions WHERE target_session_id IN ({marks}) "
        "AND status IN ('queued','started','unknown') LIMIT 1",
        check_ids,
    ).fetchone()
    if has_adm is not None:
        return True
    has_worker = conn.execute(
        f"SELECT 1 FROM worker_executions WHERE session_id IN ({marks}) "
        "AND status IN ('registered','running','unknown') LIMIT 1",
        check_ids,
    ).fetchone()
    if has_worker is not None:
        return True
    return _has_live_turn_lease(holder, conn, check_ids)


def inbox_running_chat_ids(holder, session_ids: Iterable[str]) -> set[str]:
    """Return the subset of *session_ids* with an active admission, worker execution, or live turn lease."""
    ids = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not ids:
        return set()

    def _read(conn) -> set[str]:
        return {sid for sid in ids if _session_is_running_on_conn(holder, conn, sid)}

    return holder._read_retrying_ioerr(_read)


def inbox_mark_chats_read(holder, session_ids: list[str], *, read: bool = True) -> list[str]:
    """Atomically stamp ``last_read_at`` across every requested chat's compression lineage (never settles)."""
    deduped = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not deduped:
        return []

    def _do(conn) -> list[str]:
        now = time.time()
        updated: list[str] = []
        for sid in deduped:
            family, rows = _load_family_rows(holder, conn, sid)
            if not rows or _is_canonical_bot_chat_rows(rows):
                continue
            marks = _placeholders(family)
            if read:
                reply_ts = _latest_reply_ts(conn, family)
                stamp = max(now, _lineage_max_activity(rows, reply_ts))
                conn.execute(
                    f"UPDATE sessions SET last_read_at = MAX(COALESCE(last_read_at, 0.0), ?) WHERE id IN ({marks})",
                    (stamp, *family),
                )
            else:
                conn.execute(f"UPDATE sessions SET last_read_at = 0.0 WHERE id IN ({marks})", family)
            updated.append(sid)
        return updated

    return holder._execute_write(_do)


def _settle_single_chat_on_conn(
    holder,
    conn,
    sid: str,
    now: float,
    *,
    live_busy_check: Callable[[list[str]], bool] | None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    family, rows = _load_family_rows(holder, conn, sid)
    if not rows:
        raise AuthorityRefusal("not_found")
    if _is_canonical_bot_chat_rows(rows):
        raise AuthorityRefusal("bot_chat_protected", field="session_id", detail="cannot settle canonical Bot Chat")
    if any(bool(r.get("archived")) for r in rows):
        raise AuthorityRefusal("invalid_params", field="session_id", detail="cannot settle an archived session")
    if any(bool(r.get("settled")) for r in rows):
        return [], [], [], []
    check_ids = _idle_check_ids(conn, sid, family)
    if live_busy_check is not None and live_busy_check(check_ids):
        raise AuthorityRefusal(
            "pending_human_input",
            field="session_id",
            detail="Answer the pending request before marking this chat done.",
        )
    try:
        require_idle(holder, conn, check_ids)
    except _BUSY_GUARD_ERRORS as exc:
        raise AuthorityRefusal("session_busy") from exc
    if open_wait_root_on_conn(conn, check_ids) is not None:
        raise AuthorityRefusal("session_busy")  # a brief there is still owed a background result
    reply_ts = _latest_reply_ts(conn, family)
    was_unread = _chat_is_unread(_effective_read_watermark(rows), reply_ts)
    was_pinned = any(bool(r.get("pinned")) for r in rows)
    stamp = max(now, _lineage_max_activity(rows, reply_ts))
    marks = _placeholders(family)
    conn.execute(
        "UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0,"
        " last_read_at = MAX(COALESCE(last_read_at, 0.0), ?), runtime_revision = runtime_revision + 1"
        f" WHERE id IN ({marks})",
        (now, stamp, *family),
    )
    return [sid], [], ([sid] if was_unread else []), ([sid] if was_pinned else [])


def _try_settle_batch_chat_on_conn(
    holder,
    conn,
    sid: str,
    now: float,
    *,
    require_read: bool,
    skip_pinned: bool,
    live_busy_check: Callable[[list[str]], bool] | None,
) -> tuple[str | None, str | None, bool]:
    """Return ``(settled_id, skipped_id, was_unread)`` for one batch candidate chat."""
    family, rows = _load_family_rows(holder, conn, sid)
    if not rows or _is_canonical_bot_chat_rows(rows):
        return None, None, False
    if any(bool(r.get("archived")) or bool(r.get("settled")) or bool(r.get("hidden")) for r in rows):
        return None, None, False
    reply_ts = _latest_reply_ts(conn, family)
    watermark = _effective_read_watermark(rows)
    is_unread = _chat_is_unread(watermark, reply_ts)
    if require_read and (is_unread or watermark is None or watermark <= 0):
        return None, None, False
    if skip_pinned and any(bool(r.get("pinned")) for r in rows):
        return None, sid, False
    check_ids = _idle_check_ids(conn, sid, family)
    if live_busy_check is not None and live_busy_check(check_ids):
        return None, sid, False
    try:
        require_idle(holder, conn, check_ids)
    except (AuthorityRefusal, *_BUSY_GUARD_ERRORS):
        return None, sid, False
    if open_wait_root_on_conn(conn, check_ids) is not None:
        return None, sid, False
    stamp = max(now, _lineage_max_activity(rows, reply_ts))
    marks = _placeholders(family)
    conn.execute(
        "UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0,"
        " last_read_at = MAX(COALESCE(last_read_at, 0.0), ?), runtime_revision = runtime_revision + 1"
        f" WHERE id IN ({marks})",
        (now, stamp, *family),
    )
    return sid, None, is_unread


def inbox_settle_chats(
    holder,
    session_ids: list[str],
    *,
    require_read: bool = False,
    skip_pinned: bool = False,
    single: bool = False,
    live_busy_check: Callable[[list[str]], bool] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Atomically settle authorized user chats for Unified Inbox.

    Returns ``(settled_ids, skipped_ids, previous_unread_ids, previous_pinned_ids)``.
    """
    deduped = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not deduped:
        return [], [], [], []

    def _do(conn) -> tuple[list[str], list[str], list[str], list[str]]:
        now = time.time()
        if single:
            return _settle_single_chat_on_conn(holder, conn, deduped[0], now, live_busy_check=live_busy_check)
        settled_ids: list[str] = []
        skipped_ids: list[str] = []
        prev_unread_ids: list[str] = []
        for sid in deduped:
            settled, skipped, was_unread = _try_settle_batch_chat_on_conn(
                holder,
                conn,
                sid,
                now,
                require_read=require_read,
                skip_pinned=skip_pinned,
                live_busy_check=live_busy_check,
            )
            if settled is not None:
                settled_ids.append(settled)
                if was_unread:
                    prev_unread_ids.append(settled)
            elif skipped is not None:
                skipped_ids.append(skipped)
        return settled_ids, skipped_ids, prev_unread_ids, []

    return holder._execute_write(_do)


def inbox_unsettle_chats(
    holder,
    session_ids: list[str],
    *,
    restore_unread_ids: set[str] | None = None,
    restore_pinned_ids: set[str] | None = None,
) -> list[str]:
    """Atomically restore ``settled=0`` (and optional unread watermarks / pins) on authorized chats."""
    deduped = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not deduped:
        return []
    restore_unread_set = set(restore_unread_ids or ())
    restore_pinned_set = set(restore_pinned_ids or ())

    def _do(conn) -> list[str]:
        now = time.time()
        validated: list[tuple[str, list[str], bool]] = []
        for sid in deduped:
            family, rows = _load_family_rows(holder, conn, sid)
            if not rows or _is_canonical_bot_chat_rows(rows):
                raise AuthorityRefusal("not_found")
            validated.append((sid, family, any(bool(r.get("settled")) for r in rows)))

        unsettled: list[str] = []
        for sid, family, was_settled in validated:
            marks = _placeholders(family)
            restore_unread = sid in restore_unread_set
            restore_pinned = sid in restore_pinned_set
            if was_settled:
                pin_clause = ", pinned = 1" if restore_pinned else ""
                conn.execute(
                    f"UPDATE sessions SET settled = 0, settled_at = NULL, unsettled_at = ?, "
                    f"settle_after_run = NULL{pin_clause}, runtime_revision = runtime_revision + 1 "
                    f"WHERE id IN ({marks})",
                    (now, *family),
                )
            elif restore_pinned:
                conn.execute(
                    f"UPDATE sessions SET pinned = 1, runtime_revision = runtime_revision + 1 WHERE id IN ({marks})",
                    family,
                )
            if restore_unread:
                conn.execute(f"UPDATE sessions SET last_read_at = 0.0 WHERE id IN ({marks})", family)
            if was_settled or restore_unread or restore_pinned:
                unsettled.append(sid)
        return unsettled

    return holder._execute_write(_do)


__all__ = [
    "CANONICAL_BOT_CHAT_TITLE",
    "inbox_mark_chats_read",
    "inbox_running_chat_ids",
    "inbox_settle_chats",
    "inbox_unsettle_chats",
]
