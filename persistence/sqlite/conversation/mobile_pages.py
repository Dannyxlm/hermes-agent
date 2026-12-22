"""Mobile history generation selection and bounded transcript reconstruction."""
from __future__ import annotations

from typing import Sequence

from session_rules import turns
from persistence.conversation.mobile import HistoryPageCache, MobileHistoryRow

from .._holder import StoreHolder
from ._store.messages import (
    _decode_content, _decode_display_metadata, _display_identity, _encode_content, _rows_to_conversation,
)


def _content_key(role, content, kind, metadata):
    if role == "user":
        handoff, live = turns.split_user_originated_turn({"role": role, "content": _decode_content(content),
            "display_kind": kind, "display_metadata": _decode_display_metadata(metadata)})
        if handoff is not None and live is not None:
            return _encode_content(live.get("content"))
    return content


def _identity_key(role, content, timestamp, call_id, calls, tool_name, kind, metadata):
    return _display_identity((role, _content_key(role, content, kind, metadata),
                                 timestamp, call_id, calls, tool_name))


def _candidates(conn, chain):
    slots = ",".join("?" for _ in chain)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(messages)')}
    if 'display_identity' in columns:
        need_compute = "(display_identity IS NULL OR (role = 'assistant' AND tool_calls IS NOT NULL))"
        candidates = conn.execute(f"""
            SELECT id, active,
                   CASE WHEN role = 'assistant' AND tool_calls IS NOT NULL THEN NULL ELSE display_identity END,
                   CASE WHEN {need_compute} THEN role ELSE NULL END,
                   CASE WHEN {need_compute} THEN content ELSE NULL END,
                   CASE WHEN {need_compute} THEN timestamp ELSE NULL END,
                   CASE WHEN {need_compute} THEN tool_call_id ELSE NULL END,
                   CASE WHEN {need_compute} THEN tool_calls ELSE NULL END,
                   CASE WHEN {need_compute} THEN tool_name ELSE NULL END,
                   CASE WHEN {need_compute} THEN display_kind ELSE NULL END,
                   CASE WHEN {need_compute} THEN display_metadata ELSE NULL END
            FROM messages
            WHERE session_id IN ({slots}) AND (active = 1 OR compacted = 1)
            ORDER BY id ASC
        """, (*chain,)).fetchall()
    else:
        candidates = conn.execute(f"""
            SELECT id, active, NULL, role, content, timestamp, tool_call_id,
                   tool_calls, tool_name, display_kind, display_metadata
            FROM messages
            WHERE session_id IN ({slots}) AND (active = 1 OR compacted = 1)
            ORDER BY id ASC
        """, (*chain,)).fetchall()
    return candidates


def _representatives(candidates, before, limit):
    # Earliest position, newest active copy if present, newest copy of any kind.
    groups: dict[object, tuple[int, int | None, int]] = {}
    for row_id, active, stored_ident, role, content, timestamp, call_id, calls, tool_name, kind, metadata in candidates:
        ident = stored_ident if stored_ident is not None else _identity_key(
            role, content, timestamp, call_id, calls, tool_name, kind, metadata)
        first, live, last = groups.get(ident, (row_id, None, row_id))
        if active == 1 and (live is None or row_id > live):
            live = row_id
        groups[ident] = (min(first, row_id), live, max(last, row_id))

    return sorted(
        ((live if live is not None else last, first)
         for first, live, last in groups.values() if first < before),
        key=lambda pair: pair[1], reverse=True)[:limit + 1]


def history_page(db: StoreHolder, tip_id: str, chain: Sequence[str], *, before: int, limit: int,
                 cache: HistoryPageCache) -> tuple[list[MobileHistoryRow], bool]:
    # Stored identities avoid reading every content blob. Mobile historically keys
    # assistant tool calls by their payload (not stable call IDs); compute missing/tool-call
    # identities in Python batch after SQLite returns rows (zero SQLite UDF / per-row GIL).
    page_key = (tip_id, tuple(chain), before, limit)
    with db._read_ctx() as conn:
        token, rows = None, None
        if not conn.in_transaction:
            token, rows = cache.lookup(db.db_path, db._db_file_identity, page_key)
        if rows is None:
            selected_pairs = _representatives(_candidates(conn, chain), before, limit)
            if not selected_pairs:
                rows = []
            else:
                values_sql = ",".join("(?,?)" for _ in selected_pairs)
                flat_params = [val for pair in selected_pairs for val in pair]
                rows = conn.execute(f"""
                    WITH page(id, logical_id) AS (VALUES {values_sql})
                    SELECT chosen.*, page.logical_id FROM page
                    JOIN messages chosen ON chosen.id = page.id
                    ORDER BY page.logical_id DESC
                """, flat_params).fetchall()
            if token is not None and not conn.in_transaction:
                cache.publish(token, page_key, rows)
    result = []
    for row in reversed(rows[:limit]):
        history = _rows_to_conversation(db, [row], session_id=tip_id, include_ancestors=False,
                                        repair_alternation=False, include_row_ids=True)
        result.append(MobileHistoryRow(
            row_id=row["id"], logical_id=row["logical_id"], role=row["role"],
            display_kind=row["display_kind"], history=history, timestamp=row["timestamp"],
            tool_call_id=row["tool_call_id"],
            tool_content=_decode_content(row["content"]) if row["role"] == "tool" else None,
        ))
    return result, len(rows) > limit
