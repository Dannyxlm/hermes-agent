"""SQLite projection deltas and thread state on the caller's existing read connection."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from persistence.conversation.observation import Observation

from .._session_changes import SESSION_SIGNATURE_FIELDS, changed_ids, journal_available, journal_window
from ._store.compression import _CHAIN_CAP, _CHAIN_STEP_SQL, _CONTINUATION_WHERE_SQL, _SUBAGENT_CHILD_CLAUSE
from ._store.sessions import _delegate_from_json
from ._store.sql_common import _id_chunks, _placeholders
from ._store.terminal import RESULT_PREFIX, load_result


# Resolve even a stale continuation sibling from the conversation root, in a single read snapshot.
# Seed the requested id itself so a not-yet-recorded session remains its own singleton. One extra
# segment detects overflow (including a cycle) rather than silently changing the wake record's key.
# Each direction has one row per depth. SQLite's single MAX selects that unique row's id without a sort.
_THREAD_ROOT_SQL = f"""
    WITH RECURSIVE ancestors(id, depth) AS (
        VALUES (?, 1)
        UNION ALL
        SELECT parent.id, a.depth + 1 FROM ancestors a
        JOIN sessions child ON child.id = a.id
        JOIN sessions parent ON parent.id = child.parent_session_id
        WHERE {_CONTINUATION_WHERE_SQL}
        LIMIT {_CHAIN_CAP + 1}
    ), root(id) AS (
        SELECT id FROM (SELECT id, MAX(depth) AS deepest FROM ancestors)
        WHERE deepest <= {_CHAIN_CAP}
    )"""

_THREAD_FAMILY_SQL = _THREAD_ROOT_SQL + f""", family(id) AS (
        SELECT id FROM root
        UNION ALL
        SELECT child.id FROM family f
        JOIN sessions parent ON parent.id = f.id
        JOIN sessions child ON child.parent_session_id = parent.id
        WHERE {_CONTINUATION_WHERE_SQL}
        LIMIT {_CHAIN_CAP + 1}
    )
    SELECT id FROM family"""

_THREAD_TIP_SQL = _THREAD_ROOT_SQL + f""", path(id, depth) AS (
        SELECT id, 1 FROM root
        UNION ALL
        SELECT ({_CHAIN_STEP_SQL.replace("parent.id = ?", "parent.id = walk.id")}), walk.depth + 1
        FROM path walk WHERE walk.id IS NOT NULL
        LIMIT {_CHAIN_CAP + 1}
    )
    SELECT id FROM (SELECT id, MAX(depth) AS deepest FROM path WHERE id IS NOT NULL)
    WHERE deepest <= {_CHAIN_CAP}"""


class SQLiteSessionFileReads:
    def __init__(self, conn):
        self._conn = conn

    @contextmanager
    def projection_snapshot(self, previous: Observation | None):
        """Keep watermark, rows AND delegate classification in one SQLite snapshot.

        A pre-transaction data_version can cause one redundant pass on a racing
        commit, but never advance the watermark beyond the rows actually observed.
        """
        conn = self._conn
        conn.execute("BEGIN")
        try:
            yield _read_projection(conn, previous)
        finally:
            conn.rollback()

    def delegate_session_ids(self, ids: list, available: set) -> set:
        """Ids among ``ids`` that are delegated child runs (``_delegate_from`` marker): many inherit
        their parent's surface as ``source``, so only the marker tells them from a conversation."""
        if "model_config" not in available:
            return set()
        found = set()
        for chunk in _id_chunks(ids):
            found.update(row[0] for row in self._conn.execute(
                f"SELECT id FROM sessions WHERE id IN ({_placeholders(chunk)}) "
                f"AND {_delegate_from_json()} IS NOT NULL", chunk))
        return found

    def _thread_rows(self, sql: str, session_id: str):
        try:
            rows = self._conn.execute(sql, (session_id,)).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc) or "created_source" not in str(exc):
                raise
            # Read-only profiles from before created_source still have the explicit delegate marker.
            rows = self._conn.execute(sql.replace(_SUBAGENT_CHILD_CLAUSE, ""), (session_id,)).fetchall()
        if not rows or len(rows) > _CHAIN_CAP:
            raise RuntimeError("Compression lineage exceeds the safe depth limit")
        return rows

    def thread_lineage(self, session_id: str) -> frozenset:
        """Include all compression aliases so a busy sibling also holds off a wake."""
        return frozenset(row[0] for row in self._thread_rows(_THREAD_FAMILY_SQL, session_id))

    def thread_tip(self, session_id: str) -> str:
        """Deliver only to the tip selected by the store's normal compression step."""
        return self._thread_rows(_THREAD_TIP_SQL, session_id)[0][0]

    def committed_result(self, admission_id: str) -> dict:
        saved = self._conn.execute("SELECT value FROM state_meta WHERE key=?",
                             (RESULT_PREFIX + admission_id,)).fetchone()
        saved = load_result(saved[0]) if saved else None
        return saved["result"] if isinstance(saved, dict) and isinstance(saved.get("result"), dict) else {}

    def settled_at(self, admission_id: str) -> float | None:
        saved = self._conn.execute(
            "SELECT json_extract(value,'$._settled_at') FROM state_meta WHERE key=? AND json_valid(value)",
            (RESULT_PREFIX + admission_id,)).fetchone()
        return saved[0] if saved else None


def _read_projection(conn, previous: Observation | None):
    """DDL, retention gaps and older stores always require a complete read."""
    schema = conn.execute("PRAGMA schema_version").fetchone()[0]
    available = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    fields = tuple(field for field in SESSION_SIGNATURE_FIELDS if field in available)
    if not fields:
        return None, {}, set(), available
    journaled = "id" in fields and journal_available(conn)
    low, high = journal_window(conn) if journaled else (0, 0)
    ids = None
    if (journaled and previous is not None and previous.through is not None
            and previous.schema == schema and previous.fields == fields
            and low - 1 <= previous.through <= high):
        ids = changed_ids(conn, previous.through)
        if not ids:
            return previous, {}, set(), available
    observed = _read_rows(conn, fields, ids)
    removed = None if ids is None else ids - observed.keys()
    if ids is not None and previous is not None:
        # Stage modifications: a failed publication must not leave the retained
        # watermark/fingerprint ahead of its cursor observation.
        fingerprints = previous.fingerprints.copy()
        digest = previous.digest
        for sid in ids:
            digest ^= fingerprints.pop(sid, 0)
    else:
        fingerprints, digest = {}, 0
    for sid, (fingerprint, _values) in observed.items():
        fingerprints[sid] = fingerprint
        digest ^= fingerprint
    return Observation(schema, high if journaled else None, fields, fingerprints, digest), observed, removed, available


def _read_rows(conn, fields, ids):
    columns = ", ".join(fields)
    rows = []
    if ids is None:
        order = " ORDER BY id" if "id" in fields else ""
        rows = conn.execute(f"SELECT {columns} FROM sessions{order}").fetchall()
    else:
        for chunk in _id_chunks(sorted(ids)):
            rows.extend(conn.execute(f"SELECT {columns} FROM sessions WHERE id IN ({_placeholders(chunk)})", chunk))
    id_at = fields.index("id") if "id" in fields else None
    return {(row[id_at] if id_at is not None else i): (hash(tuple(row)), tuple(row)) for i, row in enumerate(rows)}
