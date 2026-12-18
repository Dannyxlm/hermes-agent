"""Session counts, empty-session sweep, and birth read-tracking helpers."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.core import _delete_unreferenced_system_prompts
from persistence.sqlite.conversation._store.sql_common import (
    _id_chunks,
    _not_pinned_sql,
    _placeholders as _session_ids_placeholders,
)


def session_count(
    holder: StoreHolder, source: str | None = None, sources: list[str] | None = None, cwd_prefix: str | None = None,
    min_message_count: int = 0, include_archived: bool = False, archived_only: bool = False,
    exclude_children: bool = False, exclude_sources: list[str] | None = None, include_subagents: bool = False,
    local_created_sources: Sequence[str] | None = None, exclude_threads: bool = False,
    settled: str = "include",
) -> int:
    """Count sessions with list_sessions_rich's filters so a paired "load more" total matches."""
    from .sessions import _own_profile_name, _session_filter_where, _where_sql

    where_clauses, params = _session_filter_where(
        exclude_children=exclude_children, source=source, sources=sources,
        exclude_sources=exclude_sources, cwd_prefix=cwd_prefix, min_message_count=min_message_count,
        archived_only=archived_only, include_archived=include_archived, include_subagents=include_subagents,
        local_created_sources=local_created_sources,
        thread_profile=(_own_profile_name(holder) or "default") if exclude_threads else None,
        settled=settled,
    )
    if exclude_children:
        from .local import exclude_superseded_segments
        exclude_superseded_segments(holder, where_clauses, params)
    row = holder._read_one(f"SELECT COUNT(*) FROM sessions s{_where_sql(where_clauses, ' ')}", params)
    return int(row[0]) if row is not None else 0


def session_count_ge(holder: StoreHolder, n: int = 1) -> bool:
    """At least N sessions exist (archived included); LIMIT short-circuits session_count()'s scan."""
    return len(holder._read_all("SELECT 1 FROM sessions LIMIT ?", (n,))) >= n


def session_count_by_source(
    holder: StoreHolder, *, include_archived: bool = False, archived_only: bool = False,
    exclude_children: bool = False,
) -> dict[str, int]:
    """``{source: count}`` via one GROUP BY; ``exclude_children`` mirrors listing visibility."""
    from .sessions import _session_filter_where, _where_sql

    where_clauses, params = _session_filter_where(
        exclude_children=exclude_children, archived_only=archived_only,
        include_archived=include_archived,
    )
    if exclude_children:
        from .local import exclude_superseded_segments
        exclude_superseded_segments(holder, where_clauses, params)
    with holder._read_ctx() as conn:
        if holder._conn is None:
            raise RuntimeError("SessionDB connection is closed")
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(s.source, ''), 'cli') AS source, COUNT(*) AS count "
            f"FROM sessions s{_where_sql(where_clauses, ' ')} "
            "GROUP BY COALESCE(NULLIF(s.source, ''), 'cli') ORDER BY count DESC", params,
        ).fetchall()
    return {str(row["source"]): int(row["count"] or 0) for row in rows}


_EMPTY_SESSION_WHERE = (
    "message_count = 0 AND ended_at IS NOT NULL AND archived = 0 AND NOT EXISTS ("
    "SELECT 1 FROM messages WHERE messages.session_id = sessions.id)"
)


# The delete-empty sweep's rows: a pinned chat is kept even while empty, as every bulk prune keeps it.
_EMPTY_SWEEP_WHERE = f"{_EMPTY_SESSION_WHERE} AND {_not_pinned_sql('sessions')}"


def count_empty_sessions(holder: StoreHolder) -> int:
    """Count of empty, ended, non-archived, unpinned sessions; ended_at guards a fresh session's first message."""
    row = holder._read_one(f"SELECT COUNT(*) FROM sessions WHERE {_EMPTY_SWEEP_WHERE}")
    return int(row[0]) if row is not None else 0


def delete_empty_sessions(
    holder: StoreHolder, sessions_dir: Optional[Path] = None, *, media_root: str,
) -> tuple[str, ...]:
    """Delete every empty, ended, non-archived, unpinned session in one transaction, orphaning (not
    cascading) children; transcript files are swept too."""
    removed_ids: list[str] = []

    def _do(conn):
        session_ids = {row["id"] for row in conn.execute(
            f"SELECT id FROM sessions WHERE {_EMPTY_SWEEP_WHERE}"
        ).fetchall()}
        from persistence.sqlite.conversation._store.retirement import retire_prunable
        session_ids = retire_prunable(conn, sorted(session_ids), media_root=media_root)
        if not session_ids:
            return 0
        for chunk in _id_chunks(session_ids):
            ph = _session_ids_placeholders(chunk)
            conn.execute(f"UPDATE sessions SET parent_session_id = NULL WHERE parent_session_id IN ({ph})", chunk)
            # DELETE FROM messages: a row inserted between the SELECT and here
            # would otherwise dangle (clean FK state).
            conn.execute(f"DELETE FROM messages WHERE session_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM sessions WHERE id IN ({ph})", chunk)
            removed_ids.extend(chunk)
        _delete_unreferenced_system_prompts(conn)
        return len(session_ids)

    holder._execute_write(_do)
    return tuple(removed_ids)


def track_read_from_birth(holder: StoreHolder, session_id: str) -> None:
    """A chat created by a read-stamping client (phone, Desktop) is tracked from birth: ``0.0`` makes its
    first reply unread, where NULL (never tracked) would hide it from the Inbox. Never moves a watermark."""
    holder._write_sql("UPDATE sessions SET last_read_at = 0.0 WHERE id = ? AND last_read_at IS NULL", (session_id,))
