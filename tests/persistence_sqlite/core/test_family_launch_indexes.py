"""Family overview selection and thread waits stay indexed after reopening an older store."""
from tests.persistence_sqlite.core._fork_store import SessionDB


def test_overview_launch_indexes_reconcile_and_bound_window_reads(tmp_path):
    path = tmp_path / "state.db"
    indexes = {"idx_work_launches_finished", "idx_work_launches_restart"}
    with SessionDB(path) as db:
        db.create_session("root", source="test")
        for index in indexes:
            db._conn.execute(f"DROP INDEX IF EXISTS {index}")
        db._conn.commit()
    with SessionDB(path) as db:
        assert indexes <= {row[1] for row in db._conn.execute("PRAGMA index_list(work_launches)")}
        from hermes_family import read_profile

        statements = []
        read_profile("default", path, since=100, trace=statements.append)
        windowed = [sql for sql in statements if "WHERE finished_at IS NULL OR finished_at>=" in sql]
        assert windowed
        for sql in windowed:
            plan = [row[3] for row in db._conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("MULTI-INDEX OR" in line for line in plan), plan
            assert all(any(index in line for line in plan) for index in indexes), plan
            assert not any("SCAN work_launches" in line for line in plan), plan


def test_an_older_store_gains_the_wait_columns_then_their_indexes(tmp_path):
    path = tmp_path / "state.db"
    columns = ("awaited", "root_admission_id", "continuation_admission_id", "awaited_at", "released_at", "release_reason")
    indexes = ("idx_work_launches_awaited", "idx_work_launches_root", "idx_work_launches_continuation")
    with SessionDB(path) as db:
        db.record_launch("process:old", kind="process", launcher_profile="default", launcher_session_id="chat",
                         child_profile="default")
        for index in indexes:
            db._conn.execute(f"DROP INDEX {index}")
        for column in columns:
            db._conn.execute(f"ALTER TABLE work_launches DROP COLUMN {column}")
        db._conn.commit()
    with SessionDB(path) as db:
        assert {*columns} <= {row[1] for row in db._conn.execute("PRAGMA table_info(work_launches)")}
        assert {*indexes} <= {row[1] for row in db._conn.execute("PRAGMA index_list(work_launches)")}
        assert tuple(db._conn.execute(f"SELECT {','.join(columns)} FROM work_launches").fetchone()) == (0, None, None, None, None, None)
