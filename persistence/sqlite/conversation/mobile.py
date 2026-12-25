"""SQLite mobile projections. All reads borrow the caller's profile store."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, ContextManager, Generator, Mapping, Sequence

from persistence.conversation.mobile import HistoryPageCache, HistorySnapshot, ListJournal, MobileHistoryRow

from . import mobile_pages
from ._store.timeline import _snapshot
from .._backend import SQLiteStore
from .. import _session_changes as journal
from .._schema_ddl import _RESET_CHILD_SQL, _sql_json_extract
from ._errors import refusals
from .mobile_history import history_snapshot
from ._store import compression
from ._store.launches import thread_parents
from ._store.sessions import _delegate_from_json, _own_profile_name, _session_filter_where
from ._store.sql_common import _SQL_IN_WINDOW

_WIDGET_SIG_MAX_ENTRIES = 32
_WIDGET_SIG_LOCK = threading.Lock()
_WIDGET_SIG_CACHE: OrderedDict[str, _WidgetSigEntry] = OrderedDict()

_MSG_CHECKSUM_EXPR = (
    "COALESCE(SUM(CASE WHEN typeof(timestamp) IN ('integer', 'real') "
    "THEN CAST(ROUND(timestamp * 1000.0) AS INTEGER) % 1000000007 ELSE 0 END), 0)"
)


@dataclass(frozen=True)
class _WidgetSigEntry:
    data_version: tuple[Any, ...]
    msg_count: int
    max_msg_id: int
    msg_ts_checksum: int
    session_revs: dict[str, tuple[Any, Any]]
    msg_stats_by_session: dict[str, tuple[Any, Any, Any]]
    signature: tuple[tuple[Any, ...], ...]


def clear_widget_signature_cache(db_path: Path | str | None = None) -> None:
    """Drop cached widget signatures (all stores or one resolved *db_path*)."""
    with _WIDGET_SIG_LOCK:
        if db_path is None:
            _WIDGET_SIG_CACHE.clear()
        else:
            try:
                key = str(Path(db_path).resolve())
            except OSError:
                key = str(db_path)
            _WIDGET_SIG_CACHE.pop(key, None)


def _data_version_token(db_path: Path | str | None) -> tuple[Any, ...] | None:
    if not db_path:
        return None
    try:
        from hermes_cli.sqlite_safe_read import sqlite_data_version_token

        return sqlite_data_version_token(db_path)
    except Exception:  # health: allow BLE001 -- fallback to uncached read if probe unavailable
        return None


def _fetch_message_stats_for_sessions(
    holder: Any, session_ids: Sequence[str]
) -> dict[str, tuple[Any, Any, Any]]:
    if not session_ids:
        return {}
    result: dict[str, tuple[Any, Any, Any]] = {}
    ids = list(session_ids)
    # Chunk to stay well under SQLite's parameter limit.
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        rows = holder._read_all(f"""
            WITH requested(id) AS (VALUES {','.join('(?)' for _ in chunk)})
            SELECT req.id,
                   (SELECT MAX(m.timestamp) FROM messages m INDEXED BY idx_messages_session
                    WHERE m.session_id = req.id AND m.timestamp {_SQL_IN_WINDOW}),
                   reply.id, reply.timestamp
            FROM requested req
            LEFT JOIN messages reply ON reply.id = (
                SELECT r.id FROM messages r WHERE r.session_id = req.id AND r.role = 'assistant'
                  AND (r.active = 1 OR r.compacted = 1)
                  AND COALESCE(r.finish_reason, '') != 'tool_calls'
                  AND length(trim(COALESCE(r.content, ''), char(9)||char(10)||char(13)||' ')) > 0
                ORDER BY r.id DESC LIMIT 1)
        """, chunk)
        for row in rows:
            result[row[0]] = (row[1], row[2], row[3])
    return result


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
                    # Pin the WAL read snapshot immediately so subsequent cached signature
                    # hits and listing_rows() share one consistent SQLite cut.
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            try:
                yield
            finally:
                if began:
                    with holder._read_ctx() as conn:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")

    def list_journal(self, after: int | None) -> ListJournal | None:
        holder = self._store.holder()
        with refusals(holder), holder._read_ctx() as conn:
            identity = holder._db_file_identity
            if not identity or not journal.journal_available(conn):
                return None
            low, high = journal.journal_window(conn)
            changes = None
            if after is not None and low - 1 <= after <= high:
                changes = {}
                # The journal contains ids only. A deleted id could have been a
                # compression tip whose untouched root must become visible again.
                for sid, source, parent, delegated, missing in conn.execute(f"""
                    SELECT j.session_id, s.source, s.parent_session_id,
                           {_delegate_from_json('s.model_config')} IS NOT NULL, s.id IS NULL
                    FROM (SELECT DISTINCT session_id FROM {journal.TABLE} WHERE seq > ?) j
                    LEFT JOIN sessions s ON s.id = j.session_id
                """, (after,)):
                    if missing:
                        changes = None
                        break
                    changes[sid] = (source, bool(parent), bool(delegated))
            return ListJournal(identity, low, high, changes)

    def widget_signature(self) -> tuple[tuple[Any, ...], ...]:
        holder = self._store.holder()
        db_path = getattr(holder, "db_path", None)
        cache_key = str(Path(db_path).resolve()) if db_path else None
        dv_before = _data_version_token(db_path)
        cached: _WidgetSigEntry | None = None
        if cache_key is not None:
            with _WIDGET_SIG_LOCK:
                cached = _WIDGET_SIG_CACHE.get(cache_key)
                if dv_before is not None and cached is not None and cached.data_version == dv_before:
                    _WIDGET_SIG_CACHE.move_to_end(cache_key)
                    return cached.signature

        with refusals(holder):
            clauses, params = _session_filter_where(exclude_children=True, settled="exclude")
            clauses.append("s.hidden = 0")
            # Metadata-only member scan (no per-session message subqueries).
            session_rows = holder._read_all(f"""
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
                       s.message_count, s.transcript_revision, s.settled
                FROM sessions s JOIN members m ON m.id = s.id
                ORDER BY s.id
            """, params)

            agg = holder._read_one(
                f"SELECT COUNT(*), COALESCE(MAX(id), 0), {_MSG_CHECKSUM_EXPR} FROM messages"
            )
            msg_count = int(agg[0]) if agg else 0
            max_msg_id = int(agg[1]) if agg else 0
            msg_ts_checksum = int(agg[2]) if agg else 0

            member_ids = [row[0] for row in session_rows]
            member_id_set = set(member_ids)
            session_revs = {row[0]: (row[14], row[15]) for row in session_rows}
            msg_stats: dict[str, tuple[Any, Any, Any]] | None = None

            if cached is not None:
                stale_member_ids = [
                    sid for sid in member_ids
                    if sid not in cached.msg_stats_by_session
                    or cached.session_revs.get(sid) != session_revs[sid]
                ]
                if (
                    msg_count == cached.msg_count
                    and max_msg_id == cached.max_msg_id
                    and msg_ts_checksum == cached.msg_ts_checksum
                ):
                    msg_stats = {
                        sid: cached.msg_stats_by_session[sid]
                        for sid in member_ids
                        if sid in cached.msg_stats_by_session
                    }
                    if stale_member_ids:
                        msg_stats.update(_fetch_message_stats_for_sessions(holder, stale_member_ids))
                elif msg_count >= cached.msg_count and max_msg_id >= cached.max_msg_id:
                    delta = holder._read_one(
                        f"SELECT COUNT(*), {_MSG_CHECKSUM_EXPR} FROM messages WHERE id > ?",
                        (cached.max_msg_id,),
                    )
                    appended_count = int(delta[0]) if delta else 0
                    appended_checksum = int(delta[1]) if delta else 0
                    if (
                        appended_count == msg_count - cached.msg_count
                        and appended_checksum == msg_ts_checksum - cached.msg_ts_checksum
                    ):
                        touched = holder._read_all(
                            "SELECT DISTINCT session_id FROM messages WHERE id > ?",
                            (cached.max_msg_id,),
                        )
                        dirty_ids = [
                            row[0] for row in touched if row[0] in member_id_set
                        ]
                        if stale_member_ids:
                            dirty_set = set(dirty_ids)
                            dirty_ids.extend(sid for sid in stale_member_ids if sid not in dirty_set)
                        msg_stats = {
                            sid: cached.msg_stats_by_session[sid]
                            for sid in member_ids
                            if sid in cached.msg_stats_by_session
                        }
                        if dirty_ids:
                            msg_stats.update(_fetch_message_stats_for_sessions(holder, dirty_ids))

            if msg_stats is None:
                msg_stats = _fetch_message_stats_for_sessions(holder, member_ids)

            signature = tuple(
                (*tuple(row), *msg_stats.get(row[0], (None, None, None)))
                for row in session_rows
            )

        if cache_key is not None and dv_before is not None:
            dv_after = _data_version_token(db_path)
            if dv_after == dv_before:
                entry = _WidgetSigEntry(
                    data_version=dv_before,
                    msg_count=msg_count,
                    max_msg_id=max_msg_id,
                    msg_ts_checksum=msg_ts_checksum,
                    session_revs=session_revs,
                    msg_stats_by_session=msg_stats,
                    signature=signature,
                )
                with _WIDGET_SIG_LOCK:
                    _WIDGET_SIG_CACHE[cache_key] = entry
                    _WIDGET_SIG_CACHE.move_to_end(cache_key)
                    while len(_WIDGET_SIG_CACHE) > _WIDGET_SIG_MAX_ENTRIES:
                        _WIDGET_SIG_CACHE.popitem(last=False)

        return signature
