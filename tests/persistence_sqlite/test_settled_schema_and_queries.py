"""U1 contract tests: settled schema migration, 5 propagation tuples, compression copy, archive clear & keyset queries."""

from __future__ import annotations

import sqlite3
import time

from persistence.conversation.sessions import SessionCountQuery, SessionOrder, SessionQuery, SessionWindow
from persistence.housekeeping.maintenance import (
    SESSION_PROJECTION_FIELDS,
    SESSIONS_LIST_REVISION_KEY,
    SESSIONS_STRUCTURE_REVISION_KEY,
)
from persistence.sqlite._schema import declared_schema_drift
from persistence.sqlite._schema_ddl import SCHEMA_SQL, _STRUCTURE_PLACEMENT_COLUMNS
from persistence.sqlite._session_changes import SESSION_SIGNATURE_FIELDS, changed_ids, journal_window
from persistence.sqlite.conversation._store.compression import publish_compression_child
from persistence.sqlite.conversation._store.sessions import (
    _auto_archive_lineage,
    create_session,
    get_session,
    list_sessions_rich,
    set_session_archived,
)
from tests.persistence_sqlite.core._fork_store import SessionDB
from tui_gateway.change_notice_log import _PLACEMENT_FIELDS
from tui_gateway.session_change_cursor import _INBOX_FIELDS


def _strip_settled_columns(ddl: str) -> str:
    return "\n".join(
        line for line in ddl.splitlines()
        if not any(col in line for col in ("settled ", "settled_at ", "unsettled_at ", "settle_after_run "))
    )


def test_five_propagation_tuples_include_settled_and_fence():
    assert "settled" in SESSION_SIGNATURE_FIELDS
    assert "settle_after_run" in SESSION_SIGNATURE_FIELDS
    assert "settled" in SESSION_PROJECTION_FIELDS
    assert "settle_after_run" in SESSION_PROJECTION_FIELDS
    assert "settled" in _STRUCTURE_PLACEMENT_COLUMNS
    assert "settled" in _PLACEMENT_FIELDS
    assert "settled" in _INBOX_FIELDS


def test_legacy_db_upgrades_via_reconcile_and_deferred_index(tmp_path):
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_strip_settled_columns(SCHEMA_SQL))
        conn.execute(
            "INSERT INTO sessions(id, source, started_at) VALUES ('legacy-1', 'cli', 100.0)"
        )
        conn.commit()
        drift = declared_schema_drift(conn, tmp_path)
        assert drift is not None and "settled" in drift
    finally:
        conn.close()

    with SessionDB(db_path) as db:
        cols = {row[1] for row in db.connection.execute("PRAGMA table_info(sessions)")}
        assert {"settled", "settled_at", "unsettled_at", "settle_after_run"} <= cols
        idx = db.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_sessions_settled_live'"
        ).fetchone()
        assert idx is not None
        assert "WHERE archived = 0 AND settled = 1" in " ".join(idx[0].split())
        row = get_session(db, "legacy-1")
        assert row is not None
        assert row["settled"] == 0
        assert row["settled_at"] is None
        assert row["unsettled_at"] is None
        assert row["settle_after_run"] is None
        assert declared_schema_drift(db.connection, tmp_path) is None


