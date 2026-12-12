"""One Hermex search or window read on the profile's existing snapshot connection."""

from __future__ import annotations

from contextlib import contextmanager
import json
import re
import sqlite3
from threading import Event
from typing import Any, Callable, Generator, Sequence

from persistence.conversation.mobile import HistoryInterrupted
from persistence.conversation.sessions import INTERNAL_LISTING_SOURCES

from .._holder import StoreHolder
from ._errors import refusals
from ._store import hermex_search_pages
from ._store.compression import _compression_lineage_on
from ._store.identity import _stable_tool_key
from ._store.messages import _display_dedupe_key, _row_to_message_dict
from ._store.messages_sql import DISPLAY_VISIBLE_SQL
from ._store.search import _flatten_text, _sanitize_fts5_query
from ._store.timeline import _snapshot


@contextmanager
def history_snapshot(holder: StoreHolder) -> Generator[SQLiteHistorySnapshot, None, None]:
    with refusals(holder), _snapshot(holder) as conn:
        try:
            yield SQLiteHistorySnapshot(holder, conn)
        except sqlite3.OperationalError as exc:
            if str(exc) == "interrupted":
                raise HistoryInterrupted() from exc
            raise


def lineage_rows_sql(db, conn, chain):
    """Native SQLite identities for legacy rows, durable display order when indexed."""
    slots = ','.join('?' for _ in chain)
    indexed = conn.execute(
        f"SELECT 1 FROM messages WHERE session_id IN ({slots}) AND (active=1 OR compacted=1) "
        "AND (display_identity IS NULL OR display_order IS NULL) LIMIT 1", chain).fetchone() is None
    if indexed:
        return f"""WITH display_rows AS (
            SELECT COALESCE(MAX(CASE WHEN active=1 THEN id END), MAX(id)) AS row_id,
                   MIN(display_order) AS logical_id FROM messages
            WHERE session_id IN ({slots}) AND (active=1 OR compacted=1){DISPLAY_VISIBLE_SQL}
            GROUP BY display_identity)"""
    _register_lineage_functions(db, conn)
    return f"""WITH normalized AS (
        SELECT id, active, role, content, timestamp, tool_call_id, tool_calls, tool_name,
               display_kind, display_metadata,
               CASE WHEN role='assistant' AND tool_calls IS NOT NULL
                    THEN hermex_stable_calls(tool_calls) END AS stable_calls
        FROM messages WHERE session_id IN ({slots}) AND (active=1 OR compacted=1){DISPLAY_VISIBLE_SQL}
    ), identities AS (
        SELECT id, active, MIN(id) OVER identity AS logical_id,
               ROW_NUMBER() OVER (identity ORDER BY active DESC, id DESC) AS preference
        FROM normalized
        WINDOW identity AS (PARTITION BY role,
            CASE WHEN stable_calls IS NOT NULL THEN NULL
                 WHEN role='user' THEN hermex_user_content(content, display_kind, display_metadata) ELSE content END,
            timestamp, tool_call_id, COALESCE(stable_calls, tool_calls), tool_name)
    ), display_rows AS (SELECT id AS row_id, logical_id FROM identities WHERE preference=1)"""


def _register_lineage_functions(db, conn):
    def stable_calls(calls):
        key = _stable_tool_key({"role": "assistant", "tool_calls": calls,
                                "timestamp": None, "tool_call_id": None, "tool_name": None})
        return json.dumps(key[4]) if key is not None else None

    def user_content(content, kind, metadata):
        return _display_dedupe_key(db, {"role": "user", "content": content, "display_kind": kind,
            "display_metadata": metadata, "timestamp": None, "tool_call_id": None,
            "tool_calls": None, "tool_name": None})[1]

    conn.create_function("hermex_stable_calls", 1, stable_calls, deterministic=True)
    conn.create_function("hermex_user_content", 3, user_content, deterministic=True)


class SQLiteHistorySnapshot:
    def __init__(self, holder: StoreHolder, conn: sqlite3.Connection) -> None:
        self._holder = holder
        self._conn = conn

    def owned_lineage(self, session_id: str, profile: str) -> list[str]:
        chain = _compression_lineage_on(self._holder, self._conn, session_id)
        if session_id not in chain:
            raise ValueError("session unavailable")
        for sid in chain:
            row = self._conn.execute("SELECT profile_name, source FROM sessions WHERE id=?", (sid,)).fetchone()
            if (not row or row["profile_name"] not in (None, profile)
                    or str(row["source"] or "").strip().lower() in INTERNAL_LISTING_SOURCES):
                raise ValueError("session unavailable")
        return chain

    def generation_data(self, chain: Sequence[str]) -> list[Any]:
        slots = ','.join('?' for _ in chain)
        rows = self._conn.execute(
            f"SELECT session_id, MAX(id), SUM(active=0 AND compacted=0) FROM messages "
            f"WHERE session_id IN ({slots}) GROUP BY session_id", chain).fetchall()
        ends = self._conn.execute(f"SELECT id,end_reason FROM sessions WHERE id IN ({slots}) ORDER BY id", chain).fetchall()
        return [chain, [list(r) for r in rows], [list(r) for r in ends]]

    def lineage_rows(self, chain: Sequence[str]) -> list[dict[str, int]]:
        sql = lineage_rows_sql(self._holder, self._conn, chain)
        return [dict(row) for row in self._conn.execute(
            sql + "SELECT row_id, logical_id FROM display_rows ORDER BY logical_id", chain)]

    def messages(self, ids: Sequence[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        slots = ",".join("?" for _ in ids)
        rows = self._conn.execute(f"SELECT * FROM messages WHERE id IN ({slots})", ids)
        by_id = {row["id"]: row for row in rows}
        return [
            _row_to_message_dict(self._holder, by_id[key], warn_context="Hermex window", summary_flag=True)
            for key in ids
        ]

    def metadata_ids(self, query: str, offset: int, limit: int) -> list[str]:
        pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE (id LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\') "
            "ORDER BY id LIMIT ? OFFSET ?", (pattern, pattern, limit, offset),
        )
        return [row["id"] for row in rows]

    def high_water(self) -> int:
        return self._conn.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]

    def replaced(self) -> bool:
        return self._holder._db_file_was_replaced()

    def cancel_when(self, check: Callable[[], bool] | None) -> None:
        self._conn.set_progress_handler(check, 1000 if check else 0)

    def search_text(self, content: Any) -> str:
        return _flatten_text(content)

    def search_prefix(self, query: str) -> str:
        return _sanitize_fts5_query(" ".join(
            token if token.startswith('"') or token.endswith("*") or token.upper() in {"AND", "OR", "NOT"}
            else token + "*" for token in re.findall(r'"[^"]*"|\S+', query.strip())))

    def candidates(
        self, prefix: str, chain: Sequence[str] | None, after: int, high_water: int,
        *, deadline: float, cancelled: Event, batch: int,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        try:
            hits, examined, exhausted = hermex_search_pages.candidates(
                self._holder, self._conn, prefix, chain, after, high_water,
                deadline=deadline, cancelled=cancelled, batch=batch,
            )
        except sqlite3.OperationalError as exc:
            if str(exc) == "interrupted":
                raise HistoryInterrupted() from exc
            raise
        return [dict(hit) for hit in hits], examined, exhausted
