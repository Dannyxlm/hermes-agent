"""Check listing query plans, result parity and session write costs."""
from contextlib import closing
import re
import sqlite3

import pytest

from hermes_state_listing_indexes import install_listing_indexes
from persistence.sqlite.conversation._store import launches, model_config
from tests.persistence_sqlite.core._fork_store import SessionDB

PINNED = "idx_sessions_listing_pinned"
THREAD = "idx_work_launches_thread_child"
VISIBLE = "idx_sessions_visible_msg1_source"
DELEGATE = "idx_sessions_delegate_from"
SETTLED = "idx_sessions_settled_live"


@pytest.fixture
def db(tmp_path):
    with SessionDB(tmp_path / "state.db") as store:
        yield store


def _assert_plan_and_parity(db, index, read, expected):
    # Nested reads share this checkout. Trace includes the driver's bound values.
    statements = []
    with db._read_ctx() as conn:
        conn.set_trace_callback(statements.append)
        try:
            indexed = read()
        finally:
            conn.set_trace_callback(None)
        plans = [
            row[3] for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))
            for row in conn.execute("EXPLAIN QUERY PLAN " + sql)
        ]
    matches = [line for line in plans if re.search(rf"USING (?:COVERING )?INDEX {index}\b", line)]
    assert matches, plans
    db.connection.execute(f"DROP INDEX {index}")
    assert read() == indexed == expected
    return matches


def _listed_ids(db, **options):
    return [row["id"] for row in db.list_sessions_rich(compact_rows=True, **options)]


def test_pinned_backfill_includes_archives_but_skips_hidden(db):
    db.connection.executemany(
        "INSERT INTO sessions(id,source,started_at,pinned,archived,hidden) VALUES (?,'cli',?,?,?,?)",
        [("older", 1, 1, 0, 0), ("archive", 2, 1, 1, 0), ("hidden", 3, 1, 0, 1), ("plain", 4, 0, 0, 0)],
    )
    db.connection.commit()
    _assert_plan_and_parity(db, PINNED, lambda: _listed_ids(db, limit=0, include_pinned=True), ["archive", "older"])


@pytest.fixture
def threads(db):
    db.connection.executemany(
        "INSERT INTO sessions(id,source,started_at) VALUES (?,'cli',?)",
        [("child", 5), ("case", 4), ("blank", 3), ("other", 2), ("plain", 1)],
    )
    db.connection.executemany(
        """INSERT INTO work_launches(launch_id,kind,launcher_profile,launcher_session_id,
                                     child_profile,child_session_id,created_at)
           VALUES (?,'lane','default',?,?,?,?)""",
        [
            ("thread:z", "late", "default", "child", 2),
            ("thread:b", "tie", "default", "child", 1),
            ("thread:a", "first", "default", "child", 1),
            ("Thread:case", "wrong", "default", "case", 0),
            ("thread:blank", "  ", "default", "blank", 0),
            ("thread:other", "wrong", "elsewhere", "other", 0),
            ("thread:pending", "waiting", "default", None, 0),
            ("not-thread:plain", "wrong", "default", "plain", 0),
        ],
    )
    db.connection.commit()
    return db


def test_thread_parents_choose_first_launch_in_lineage(threads):
    lineages = {"tip": ["child", "tip"], "unrelated": ["case", "blank", "other", "plain"]}
    plans = _assert_plan_and_parity(
        threads, THREAD, lambda: launches.thread_parents(threads, "default", lineages), {"tip": "first"},
    )
    assert any("(child_profile=? AND child_session_id=?)" in line for line in plans), plans


def test_thread_exclusion_precedes_paging(threads):
    _assert_plan_and_parity(
        threads, THREAD, lambda: _listed_ids(threads, exclude_threads=True, limit=4),
        ["case", "blank", "other", "plain"],
    )


def test_visible_source_preserves_compression_roots_and_activity_order(db):
    db.connection.executemany(
        """INSERT INTO sessions(id,source,started_at,last_activity_at,message_count,hidden,archived,
                                end_reason,parent_session_id) VALUES (?,?,?,?,?,?,?,?,?)""",
        [
            ("root", "cron", 1, None, 0, 0, 0, "compression", None),
            ("tip", "cron", 2, 9, 1, 0, 0, None, "root"),
            ("older", "cron", 3, None, 1, 0, 0, None, None),
            ("recent", "cron", 4, 8, 2, 0, 0, None, None),
            ("empty", "cron", 5, None, 0, 0, 0, None, None),
            ("hidden", "cron", 6, None, 1, 1, 0, None, None),
            ("archived", "cron", 7, None, 1, 0, 1, None, None),
            ("other", "desktop", 8, None, 1, 0, 0, None, None),
        ],
    )
    db.connection.commit()
    _assert_plan_and_parity(
        db, VISIBLE,
        lambda: _listed_ids(db, source="cron", min_message_count=1, order_by_last_active=True,
                            include_pinned=True, exclude_threads=True, selection_only=True),
        ["tip", "recent", "older"],
    )


