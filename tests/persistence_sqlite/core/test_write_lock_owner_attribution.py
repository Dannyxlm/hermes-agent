"""Regression: a state.db write-lock timeout names the process holding the lock.

Before, ``database is locked (another Hermes process held the state.db write lock for over 60s)``
identified the victim only; every Hermes process has the DB open, so the descriptor scan could not
single out the writer. ``/proc/locks`` can.
"""

import io
import os
import sqlite3
import subprocess
import sys
import textwrap
import time

import pytest

from persistence.sqlite._state.lockowners import parse_proc_locks, state_db_write_lock_holders


def test_parse_proc_locks_keeps_only_write_locks_on_our_inodes_and_decodes_the_wal_write_byte():
    inodes = {(os.makedev(0x103, 0x02), 4194737): "-shm", (os.makedev(0x103, 0x02), 4228330): ""}
    text = textwrap.dedent("""\
        1: POSIX  ADVISORY  WRITE 594094 103:02:4194737 120 120
        2: POSIX  ADVISORY  READ 594094 103:02:4194737 125 125
        3: POSIX  ADVISORY  READ 99493 103:02:4194737 128 128
        4: OFDLCK ADVISORY  WRITE -1 103:02:4228330 1073741825 1073741825
        5: POSIX  ADVISORY  WRITE 4242 103:02:99999 120 120
        6: -> POSIX  ADVISORY  WRITE 777 103:02:4194737 120 120
    """)
    assert parse_proc_locks(text, inodes) == [
        (594094, "WAL write", "-shm"),
        (-1, "RESERVED", ""),
    ]


@pytest.mark.platforms("linux")
def test_holder_skipped_by_one_proc_locks_pass_is_still_named(tmp_path, monkeypatch):
    """/proc/locks is served over several read()s, so churn elsewhere can skip an entry in one pass."""
    from persistence.sqlite._state import lockowners as lockowners_module

    db = tmp_path / "state.db"
    db.write_bytes(b"")
    st = os.stat(db)
    held = (f"1: POSIX  ADVISORY  WRITE {os.getpid()} "
            f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino} 1073741825 1073741825\n")
    passes = iter(["", held, ""])
    monkeypatch.setattr(lockowners_module, "open", lambda *a, **k: io.StringIO(next(passes)), raising=False)
    lines = state_db_write_lock_holders(db)
    assert len(lines) == 1 and f"PID {os.getpid()} " in lines[0] and "RESERVED" in lines[0], lines


@pytest.mark.platforms("linux")
def test_live_writer_in_another_process_is_named_by_pid(tmp_path):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=wal")
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    conn.close()

    holder = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import sqlite3, sys, time
            c = sqlite3.connect({str(db)!r}, isolation_level=None)
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO t VALUES (1)")
            print("held", flush=True)
            time.sleep(30)
        """)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        deadline = time.monotonic() + 5
        lines = []
        while time.monotonic() < deadline:
            lines = state_db_write_lock_holders(db)
            if lines:
                break
            time.sleep(0.05)
        assert any(f"PID {holder.pid} " in line and "WAL write" in line for line in lines), lines
    finally:
        holder.kill()
        holder.wait()
    assert state_db_write_lock_holders(db) == []



def test_wal_checkpoint_and_fts_merge_set_writer_owner(backend, scope_a, monkeypatch):
    from persistence.sqlite._schema import _merge_fts_incrementally
    from persistence.sqlite.conversation._store.messages import append_message
    from persistence.sqlite.conversation._store.sessions import create_session

    store = backend.open(scope_a)
    holder = store.holder()
    create_session(holder, "own-attr", "desktop")
    append_message(holder, "own-attr", "user", "hello attribution world")

    seen_checkpoint_owners = []
    seen_fts_owners = []

    real_checkpoint = holder._try_wal_checkpoint.__code__

    class RecordingConn:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, *args, **kwargs):
            if "wal_checkpoint" in sql:
                seen_checkpoint_owners.append(holder._writer_owner)
            elif "messages_fts" in sql and "merge" in sql:
                seen_fts_owners.append(holder._writer_owner)
            return self._conn.execute(sql, *args, **kwargs)

    monkeypatch.setattr(holder, "_conn", RecordingConn(holder._conn))
    holder._try_wal_checkpoint()
    assert holder._writer_owner is None
    _merge_fts_incrementally(holder, max_pages=1, max_commands=1)
    assert holder._writer_owner is None

    assert len(seen_checkpoint_owners) == 1
    assert seen_checkpoint_owners[0] is not None
    assert seen_checkpoint_owners[0][1][0] is real_checkpoint
    assert len(seen_fts_owners) >= 1
    assert seen_fts_owners[0] is not None
    assert seen_fts_owners[0][1][0] is _merge_fts_incrementally.__code__
