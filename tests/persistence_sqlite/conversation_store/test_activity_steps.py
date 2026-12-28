"""Activity step writes probe the sessions columns once per connection and notice a migration."""
import pytest

from persistence.sqlite.conversation._store.sessions import create_session, get_session
from persistence.sqlite.workers._lifecycle import worker_activity

STEP_COLUMNS = ("last_activity_kind", "last_activity_tool")


@pytest.fixture
def holder(backend, scope_a):
    h = backend.open(scope_a).holder()
    create_session(h, "s-step", "desktop")
    return h


def _write_step(holder, ts, tool):
    """Write one worker step; return how many times the write probed the sessions columns."""
    payload = {"ts": ts, "description": "Working", "provenance": None, "step_kind": "tool", "step_tool": tool}
    statements = []

    def write(conn):
        conn.set_trace_callback(statements.append)
        try:
            worker_activity(holder, conn, "s-step", payload)
        finally:
            conn.set_trace_callback(None)

    holder._execute_write(write)
    return sum("table_info(sessions)" in sql for sql in statements)


def _side_table(holder):
    return [tuple(row) for row in holder._read_all("SELECT kind, tool FROM session_activity_steps")]


def test_step_columns_are_probed_once_per_connection(holder):
    assert [_write_step(holder, ts, "bash") for ts in (1.0, 2.0, 3.0)] == [1, 0, 0]
    holder.close()
    # The late write reopens the store on a new connection, which is probed for itself.
    assert [_write_step(holder, ts, "read_file") for ts in (4.0, 5.0)] == [1, 0]
    assert get_session(holder, "s-step")["last_activity_tool"] == "read_file"


def test_columns_added_on_the_same_connection_are_used_by_the_next_write(holder):
    for column in STEP_COLUMNS:
        holder._write_sql(f"ALTER TABLE sessions DROP COLUMN {column}")
    conn = holder._conn
    _write_step(holder, 1.0, "bash")
    assert _side_table(holder) == [("tool", "bash")]

    for column in STEP_COLUMNS:
        holder._write_sql(f"ALTER TABLE sessions ADD COLUMN {column} TEXT")
    _write_step(holder, 2.0, "read_file")
    assert holder._conn is conn
    row = holder._read_one("SELECT last_activity_kind, last_activity_tool FROM sessions WHERE id='s-step'")
    assert tuple(row) == ("tool", "read_file")
    assert _side_table(holder) == []