def test_settled_and_fence_updates_advance_journal_and_revisions(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        create_session(db, "sess-rev", "cli")

        def revs():
            list_rev = int(db.get_meta(SESSIONS_LIST_REVISION_KEY) or 0)
            struct_rev = int(db.get_meta(SESSIONS_STRUCTURE_REVISION_KEY) or 0)
            return list_rev, struct_rev

        l0, s0 = revs()
        _, seq0 = journal_window(db.connection)

        db._write_sql(
            "UPDATE sessions SET settle_after_run = ? WHERE id = ?",
            ("adm:1:a1", "sess-rev"),
        )
        l1, s1 = revs()
        _, seq1 = journal_window(db.connection)
        assert l1 > l0
        assert s1 == s0
        assert "sess-rev" in changed_ids(db.connection, seq0)

        db._write_sql(
            "UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL WHERE id = ?",
            (time.time(), "sess-rev"),
        )
        l2, s2 = revs()
        assert l2 > l1
        assert s2 > s1
        assert "sess-rev" in changed_ids(db.connection, seq1)


def test_compression_copies_settled_and_fence_and_projects_tips(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        create_session(db, "parent-1", "cli")
        db._write_sql(
            "UPDATE sessions SET settle_after_run = ?, unsettled_at = ? WHERE id = ?",
            ("adm:2:a42", 123.5, "parent-1"),
        )
        publish_compression_child(
            db,
            parent_session_id="parent-1",
            child_session_id="child-1",
            source="cli",
            messages=[{"role": "user", "content": "summary"}],
            require_compression_lease=False,
        )
        child = get_session(db, "child-1")
        assert child is not None
        assert child["settle_after_run"] == "adm:2:a42"
        assert child["unsettled_at"] == 123.5
        assert child["settled"] == 0

        listed = list_sessions_rich(db, limit=10)
        by_id = {row["id"]: row for row in listed}
        assert "child-1" in by_id
        assert by_id["child-1"]["settle_after_run"] == "adm:2:a42"


def test_archive_writers_clear_settled_and_fence(backend, scope_a):
    store = backend.open(scope_a)
    holder = store.holder()
    for sid in ("s-delib", "s-auto", "s-maint"):
        create_session(holder, sid, "cli")
        holder._write_sql(
            "UPDATE sessions SET settled = 1, settled_at = 500.0, settle_after_run = 'adm:1:x' WHERE id = ?",
            (sid,),
        )

    set_session_archived(holder, "s-delib", True)
    r1 = get_session(holder, "s-delib")
    assert r1["archived"] == 1 and r1["settled"] == 0 and r1["settled_at"] is None and r1["settle_after_run"] is None

    _auto_archive_lineage(holder, "s-auto")
    r2 = get_session(holder, "s-auto")
    assert r2["archived"] == 1 and r2["settled"] == 0 and r2["settled_at"] is None and r2["settle_after_run"] is None

    assert store.maintenance.auto_archive_lineage("s-maint") is True
    rec = store.sessions.get("s-maint")
    assert rec is not None
    assert rec.archived is True
    assert rec.settled is False
    assert rec.settled_at is None
    assert rec.settle_after_run is None


def test_settled_query_filter_and_listing_counts_with_workspaces(backend, scope_a):
    store = backend.open(scope_a)
    holder = store.holder()
    create_session(holder, "a1", "cli", cwd="/work/alpha")
    create_session(holder, "s1", "cli", cwd="/work/alpha")
    create_session(holder, "s2", "cli", cwd="/work/alpha/")
    create_session(holder, "s3", "cli", cwd="/work/beta")
    holder._write_sql("UPDATE sessions SET settled = 1, settled_at = 100.0 WHERE id = 's1'")
    holder._write_sql("UPDATE sessions SET settled = 1, settled_at = 200.0 WHERE id = 's2'")
    holder._write_sql("UPDATE sessions SET settled = 1, settled_at = 300.0 WHERE id = 's3'")

    # Default settled="include" returns all 4
    all_rows = store.sessions.listing_rows(SessionQuery(), SessionWindow(limit=20))
    assert {r["id"] for r in all_rows} == {"a1", "s1", "s2", "s3"}

    # settled="exclude" returns only active
    active_rows = store.sessions.listing_rows(SessionQuery(settled="exclude"), SessionWindow(limit=20))
    assert [r["id"] for r in active_rows] == ["a1"]

    # settled="only" ordered by settled_at DESC, id DESC with keyset cursor
    page1 = store.sessions.listing_rows(
        SessionQuery(settled="only", order=SessionOrder.SETTLED), SessionWindow(limit=2),
    )
    assert [r["id"] for r in page1] == ["s3", "s2"]
    page2 = store.sessions.listing_rows(
        SessionQuery(
            settled="only",
            order=SessionOrder.SETTLED,
            settled_cursor=(page1[-1]["settled_at"], page1[-1]["id"]),
        ),
        SessionWindow(limit=2),
    )
    assert [r["id"] for r in page2] == ["s1"]

    total_excl, archived, settled_cnt, by_ws = store.sessions.listing_counts_with_settled(
        SessionCountQuery(settled="exclude"),
    )
    assert total_excl == 1
    assert archived == 0
    assert settled_cnt == 3
    assert by_ws == {"/work/alpha": 2, "/work/beta": 1}
