"""SQLite projection deltas and thread state on the caller's existing read connection."""

from __future__ import annotations

from contextlib import contextmanager

from persistence.conversation.observation import Observation

from .._session_changes import SESSION_SIGNATURE_FIELDS, changed_ids, journal_available, journal_window
from ._store.compression import _CHAIN_STEP_SQL
from ._store.sessions import _delegate_from_json, _expand_compression_lineage_ids
from ._store.sql_common import _id_chunks, _placeholders
from ._store.terminal import RESULT_PREFIX, load_result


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

    def thread_lineage(self, session_id: str) -> frozenset:
        """The session plus its compression continuations, in both directions (one conversation)."""
        seen, frontier = {session_id}, [session_id]
        for _ in range(32):
            frontier = [sid for sid in _expand_compression_lineage_ids(self._conn, frontier) if sid not in seen]
            if not frontier:
                break
            seen.update(frontier)
        return frozenset(seen)


    def thread_tip(self, session_id: str) -> str:
        """The live end of a compression chain, walked forward with the store's own chain step
        (``SessionDB.get_compression_tip`` semantics) on this connection."""
        current, seen = session_id, {session_id}
        for _ in range(64):
            row = self._conn.execute(_CHAIN_STEP_SQL, (current,)).fetchone()
            if row is None or not row[0] or row[0] in seen:
                return current
            current = row[0]
            seen.add(current)
        return current

    def committed_result(self, admission_id: str) -> dict:
        saved = self._conn.execute("SELECT value FROM state_meta WHERE key=?",
                             (RESULT_PREFIX + admission_id,)).fetchone()
        saved = load_result(saved[0]) if saved else None
        return saved["result"] if isinstance(saved, dict) and isinstance(saved.get("result"), dict) else {}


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