def test_delegate_marker_order_and_invalid_json(db):
    db.connection.executemany(
        "INSERT INTO sessions(id,source,started_at,model_config) VALUES (?,'cli',?,?)",
        [("older", 1, '{"_delegate_from":"parent"}'), ("newer", 2, '{"_delegate_from":"other"}'),
         ("null", 3, '{"_delegate_from":null}'), ("broken", 4, "{"), ("plain", 5, None)],
    )
    db.connection.commit()
    _assert_plan_and_parity(
        db, DELEGATE, lambda: model_config.session_ids_with_model_config_key(db, "_delegate_from"),
        ["newer", "older"],
    )


def test_delegate_timestamp_ties_keep_base_order(db):
    db.connection.executemany(
        """INSERT INTO sessions(id,source,started_at,model_config)
           VALUES (?,'cli',1,'{"_delegate_from":"parent"}')""",
        [("z",), ("a",)],
    )
    db.connection.commit()
    _assert_plan_and_parity(
        db, DELEGATE, lambda: model_config.session_ids_with_model_config_key(db, "_delegate_from"),
        ["z", "a"],
    )


def _indexes(conn):
    return dict(conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name IN ('sessions','work_launches')"
    ))


def test_no_wide_listing_or_unusable_usage_index(db):
    indexes = _indexes(db.connection)
    assert "idx_sessions_listing_scope" not in indexes
    # usage_totals uses COALESCE(archived, 0) = 0. A plain archived predicate cannot serve it.
    plain_archived = re.compile(r"\barchived\s*=\s*0\b", re.IGNORECASE)
    assert {name for name, sql in indexes.items() if sql and plain_archived.search(sql)} == {VISIBLE, SETTLED}


def test_settled_only_uses_partial_index_and_keyset_cursor(db):
    db.connection.executemany(
        """INSERT INTO sessions(id,source,started_at,archived,hidden,pinned,settled,settled_at)
           VALUES (?,'cli',?,?,?,?,?,?)""",
        [
            ("s-newest", 1, 0, 0, 0, 1, 300.0),
            ("s-tie-b", 2, 0, 0, 0, 1, 200.0),
            ("s-tie-a", 3, 0, 0, 0, 1, 200.0),
            ("s-oldest", 4, 0, 0, 0, 1, 100.0),
            ("s-active", 5, 0, 0, 1, 0, None),
            ("s-archived", 6, 1, 0, 0, 1, 400.0),
        ],
    )
    db.connection.commit()
    _assert_plan_and_parity(
        db,
        SETTLED,
        lambda: _listed_ids(
            db, settled="only", order_by_settled=True, include_pinned=True, limit=10,
        ),
        ["s-newest", "s-tie-b", "s-tie-a", "s-oldest"],
    )
    # Reinstall index for keyset cursor verification.
    db.connection.executescript(
        "CREATE INDEX IF NOT EXISTS idx_sessions_settled_live "
        "ON sessions(settled_at DESC, id DESC) WHERE archived = 0 AND settled = 1;"
    )
    _assert_plan_and_parity(
        db,
        SETTLED,
        lambda: _listed_ids(
            db, settled="only", order_by_settled=True, settled_cursor=(200.0, "s-tie-b"), limit=10,
        ),
        ["s-tie-a", "s-oldest"],
    )


def _session_write_frames(db, path, *, wide):
    # Clone the empty store so both runs start with exactly the same page layout.
    with closing(sqlite3.connect(path)) as conn:
        db.connection.backup(conn)
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("PRAGMA wal_autocheckpoint=0")
        if wide:
            conn.execute("""CREATE INDEX idx_sessions_listing_scope
                ON sessions(archived, source, hidden, message_count, parent_session_id, model_config,
                            session_key, created_source, cwd, id, started_at, last_activity_at)""")

        # Each WAL frame is one page write. Exclude setup and measure each batch separately.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        with conn:
            conn.executemany(
                """INSERT INTO sessions(id,source,started_at,session_key,model_config)
                   VALUES (?,'cli',?,?,'{"model":"example"}')""",
                ((f"session-{i}", i, f"key-{i}") for i in range(1000)),
            )
        inserts = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()[1]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        with conn:
            conn.execute("UPDATE sessions SET message_count=1, last_activity_at=started_at+1")
        updates = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()[1]
        return inserts, updates


def test_default_indexes_write_fewer_pages_than_with_wide_listing_index(db, tmp_path):
    inserts, updates = _session_write_frames(db, tmp_path / "default.db", wide=False)
    wide_inserts, wide_updates = _session_write_frames(db, tmp_path / "wide.db", wide=True)
    assert 0 < inserts < wide_inserts
    assert 0 < updates < wide_updates


def test_missing_indexes_reconcile_and_repeated_installs_preserve_definitions(tmp_path):
    path = tmp_path / "state.db"
    with SessionDB(path) as db:
        expected = _indexes(db.connection)
        for name in (PINNED, THREAD, VISIBLE, DELEGATE):
            assert " WHERE " in " ".join(expected[name].split())
            db.connection.execute(f"DROP INDEX {name}")
    for _ in range(2):
        with SessionDB(path) as db:
            assert _indexes(db.connection) == expected
        install_listing_indexes(tmp_path)
        with SessionDB(path, read_only=True) as db:
            assert _indexes(db.connection) == expected
