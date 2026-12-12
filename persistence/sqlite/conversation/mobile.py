"""SQLite mobile projections. All reads borrow the caller's profile store."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, ContextManager, Generator, Mapping, Sequence

from persistence.conversation.mobile import HistoryPageCache, HistorySnapshot, MobileHistoryRow

from . import mobile_pages
from ._store.timeline import _snapshot
from .._backend import SQLiteStore
from .._schema_ddl import _RESET_CHILD_SQL, _sql_json_extract
from ._errors import refusals
from .mobile_history import history_snapshot
from ._store import compression
from ._store.launches import thread_parents
from ._store.sessions import _own_profile_name, _session_filter_where
from ._store.sql_common import _SQL_IN_WINDOW


class SQLiteMobileReads:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    def history_snapshot(self) -> ContextManager[HistorySnapshot]:
        return history_snapshot(self._store.holder())

    def canonical_chat(self, title: str) -> tuple[dict, dict, list[str]]:
        holder = self._store.holder()
        with refusals(holder), _snapshot(holder) as conn:
            rows = conn.execute("SELECT * FROM sessions WHERE title = ? LIMIT 2", (title,)).fetchall()
            if len(rows) != 1:
                raise ValueError("canonical absent or ambiguous")
            root = dict(rows[0])
            chain = compression._compression_lineage_on(holder, conn, root["id"])
            if not chain or chain[0] != root["id"]:
                raise ValueError("canonical root is not a compression root")
            tip = dict(conn.execute("SELECT * FROM sessions WHERE id = ?", (chain[-1],)).fetchone() or {})
        return root, tip, chain

    def history_page(self, tip_id: str, chain: Sequence[str], *, before: int, limit: int,
                     cache: HistoryPageCache) -> tuple[list[MobileHistoryRow], bool]:
        holder = self._store.holder()
        with refusals(holder):
            return mobile_pages.history_page(holder, tip_id, chain, before=before, limit=limit, cache=cache)

    def reply_heads(self, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        holder = self._store.holder()
        with refusals(holder):
            latest = holder._read_all(f"""
                WITH requested(session_id) AS (VALUES {','.join('(?)' for _ in ids)})
                SELECT m.session_id, m.id, m.timestamp, substr(m.content, 1, 1200) AS head
                FROM requested r JOIN messages m ON m.id = (
                    SELECT id FROM messages
                    WHERE session_id = r.session_id
                        AND role = 'assistant'
                        AND (active = 1 OR compacted = 1)
                        AND COALESCE(finish_reason, '') != 'tool_calls'
                        AND length(trim(COALESCE(content, ''), char(9)||char(10)||char(13)||' ')) > 0
                    ORDER BY id DESC LIMIT 1)
            """, ids)
            return {r["session_id"]: dict(r) for r in latest}

    def destination_chains(self, stored_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        if not stored_ids:
            return {}
        holder = self._store.holder()
        with refusals(holder):
            fork = f"""COALESCE({_sql_json_extract('s.model_config', '$._branched_from')}, '') = s.parent_session_id
                OR COALESCE({_sql_json_extract('s.model_config', '$._delegate_from')}, '') = s.parent_session_id
                OR ({_RESET_CHILD_SQL.format(a='s')}) OR COALESCE(s.source, '') = 'tool'"""
            step = compression._CHAIN_STEP_SQL.replace('parent.id = ?', 'parent.id = c.id')
            rows = holder._read_all(f"""
                WITH RECURSIVE requested(key) AS (VALUES {','.join('(?)' for _ in stored_ids)}),
                ancestors(key,id,depth) AS (
                    SELECT key,s.id,0 FROM requested JOIN sessions s ON s.id=key
                    UNION ALL
                    SELECT a.key,p.id,a.depth+1 FROM ancestors a
                    JOIN sessions s ON s.id=a.id JOIN sessions p ON p.id=s.parent_session_id
                    WHERE p.end_reason='compression' AND NOT ({fork}) AND a.depth < {compression._CHAIN_CAP}
                ), roots(key,id) AS (
                    SELECT key,id FROM ancestors a WHERE depth < {compression._CHAIN_CAP}
                        AND depth=(SELECT MAX(depth) FROM ancestors b WHERE b.key=a.key)
                ), chain(key,id,depth) AS (
                    SELECT key,id,0 FROM roots
                    UNION ALL
                    SELECT c.key,child.id,c.depth+1 FROM chain c
                    JOIN sessions child ON child.id=({step}) WHERE c.depth < {compression._CHAIN_CAP}
                )
                SELECT c.key,c.depth,s.id,s.title,s.last_read_at,
                       original.title AS input_title FROM chain c JOIN sessions s ON s.id=c.id
                JOIN sessions original ON original.id=c.key ORDER BY c.key,c.depth
            """, list(stored_ids))
            grouped = {}
            for row in rows:
                grouped.setdefault(row['key'], []).append(dict(row))
            return {key: chain for key, chain in grouped.items() if chain[-1]["depth"] < compression._CHAIN_CAP}

    def thread_parents(self, lineages: Mapping[str, Sequence[str]]) -> Mapping[str, str]:
        holder = self._store.holder()
        with refusals(holder):
            return thread_parents(holder, _own_profile_name(holder) or "default", lineages)

    @contextmanager
    def widget_snapshot(self) -> Generator[None, None, None]:
        # A private read-only holder has one connection. Keep its transaction across nested
        # listing reads, but release its non-reentrant lock while those reads run.
        if not self._store.read_only:
            raise ValueError("widget snapshot requires a dedicated reader")
        holder = self._store.holder()
        with refusals(holder):
            with holder._read_ctx() as conn:
                began = not conn.in_transaction
                if began:
                    conn.execute("BEGIN")
            try:
                yield
            finally:
                if began:
                    with holder._read_ctx() as conn:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")

    def widget_signature(self) -> tuple[tuple[Any, ...], ...]:
        holder = self._store.holder()
        with refusals(holder):
            clauses, params = _session_filter_where(exclude_children=True)
            clauses.append("s.hidden = 0")
            # Metadata and indexed timestamp/reply-head seeks, never previews or reply grouping.
            # Include linked segments (even hidden ones) because reply/local-lineage
            # projection can depend on them. UNION also bounds malformed cycles.
            rows = holder._read_all(f"""
                WITH RECURSIVE members(id) AS (
                    SELECT s.id FROM sessions s WHERE {' AND '.join(clauses)}
                    UNION
                    SELECT s.id FROM sessions s JOIN members m ON s.parent_session_id = m.id
                    WHERE {_sql_json_extract('s.model_config', '$._delegate_from')} IS NULL
                      AND COALESCE(s.source, '') != 'tool'
                    UNION
                    SELECT s.parent_session_id FROM sessions s JOIN members m ON s.id = m.id
                    WHERE s.parent_session_id IS NOT NULL
                )
                SELECT s.id, s.parent_session_id, s.source, s.session_key, s.user_id,
                       s.model_config, s.started_at, s.ended_at, s.end_reason, s.title,
                       s.archived, s.hidden, s.last_read_at, s.last_activity_at,
                       s.message_count, s.transcript_revision,
                       (SELECT MAX(m.timestamp) FROM messages m INDEXED BY idx_messages_session
                        WHERE m.session_id = s.id AND m.timestamp {_SQL_IN_WINDOW}),
                       reply.id, reply.timestamp
                FROM sessions s JOIN members m ON m.id = s.id
                LEFT JOIN messages reply ON reply.id = (
                    SELECT r.id FROM messages r WHERE r.session_id = s.id AND r.role = 'assistant'
                      AND (r.active = 1 OR r.compacted = 1)
                      AND COALESCE(r.finish_reason, '') != 'tool_calls'
                      AND length(trim(COALESCE(r.content, ''), char(9)||char(10)||char(13)||' ')) > 0
                    ORDER BY r.id DESC LIMIT 1)
                ORDER BY s.id
            """, params)
            return tuple(tuple(row) for row in rows)
