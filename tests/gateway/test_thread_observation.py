"""A compressed lead keeps one wake record and one delivery target on its read-only handle."""

import pytest

from gateway import thread_wake as wake
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tools.test_thread_tool import DANNY, admit, settle, thread
from tests.tools.test_thread_tool import home as home  # noqa: PLC0414 -- pytest fixture re-export
from tests.tools.test_thread_tool import owner as owner  # noqa: PLC0414 -- pytest fixture re-export
from tools import thread_state as ts


def _chain(db, count):
    ids = [f"s{i}" for i in range(count)]
    db._execute_write(lambda conn: conn.executemany(
        "INSERT INTO sessions(id, parent_session_id, source, started_at, end_reason) "
        "VALUES (?, ?, 'tui', ?, ?)",
        [(sid, ids[i - 1] if i else None, i, "compression" if i < count - 1 else None)
         for i, sid in enumerate(ids)],
    ))
    return ids


@pytest.mark.parametrize("count", [34, 105, 4096])
def test_busy_tip_and_stable_wake_key_survive_deep_compression(tmp_path, count):
    with SessionDB(tmp_path / "state.db") as db:
        ids = _chain(db, count)
        admit(db, ids[-1], "live", "started")

    with ts.reader(tmp_path) as conn:
        conn.execute("BEGIN")
        from_root = ts.lineage(conn, ids[0])
        assert wake._busy(conn, from_root)
        assert [row["admission_id"] for row in ts.admissions(conn, from_root)] == ["live"]
        assert wake._root(conn, ts.lineage(conn, ids[-1])) == ids[0]
        assert ts.tip(conn, ids[0]) == ids[-1]
        assert conn.in_transaction


def test_thread_reads_do_not_issue_queries_per_segment(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        ids = _chain(db, 28)

    with ts.reader(tmp_path) as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        assert ts.lineage(conn, ids[-1]) == frozenset(ids)
        assert ts.tip(conn, ids[0]) == ids[-1]
        assert len(statements) <= 2


def test_deep_lead_waits_then_delivers_its_thread_update_once(home, owner):
    with SessionDB(home / "state.db") as db:
        ids = _chain(db, 105)
        db._write_sql("UPDATE sessions SET user_id = ? WHERE user_id IS NULL", (DANNY,))
        thread(db, "worker", launcher=ids[0])
        admit(db, "worker", "report", "terminal", "completed", reply="done")
        admit(db, ids[-1], "live", "started", tool=False)
    assert not wake.deliver(home, "default", ids[0])
    assert not owner.submits()
    with SessionDB(home / "state.db") as db:
        settle(db, "live", "completed")
    assert wake.deliver(home, "default", ids[0])
    wake.deliver(home, "default", ids[-1])
    assert [call["session_id"] for call in owner.submits()] == [ids[-1]]


def test_stale_sibling_delivers_to_selected_tip_but_retains_its_admissions(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        _chain(db, 3)
        db._write_sql(
            "INSERT INTO sessions(id, parent_session_id, source, started_at, ended_at, end_reason) "
            "VALUES ('orphan', 's0', 'tui', 8, 9, 'ws_orphan_reap')"
        )
        admit(db, "orphan", "inflight", "started")
        selected_tip = db.get_compression_tip("orphan")
    with ts.reader(tmp_path) as conn:
        assert ts.tip(conn, "orphan") == selected_tip == "s2"
        assert wake._busy(conn, ts.lineage(conn, "s2"))


def test_thread_honors_actual_fork_boundaries_and_worker_continuations(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        _chain(db, 2)
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO sessions(id, parent_session_id, source, created_source, model_config, "
            "started_at, end_reason) VALUES (?, ?, ?, ?, ?, 3, ?)",
            [
                ("fork", "s0", "tui", "tui", '{"_branched_from":"s0"}', "compression"),
                ("fork-tip", "fork", "tui", "tui", '{"_branched_from":"s0"}', None),
                ("reset", "s0", "tui", "tui", '{"_reset_from":"s0"}', None),
                ("delegate", "s0", "tui", "tui", '{"_delegate_from":"s0"}', None),
                ("tool", "s0", "tool", "tool", None, None),
                ("unrelated", "s1", "tui", "tui", None, None),
                ("worker", "s0", "tui", "subagent", None, "compression"),
                ("worker-tip", "worker", "tui", "subagent", None, None),
            ],
        ))
        admit(db, "worker-tip", "separate", "started")
    with ts.reader(tmp_path) as conn:
        assert ts.lineage(conn, "s0") == {"s0", "s1"}
        assert not wake._busy(conn, ts.lineage(conn, "s1"))
        for root, tip in [("fork", "fork-tip"), ("worker", "worker-tip")]:
            assert ts.lineage(conn, tip) == {root, tip}
            assert ts.tip(conn, root) == tip
        for separate in ("reset", "delegate", "tool", "unrelated", "unrecorded"):
            assert ts.lineage(conn, separate) == {separate}
            assert ts.tip(conn, separate) == separate


def test_thread_reads_on_pre_created_source_store_do_not_migrate(tmp_path):
    with SessionDB(tmp_path / "state.db") as db:
        ids = _chain(db, 3)
        db.connection.execute("DROP INDEX IF EXISTS idx_sessions_local_created_started")
        db.connection.execute("ALTER TABLE sessions DROP COLUMN created_source")
    with ts.reader(tmp_path) as conn:
        assert ts.lineage(conn, ids[-1]) == frozenset(ids)
        assert ts.tip(conn, ids[0]) == ids[-1]
        assert "created_source" not in {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}


@pytest.mark.parametrize("cycle", [True, False])
def test_thread_refuses_a_partial_wake_key_or_delivery_address(tmp_path, cycle):
    with SessionDB(tmp_path / "state.db") as db:
        ids = _chain(db, 2 if cycle else 4097)
        if cycle:
            db._write_sql("UPDATE sessions SET parent_session_id = 's1' WHERE id = 's0'")
            db._write_sql("UPDATE sessions SET end_reason = 'compression' WHERE id = 's1'")
    with ts.reader(tmp_path) as conn:
        for endpoint in (ids[0], ids[-1]):
            with pytest.raises(RuntimeError, match="Compression"):
                ts.lineage(conn, endpoint)
            with pytest.raises(RuntimeError, match="Compression"):
                ts.tip(conn, endpoint)
