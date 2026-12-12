"""Small activity projections on existing read-only connections, including pre-migration stores."""

from __future__ import annotations

from functools import cached_property
import sqlite3
from typing import Any, Sequence

from .._schema_ddl import _non_continuation_child_sql, _sql_json_extract


class SQLiteMobileActivity:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection

    def lineages(self, ids: Sequence[str]) -> dict[str, list[str]]:
        if not ids:
            return {}
        sql = """
            WITH RECURSIVE roots(root) AS (VALUES {}),
            ancestors(root,id) AS (
                SELECT root,root FROM roots
                UNION
                SELECT a.root,parent.id FROM ancestors a
                JOIN sessions child ON child.id=a.id
                JOIN sessions parent ON parent.id=child.parent_session_id
                WHERE parent.end_reason='compression'
                {continuation}
            ),
            descendants(root,id) AS (
                SELECT root,root FROM roots
                UNION
                SELECT d.root,child.id FROM descendants d
                JOIN sessions parent ON parent.id=d.id
                JOIN sessions child ON child.parent_session_id=parent.id
                WHERE parent.end_reason='compression'
                {continuation}
            )
            SELECT root,id FROM ancestors UNION SELECT root,id FROM descendants
        """.format(','.join('(?)' for _ in ids),
                   continuation=_non_continuation_child_sql('child.', 'parent.id'))
        parents = {sid: [] for sid in ids}
        for root, member in self._conn.execute(sql, ids):
            parents[root].append(member)
        return parents

    @cached_property
    def _has_hidden(self) -> bool:
        return any(row[1] == "hidden" for row in self._conn.execute("PRAGMA table_info(sessions)"))

    def last_chat_activity(self, excluded_sources: Sequence[str]) -> Any:
        hidden_filter = " AND hidden=0" if self._has_hidden else ""
        row = self._conn.execute(f"""WITH RECURSIVE bots(id) AS (
            SELECT id FROM sessions WHERE title='Bot Chat'
            UNION SELECT s.id FROM sessions s JOIN bots b ON s.parent_session_id=b.id)
            SELECT MAX(COALESCE(last_activity_at,started_at)) AS stamp FROM sessions
            WHERE archived=0{hidden_filter} AND lower(trim(COALESCE(source,''))) NOT IN ({','.join('?' for _ in excluded_sources)})
            AND COALESCE({_sql_json_extract('model_config', '$._delegate_from')}, '') = ''
            AND id NOT IN (SELECT id FROM bots)""", excluded_sources).fetchone()
        return row[0]

    def session_summary(self, session_id: str | None) -> dict[str, Any] | None:
        hidden_column = "hidden" if self._has_hidden else "0 AS hidden"
        cursor = self._conn.execute(
            f"SELECT id,title,source,archived,model_config,{hidden_column} FROM sessions WHERE id=?",
            (session_id,),
        )
        row = cursor.fetchone()
        return None if row is None else {column[0]: value for column, value in zip(cursor.description, row)}

    def in_bot_lineage(self, session_id: str) -> bool:
        return self._conn.execute("""WITH RECURSIVE ancestors(id,parent_session_id,title) AS (
            SELECT id,parent_session_id,title FROM sessions WHERE id=?
            UNION SELECT s.id,s.parent_session_id,s.title FROM sessions s
            JOIN ancestors a ON s.id=a.parent_session_id)
            SELECT 1 FROM ancestors WHERE title='Bot Chat' LIMIT 1""", (session_id,)).fetchone() is not None
