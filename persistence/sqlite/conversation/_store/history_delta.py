"""Single-transaction bounded history delta and stateless cursor witness (Ava 3.23 F5).

All proof queries, tip/reply lookups, and clean baseline/suffix row reads execute inside one
SQLite read transaction (``_in_one_read``) so ``history_cursor``, ``tip_row_id``, ``reply_row_id``
and the returned rows always describe one consistent committed snapshot.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Optional

from persistence.conversation.messages import TranscriptCursor, TranscriptView
from persistence.core.identity import MessageId, SessionId
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import _sql_json_extract
from persistence.sqlite._state.common import LEGACY_QUEUE_RECEIPT_PREFIX
from persistence.sqlite.conversation._store.compression import _session_turn_lease_key_on_conn, resume_chain_on_conn
from persistence.sqlite.conversation._store.messages import (
    _decode_content,
    _message_column_names,
    _row_to_message_dict,
)
from persistence.sqlite.conversation._store.messages_sql import (
    DISPLAY_VISIBLE_SQL,
    _TURN_LEASE_ROW_SQL,
    _stale_holder,
)
from persistence.sqlite.conversation._store.sql_common import _COMPRESSION_LOCK_ROW_SQL, _in_one_read
from persistence.sqlite.conversation._store.stored_reads import _transcript_durable_firsts
from persistence.sqlite.conversation._store.tool_preview import build_tool_preview_select
from persistence.sqlite.conversation._store.transcript_paging import get_messages_page
from session_rules.turns import MODEL_ONLY_DISPLAY_METADATA_KEY

_CURSOR_DOMAIN = "hermes-history-cursor-v2"
_PROJECTION_VERSION = "rest-mobile-display-v1"
_REQUIRED_MESSAGE_COLUMNS = frozenset({
    "id", "session_id", "active", "compacted", "_compressed_summary", "message_uid", "display_metadata",
    "display_order", "display_identity",
})
_MODEL_ONLY_SQL = (
    f"COALESCE({_sql_json_extract('display_metadata', '$.' + MODEL_ONLY_DISPLAY_METADATA_KEY)}, 0) != 0"
)
_REPLY_CANDIDATES_LIMIT = 16
# Speculation must not scan an unbounded chat or rehydrate huge provider sidecars.
_MAX_PROOF_ROWS = 8192
_MAX_SUFFIX_SOURCE_BYTES = 2 * 1024 * 1024
_PAYLOAD_COLUMNS = frozenset({
    "content", "api_content", "tool_calls", "tool_call_id", "tool_name", "reasoning",
    "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items",
    "display_metadata", "display_identity", "display_kind", "message_uid", "absorbed_message_uids",
    "tool_call_uids", "tool_call_uid", "effect_disposition", "finish_reason", "platform_message_id",
})


def compute_history_cursor(
    *,
    profile_home: str,
    session_id: str,
    started_at: float,
    lineage_ids: tuple[str, ...],
    anchor_row_id: int,
    prefix_digest: str,
    inactive_count: int,
    transcript_revision: int,
    rewind_count: int,
) -> str:
    """Stateless 64-char lowercase ASCII hex SHA-256 append witness; never logged."""
    payload = json.dumps(
        [
            _CURSOR_DOMAIN,
            _PROJECTION_VERSION,
            profile_home,
            session_id,
            repr(float(started_at)),
            list(lineage_ids),
            int(anchor_row_id),
            prefix_digest,
            int(inactive_count),
            int(transcript_revision),
            int(rewind_count),
        ],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _session_row_on_conn(conn, session_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row is not None else None


def _table_names(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def _has_active_execution_state(holder: StoreHolder, conn, session_id: str, tables: set[str], now: float) -> bool:
    """True when any cross-process lease, compression lock, or non-terminal execution exists."""
    if "compression_locks" in tables:
        lock = conn.execute(_COMPRESSION_LOCK_ROW_SQL, (session_id,)).fetchone()
        if lock is not None and not _stale_holder(lock, now):
            return True
    if "session_turn_leases" in tables:
        lease_key = _session_turn_lease_key_on_conn(holder, conn, session_id)
        lease = conn.execute(_TURN_LEASE_ROW_SQL, (lease_key,)).fetchone()
        if lease is not None and not _stale_holder(lease, now):
            return True
    if "session_admissions" in tables:
        if conn.execute(
            "SELECT 1 FROM session_admissions WHERE target_session_id = ? AND status != 'terminal' LIMIT 1",
            (session_id,),
        ).fetchone() is not None:
            return True
    if "worker_executions" in tables:
        if conn.execute(
            "SELECT 1 FROM worker_executions WHERE session_id = ? AND status != 'terminal' LIMIT 1",
            (session_id,),
        ).fetchone() is not None:
            return True
    return False


def _has_unsettled_local_receipt(conn, session_id: str) -> bool:
    """A REST reader or warm resume without info still needs a quiet local queue."""
    # Match the legacy reconciler's metadata identity, including unusual IDs.
    # Do not reconcile or change receipts while proving an append.
    pattern = LEGACY_QUEUE_RECEIPT_PREFIX + "*"
    # Key-only probe also covers older metadata tables without a value column.
    if conn.execute("SELECT 1 FROM state_meta WHERE key GLOB ? LIMIT 1", (pattern,)).fetchone() is None:
        return False
    return conn.execute(
        "SELECT 1 FROM state_meta WHERE key GLOB ? AND CASE WHEN json_valid(value) "
        "THEN json_extract(value, '$.session_id') = ? AND json_extract(value, '$.status') IS NOT 'terminal' "
        "ELSE 1 END LIMIT 1",
        (pattern, session_id),
    ).fetchone() is not None


def _is_clean_appendable(
    holder: StoreHolder,
    conn,
    session_id: str,
    session: dict[str, Any],
    lineage_ids: tuple[str, ...],
    msg_cols: set[str],
    tables: set[str],
    now: float,
) -> bool:
    """Prove single-segment ACTIVE == DISPLAY with no active locks, leases, or compaction state."""
    if len(lineage_ids) != 1 or lineage_ids[0] != session_id:
        return False
    if session.get("end_reason") == "compression":
        return False
    if not _REQUIRED_MESSAGE_COLUMNS <= msg_cols:
        return False
    if conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1 OFFSET ?",
        (session_id, _MAX_PROOF_ROWS),
    ).fetchone() is not None:
        return False
    anomalies = conn.execute(
        "SELECT"
        " EXISTS(SELECT 1 FROM messages WHERE session_id = ? AND compacted != 0 LIMIT 1),"
        " EXISTS(SELECT 1 FROM messages WHERE session_id = ? AND active = 1 AND ("
        "_compressed_summary != 0 OR display_order IS NULL OR display_order <> id"
        " OR display_identity IS NULL"
        f" OR {_MODEL_ONLY_SQL}) LIMIT 1)",
        (session_id, session_id),
    ).fetchone()
    return not any(anomalies) and not _has_active_execution_state(holder, conn, session_id, tables, now)


def _reply_candidates_on_conn(
    conn, session_id: str, *, clean_appendable: bool, msg_cols: set[str]
) -> tuple[dict[str, Any], ...]:
    active_sql = "active = 1" if (clean_appendable or "compacted" not in msg_cols) else "(active = 1 OR compacted = 1)"
    visible_sql = DISPLAY_VISIBLE_SQL if "display_metadata" in msg_cols else ""
    summary_col = "_compressed_summary" if "_compressed_summary" in msg_cols else "0 AS _compressed_summary"
    kind_col = "display_kind" if "display_kind" in msg_cols else "NULL AS display_kind"
    kind_filter = (
        " AND COALESCE(display_kind, '') NOT IN ('hidden', 'failed_turn', 'content_refused')"
        if "display_kind" in msg_cols
        else ""
    )
    rows = conn.execute(
        f"SELECT id, CASE WHEN length(CAST(content AS BLOB)) <= 131072 THEN content END AS content,"
        f" {summary_col}, {kind_col} FROM messages"
        f" WHERE session_id = ? AND role = 'assistant' AND {active_sql}"
        f" AND content IS NOT NULL AND content <> ''{kind_filter}{visible_sql}"
        " ORDER BY id DESC LIMIT ?",
        (session_id, _REPLY_CANDIDATES_LIMIT),
    ).fetchall()
    return tuple(
        {
            "id": int(row["id"]),
            "role": "assistant",
            "content": _decode_content(row["content"]),
            "oversized": row["content"] is None,
            "_compressed_summary": bool(row["_compressed_summary"]),
            "display_kind": row["display_kind"],
        }
        for row in rows
        if isinstance(row["id"], int) and row["id"] > 0
    )


def _tip_row_id_on_conn(conn, session_id: str, *, clean_appendable: bool, msg_cols: set[str]) -> Optional[int]:
    row = conn.execute("SELECT MAX(id) FROM messages WHERE session_id = ? AND active = 1", (session_id,)).fetchone()
    tip = row[0] if row is not None else None
    if tip is None and not clean_appendable and "compacted" in msg_cols:
        row = conn.execute(
            "SELECT MAX(id) FROM messages WHERE session_id = ? AND (active = 1 OR compacted = 1)",
            (session_id,),
        ).fetchone()
        tip = row[0] if row is not None else None
    return int(tip) if isinstance(tip, int) and tip > 0 else None


def _cursor_for_anchor(
    conn,
    *,
    profile_home: str,
    session_id: str,
    session: dict[str, Any],
    lineage_ids: tuple[str, ...],
    anchor_row_id: int,
) -> Optional[str]:
    prefix = conn.execute(
        "SELECT id, message_uid FROM messages WHERE session_id = ? AND active = 1 AND id <= ? ORDER BY id",
        (session_id, anchor_row_id),
    ).fetchall()
    if not prefix or prefix[-1]["id"] != anchor_row_id:
        return None
    digest = hashlib.sha256()
    for row_id, uid in prefix:
        if not isinstance(uid, str) or not uid:
            return None
        digest.update(json.dumps([row_id, uid], separators=(",", ":")).encode("ascii"))
    inactive_count = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 0", (session_id,),
    ).fetchone()[0]
    started_at = session.get("started_at")
    if not isinstance(started_at, (int, float)):
        return None
    return compute_history_cursor(
        profile_home=profile_home,
        session_id=session_id,
        started_at=float(started_at),
        lineage_ids=lineage_ids,
        anchor_row_id=anchor_row_id,
        prefix_digest=digest.hexdigest(),
        inactive_count=inactive_count,
        transcript_revision=int(session.get("transcript_revision") or 0),
        rewind_count=int(session.get("rewind_count") or 0),
    )


def _clean_baseline_on_conn(
    holder: StoreHolder,
    conn,
    session_id: str,
    limit: int,
    include_compacted: bool,
    *,
    tool_preview_chars: Optional[int] = None,
) -> tuple[list[dict[str, Any]], bool, Optional[TranscriptCursor]]:
    if tool_preview_chars is not None:
        cols_sql, preview_params = build_tool_preview_select(conn, "messages", limit=tool_preview_chars)
    else:
        cols_sql, preview_params = "*", []
    raw = conn.execute(
        f"SELECT {cols_sql} FROM messages WHERE session_id = ? AND active = 1 ORDER BY id DESC LIMIT ?",
        [*preview_params, session_id, limit + 1],
    ).fetchall()
    has_more = len(raw) > limit
    raw = list(reversed(raw[:limit]))
    next_cursor = None
    if has_more and raw:
        oldest = raw[0]
        position = oldest["id"]  # clean implies display_order == id
        durable = _transcript_durable_firsts(conn, session_id, [oldest])[position] if include_compacted else position
        next_cursor = TranscriptCursor.for_lineage(
            position=position, durable_id=MessageId(durable), lineage_root=SessionId(session_id),
            view=TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE,
        )
    return ([_row_to_message_dict(holder, r, warn_context="history_delta", summary_flag=True) for r in raw],
            has_more, next_cursor)


def _read_baseline_result(
    holder: StoreHolder,
    conn,
    *,
    session_id: str,
    profile_home: str,
    session: dict[str, Any],
    lineage_ids: tuple[str, ...],
    clean: bool,
    tip_row_id: Optional[int],
    reply_candidates: tuple[dict[str, Any], ...],
    baseline_limit: Optional[int],
    include_compacted: bool,
    delta_status: Optional[str],
    tool_preview_chars: Optional[int] = None,
) -> dict[str, Any]:
    rows, has_more, next_cursor = [], False, None
    if clean and baseline_limit is not None:
        rows, has_more, next_cursor = _clean_baseline_on_conn(
            holder, conn, session_id, baseline_limit, include_compacted,
            tool_preview_chars=tool_preview_chars,
        )
    cursor = None
    if clean and tip_row_id is not None and rows and rows[-1].get("id") == tip_row_id:
        cursor = _cursor_for_anchor(
            conn, profile_home=profile_home, session_id=session_id,
            session=session, lineage_ids=lineage_ids, anchor_row_id=tip_row_id,
        )
    return {
        "found": True,
        "delta_status": delta_status,
        "rows": rows,
        "tip_row_id": tip_row_id,
        "reply_candidates": reply_candidates,
        "history_cursor": cursor,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "needs_legacy_baseline": not clean and baseline_limit is not None,
    }


def _bounded_suffix_on_conn(
    conn,
    session_id: str,
    after_row_id: int,
    limit: int,
    msg_cols: set[str],
    *,
    tool_preview_chars: Optional[int] = None,
):
    size = " + ".join(f"COALESCE(length(CAST({name} AS BLOB)), 0)" for name in sorted(_PAYLOAD_COLUMNS & msg_cols))
    count, size_bytes = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(n), 0) FROM (SELECT {size} AS n FROM messages"
        " WHERE session_id = ? AND active = 1 AND id > ? ORDER BY id LIMIT ?)",
        (session_id, after_row_id, limit + 1),
    ).fetchone()
    if count > limit or (tool_preview_chars is None and size_bytes > _MAX_SUFFIX_SOURCE_BYTES):
        return None
    if tool_preview_chars is not None:
        cols_sql, preview_params = build_tool_preview_select(conn, "messages", limit=tool_preview_chars)
    else:
        cols_sql, preview_params = "*", []
    return conn.execute(
        f"SELECT {cols_sql} FROM messages WHERE session_id = ? AND active = 1 AND id > ? ORDER BY id LIMIT ?",
        [*preview_params, session_id, after_row_id, limit],
    ).fetchall()


def _try_append_result(
    holder: StoreHolder,
    conn,
    *,
    session_id: str,
    profile_home: str,
    session: dict[str, Any],
    lineage_ids: tuple[str, ...],
    after_row_id: int,
    have_cursor: str,
    max_delta_rows: int,
    tip_row_id: int,
    reply_candidates: tuple[dict[str, Any], ...],
    msg_cols: set[str],
    tool_preview_chars: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    expected = _cursor_for_anchor(
        conn, profile_home=profile_home, session_id=session_id,
        session=session, lineage_ids=lineage_ids, anchor_row_id=after_row_id,
    )
    if expected is None or not hmac.compare_digest(have_cursor, expected):
        return None
    suffix_raw = _bounded_suffix_on_conn(
        conn, session_id, after_row_id, max_delta_rows, msg_cols,
        tool_preview_chars=tool_preview_chars,
    )
    if suffix_raw is None:
        return None
    suffix_rows = [
        _row_to_message_dict(holder, r, warn_context="history_delta", summary_flag=True)
        for r in suffix_raw
    ]
    tip_cursor = expected if not suffix_rows else _cursor_for_anchor(
        conn, profile_home=profile_home, session_id=session_id,
        session=session, lineage_ids=lineage_ids, anchor_row_id=tip_row_id,
    )
    tail_matches = (not suffix_rows and tip_row_id == after_row_id) or (
        bool(suffix_rows) and suffix_rows[-1].get("id") == tip_row_id
    )
    if tip_cursor is None or not tail_matches:
        return None
    return {
        "found": True,
        "delta_status": "append",
        "rows": suffix_rows,
        "tip_row_id": tip_row_id,
        "reply_candidates": reply_candidates,
        "history_cursor": tip_cursor,
        "clean_appendable": True,
        "needs_legacy_baseline": False,
    }


def _terminal_rows_match(conn, session_id: str, row_ids: tuple[int, ...]) -> bool:
    """A complete receipt proves a covered, visible turn, not just an ID below the tip."""
    if not row_ids:
        return True
    if not 2 <= len(row_ids) <= 100:
        return False
    slots = ",".join("?" for _ in row_ids)
    rows = conn.execute(
        "SELECT id, role, COALESCE(tool_calls, '') NOT IN ('', '[]', 'null') AS calls_tools"
        f" FROM messages WHERE id IN ({slots}) AND session_id = ? AND active = 1"
        " AND COALESCE(display_kind, '') NOT IN ('hidden', 'failed_turn', 'content_refused')"
        f"{DISPLAY_VISIBLE_SQL} ORDER BY id",
        (*row_ids, session_id),
    ).fetchall()
    return (tuple(row["id"] for row in rows) == row_ids and rows[0]["role"] == "user"
            and rows[-1]["role"] == "assistant" and not rows[-1]["calls_tools"])


def read_history_delta_snapshot(
    holder: StoreHolder,
    *,
    session_id: str,
    profile_home: str,
    after_row_id: Optional[int],
    have_cursor: Optional[str],
    max_delta_rows: int = 100,
    baseline_limit: Optional[int] = None,
    include_compacted: bool = True,
    force_reset: bool = False,
    terminal_row_ids: tuple[int, ...] = (),
    tool_preview_chars: Optional[int] = None,
) -> dict[str, Any]:
    """Read a consistent history baseline or bounded append proof in one read transaction."""
    now = time.time()

    def _read(conn) -> dict[str, Any]:
        session = _session_row_on_conn(conn, session_id)
        if session is None:
            return {"found": False}
        lineage_ids = resume_chain_on_conn(holder, conn, session_id, session)
        msg_cols = set(_message_column_names(holder, conn))
        tables = _table_names(conn)
        clean = _is_clean_appendable(holder, conn, session_id, session, lineage_ids, msg_cols, tables, now)
        tip_row_id = _tip_row_id_on_conn(conn, session_id, clean_appendable=clean, msg_cols=msg_cols)
        reply_candidates = _reply_candidates_on_conn(conn, session_id, clean_appendable=clean, msg_cols=msg_cols) if clean else ()

        if after_row_id is not None:
            can_try = (
                not force_reset
                and clean
                and after_row_id > 0
                and have_cursor is not None
                and tip_row_id is not None
                and _terminal_rows_match(conn, session_id, terminal_row_ids)
            )
            if can_try:
                appended = _try_append_result(
                    holder, conn, session_id=session_id, profile_home=profile_home,
                    session=session, lineage_ids=lineage_ids, after_row_id=after_row_id,
                    have_cursor=have_cursor, max_delta_rows=max_delta_rows,
                    tip_row_id=tip_row_id, reply_candidates=reply_candidates, msg_cols=msg_cols,
                    tool_preview_chars=tool_preview_chars,
                )
                if appended is not None and (
                    "state_meta" not in tables or not _has_unsettled_local_receipt(conn, session_id)
                ):
                    return appended
        return _read_baseline_result(
            holder, conn, session_id=session_id, profile_home=profile_home,
            session=session, lineage_ids=lineage_ids, clean=clean,
            tip_row_id=tip_row_id, reply_candidates=reply_candidates,
            baseline_limit=baseline_limit, include_compacted=include_compacted,
            delta_status="reset" if after_row_id is not None else None,
            tool_preview_chars=tool_preview_chars,
        )

    result = _in_one_read(holder, _read)
    if result.get("needs_legacy_baseline"):
        rows, has_more, next_cursor = get_messages_page(
            holder, session_id, include_compacted=include_compacted,
            limit=baseline_limit, latest=True, include_ancestors=True,
            tool_preview_chars=tool_preview_chars,
        )
        # The normal page is a later snapshot. Never pair it with the failed proof's metadata.
        result.update(rows=rows, has_more=has_more, next_cursor=next_cursor,
                      tip_row_id=None, reply_candidates=())
    return result


_ETAG_REQUIRED_TRIGGERS = frozenset({
    "messages_transcript_revision_update",
    "messages_display_revision_update",
})


def read_transcript_etag_probe(
    holder: StoreHolder,
    session_id: str,
    *,
    compute_fingerprint: bool = False,
) -> Optional[tuple[tuple[str, ...], Optional[tuple[Any, ...]]]]:
    """Return ``(lineage_ids, fingerprint_or_none)`` inside one read snapshot, or ``None`` if
    the session is missing or has any active lease, compression lock, admission, worker execution,
    or unsettled local queue receipt."""

    def _read(conn):
        tables = _table_names(conn)
        if "sessions" not in tables or "messages" not in tables:
            return None
        session = _session_row_on_conn(conn, session_id)
        if session is None:
            return None
        lineage = tuple(resume_chain_on_conn(holder, conn, session_id))
        if not lineage:
            return None
        now = time.time()
        for seg_id in lineage:
            if _has_active_execution_state(holder, conn, seg_id, tables, now):
                return None
            if "state_meta" in tables and _has_unsettled_local_receipt(conn, seg_id):
                return None

        if not compute_fingerprint:
            return (lineage, None)

        triggers = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name IN (?, ?)",
                tuple(_ETAG_REQUIRED_TRIGGERS),
            ).fetchall()
        }
        if not _ETAG_REQUIRED_TRIGGERS <= triggers:
            return (lineage, None)

        session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        needed_s = {
            "id", "parent_session_id", "started_at", "ended_at",
            "end_reason", "message_count", "transcript_revision",
        }
        needed_m = {
            "id", "session_id", "active", "compacted", "_compressed_summary",
            "display_order", "content", "timestamp",
        }
        if not (needed_s <= session_cols and needed_m <= msg_cols):
            return (lineage, None)

        marks = ",".join("?" for _ in lineage)
        rewind_expr = "COALESCE(rewind_count, 0)" if "rewind_count" in session_cols else "0"
        s_rows = conn.execute(
            f"SELECT id, parent_session_id, started_at, ended_at, end_reason, "
            f"COALESCE(message_count, 0), COALESCE(transcript_revision, 0), {rewind_expr} "
            f"FROM sessions WHERE id IN ({marks}) ORDER BY id",
            lineage,
        ).fetchall()
        sessions_sig = tuple(tuple(r) for r in s_rows)
        if len(sessions_sig) != len(set(lineage)):
            return None

        token_expr = "COALESCE(SUM(COALESCE(token_count, 0)), 0)" if "token_count" in msg_cols else "0"
        m_row = conn.execute(
            f"SELECT COUNT(*), COALESCE(MIN(id), 0), COALESCE(MAX(id), 0), COALESCE(SUM(id), 0), "
            f"COALESCE(SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN compacted = 1 THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN _compressed_summary = 1 THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(COALESCE(display_order, -1)), 0), "
            f"COALESCE(SUM(LENGTH(COALESCE(content, ''))), 0), "
            f"COALESCE(SUM(CAST(ROUND(COALESCE(timestamp, 0) * 1000) AS INTEGER)), 0), "
            f"{token_expr} "
            f"FROM messages WHERE session_id IN ({marks})",
            lineage,
        ).fetchone()
        if m_row is None:
            return None
        return (lineage, (sessions_sig, tuple(m_row)))

    return _in_one_read(holder, _read)
