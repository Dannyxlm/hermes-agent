"""Regression tests for ordering-safe touch_session_activity coalescing."""

from __future__ import annotations

import threading
import time

import pytest

from agent.session_activity import ActivityProvenance
from persistence.sqlite.conversation._store import sessions as sess_mod
from persistence.sqlite.conversation._store.sessions import (
    clear_session_activity_labels,
    create_session,
    end_session,
    get_session,
    touch_session_activity,
)
from tests.waiting import wait_until


@pytest.fixture
def holder(backend, scope_a):
    store = backend.open(scope_a)
    h = store.holder()
    create_session(h, "s-coalesce", "desktop")
    return h


def test_touch_coalesces_identical_shape_and_flushes_latest_ts(holder, monkeypatch):
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.15)
    writes: list[float] = []
    real_exec = holder._execute_write

    def counted(fn, *args, **kwargs):
        before = get_session(holder, "s-coalesce")["last_activity_at"]
        res = real_exec(fn, *args, **kwargs)
        after = get_session(holder, "s-coalesce")["last_activity_at"]
        if after != before:
            writes.append(after)
        return res

    monkeypatch.setattr(holder, "_execute_write", counted)

    base = 5000.0
    touch_session_activity(
        holder, "s-coalesce", base,
        description="Running", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="bash",
    )
    assert len(writes) == 1

    # Repeated identical-shape heartbeats coalesce into a single delayed flush carrying base + 2.0.
    touch_session_activity(
        holder, "s-coalesce", base + 1.0,
        description="Running", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="bash",
    )
    touch_session_activity(
        holder, "s-coalesce", base + 2.0,
        description="Running", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="bash",
    )
    assert len(writes) == 1

    wait_until(
        lambda: len(writes) >= 2 and get_session(holder, "s-coalesce")["last_activity_at"] == base + 2.0,
        timeout=5.0,
        what="coalesced timer flush",
    )
    assert len(writes) == 2

    # Different shape flushes immediately instead of coalescing across tools/descriptions.
    touch_session_activity(
        holder, "s-coalesce", base + 3.0,
        description="Reading file", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="read_file",
    )
    assert len(writes) == 3
    assert get_session(holder, "s-coalesce")["last_activity_description"] == "Reading file"


def test_clear_session_activity_labels_cancels_pending_timer_and_prevents_restamp(holder, monkeypatch):
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.12)
    base = 6000.0
    touch_session_activity(
        holder, "s-coalesce", base,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    # Queue a pending coalesced heartbeat at base + 5.0
    touch_session_activity(
        holder, "s-coalesce", base + 5.0,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )

    clear_session_activity_labels(holder, "s-coalesce")
    row = get_session(holder, "s-coalesce")
    assert row["last_activity_at"] == base + 5.0
    assert (row.get("last_activity_description") or "") == ""
    assert row.get("last_activity_kind") in (None, "idle")

    # Even after the coalesce interval elapses, the delayed timer MUST NOT re-stamp the cleared turn.
    time.sleep(0.25)  # health: allow HX013 -- wait past coalesce interval to prove cancelled timer never re-stamps
    after = get_session(holder, "s-coalesce")
    assert after["last_activity_at"] == base + 5.0
    assert (after.get("last_activity_description") or "") == ""
    assert after.get("last_activity_kind") in (None, "idle")


def test_clear_session_activity_drains_inflight_flush_and_never_restamps(holder, monkeypatch):
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.02)
    entered = threading.Event()
    release = threading.Event()
    real_exec = holder._execute_write

    def slow_exec(fn, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=5.0)
        return real_exec(fn, *args, **kwargs)

    base = 7000.0
    touch_session_activity(
        holder, "s-coalesce", base,
        description="Inflight", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="terminal",
    )
    monkeypatch.setattr(holder, "_execute_write", slow_exec)
    touch_session_activity(
        holder, "s-coalesce", base + 1.0,
        description="Inflight", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="tool", step_tool="terminal",
    )
    assert entered.wait(timeout=5.0)

    clear_done = threading.Event()

    def do_clear():
        clear_session_activity_labels(holder, "s-coalesce")
        clear_done.set()

    t = threading.Thread(target=do_clear)
    t.start()
    time.sleep(0.05)  # health: allow HX013 -- hold window while in-flight flush is gated to prove clear blocks until drain
    assert not clear_done.is_set(), "clear_session_activity_labels must drain in-flight flush"
    release.set()
    t.join(timeout=5.0)
    assert clear_done.is_set()

    row = get_session(holder, "s-coalesce")
    assert (row.get("last_activity_description") or "") == ""
    assert row.get("last_activity_kind") in (None, "idle")


def test_end_session_cancels_pending_coalesced_touch(holder, monkeypatch):
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.15)
    base = 8000.0
    touch_session_activity(
        holder, "s-coalesce", base,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    touch_session_activity(
        holder, "s-coalesce", base + 4.0,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    end_session(holder, "s-coalesce", "completed")
    time.sleep(0.25)  # health: allow HX013 -- wait past coalesce interval to prove cancelled timer never re-stamps
    row = get_session(holder, "s-coalesce")
    assert row["ended_at"] is not None
    assert row["end_reason"] == "completed"
    assert row["last_activity_at"] == base + 4.0


def test_worker_activity_clear_cancels_coalesced_touch_and_lifecycle_prunes_dict(holder, monkeypatch):
    """Group B P2: worker_activity_clear cancels coalesced touches, and clear/end/discard prune entries."""
    from persistence.sqlite.conversation._store.sessions import discard_unadmitted_session
    from persistence.sqlite.workers._lifecycle import worker_activity_clear

    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.08)
    base = 9000.0
    touch_session_activity(
        holder, "s-coalesce", base,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    touch_session_activity(
        holder, "s-coalesce", base + 3.0,
        description="Working", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    assert "s-coalesce" in holder._activity_coalesce_entries

    # Direct worker_activity_clear cancels timer, persists pending_ts, clears labels, and prunes dict entry!
    holder._execute_write(lambda conn: worker_activity_clear(holder, conn, "s-coalesce", {}))
    assert "s-coalesce" not in holder._activity_coalesce_entries
    time.sleep(0.15)  # health: allow HX013 -- wait past coalesce interval to prove cancelled timer never re-stamps
    row = get_session(holder, "s-coalesce")
    assert row["last_activity_at"] == base + 3.0
    assert (row.get("last_activity_description") or "") == ""

    # clear_session_activity_labels prunes entry
    touch_session_activity(
        holder, "s-coalesce", base + 4.0,
        description="Next", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    assert "s-coalesce" in holder._activity_coalesce_entries
    clear_session_activity_labels(holder, "s-coalesce")
    assert "s-coalesce" not in holder._activity_coalesce_entries

    # end_session prunes entry
    touch_session_activity(
        holder, "s-coalesce", base + 5.0,
        description="Ending", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    assert "s-coalesce" in holder._activity_coalesce_entries
    end_session(holder, "s-coalesce", "completed")
    assert "s-coalesce" not in holder._activity_coalesce_entries

    # discard_unadmitted_session prunes entry
    create_session(holder, "s-discard", "desktop")
    touch_session_activity(
        holder, "s-discard", base + 6.0,
        description="Temp", provenance=ActivityProvenance.AGENT_COMPRESSION,
        step_kind="thinking",
    )
    assert "s-discard" in holder._activity_coalesce_entries
    discard_unadmitted_session(holder, "s-discard", media_root="/tmp")
    assert "s-discard" not in holder._activity_coalesce_entries


# ── the shared per-database flusher ──


def _touch(holder, session_id, ts, description="Working"):
    touch_session_activity(holder, session_id, ts, description=description,
                           provenance=ActivityProvenance.AGENT_COMPRESSION, step_kind="thinking")


def _activity(holder, session_id):
    row = get_session(holder, session_id)
    return row["last_activity_at"], row["last_activity_description"] or ""


def _flush_now(holder):
    """Run the waiting flush at once, on its own timer thread."""
    timer = holder._activity_flush_timer
    timer.cancel()
    replacement = threading.Timer(0, timer.function, args=timer.args)
    with holder._activity_coalesce_cond:
        holder._activity_flush_timer = replacement
    replacement.start()
    replacement.join(timeout=10)
    assert not replacement.is_alive()


@pytest.fixture
def dirty(holder):
    """N sessions, labels already committed, each with one pure heartbeat queued."""
    def make(count, base=1000.0):
        ids = [f"s-{i}" for i in range(count)]
        for sid in ids:
            create_session(holder, sid, "desktop")
            _touch(holder, sid, base)
        workers = [threading.Thread(target=_touch, args=(holder, sid, base + 1)) for sid in ids]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)
        assert {_activity(holder, sid)[0] for sid in ids} == {base}, "a pure heartbeat wrote through"
        return ids
    return make


def test_fifty_heartbeating_sessions_flush_in_one_write_transaction(holder, dirty):
    ids = dirty(50)
    statements = []
    holder._conn.set_trace_callback(statements.append)
    try:
        _flush_now(holder)
    finally:
        holder._conn.set_trace_callback(None)
    assert sum(s.startswith("BEGIN") for s in statements) == 1
    assert sum(s.startswith("COMMIT") for s in statements) == 1
    assert {_activity(holder, sid) for sid in ids} == {(1001.0, "Working")}


def test_a_heartbeat_slower_than_the_interval_still_waits_for_the_shared_flush(holder, monkeypatch):
    """Agents persist about once a minute, so a heartbeat outside the interval is the normal one."""
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 0.05)
    _touch(holder, "s-coalesce", 1000.0)
    time.sleep(0.1)  # health: allow HX013 -- the gap longer than the interval IS the case under test
    monkeypatch.setattr(sess_mod, "_ACTIVITY_COALESCE_INTERVAL_S", 60.0)
    _touch(holder, "s-coalesce", 1001.0)
    assert _activity(holder, "s-coalesce")[0] == 1000.0
    _flush_now(holder)
    assert _activity(holder, "s-coalesce")[0] == 1001.0


def test_one_failing_session_does_not_abort_the_batch(holder, dirty):
    ids = dirty(10)
    bad = ids[4]
    holder._execute_write(lambda conn: conn.execute(
        "CREATE TEMP TRIGGER fail_one BEFORE UPDATE OF last_activity_at ON sessions "
        f"WHEN NEW.id = '{bad}' BEGIN SELECT RAISE(ABORT, 'injected'); END"))
    _flush_now(holder)
    assert _activity(holder, bad)[0] == 1000.0
    assert {_activity(holder, sid)[0] for sid in ids if sid != bad} == {1001.0}
    # The failed session is not stuck: its next heartbeat lands once the row accepts writes.
    holder._execute_write(lambda conn: conn.execute("DROP TRIGGER fail_one"))
    _touch(holder, bad, 1002.0)
    _flush_now(holder)
    assert _activity(holder, bad)[0] == 1002.0


def test_a_database_wide_error_reaches_the_holder_instead_of_a_savepoint(holder, dirty, monkeypatch):
    """A lock error is the transaction's: the holder replays the whole batch, and nothing is lost."""
    import sqlite3
    from persistence.sqlite.workers import _lifecycle
    ids, real, failed = dirty(3), _lifecycle.worker_activity, []

    def locked_once(h, conn, session_id, payload):
        if session_id == ids[1] and not failed:
            failed.append(session_id)
            raise sqlite3.OperationalError("database is locked")
        return real(h, conn, session_id, payload)
    monkeypatch.setattr(_lifecycle, "worker_activity", locked_once)
    _flush_now(holder)
    assert failed
    assert {_activity(holder, sid)[0] for sid in ids} == {1001.0}


@pytest.mark.parametrize("finish", ["clear", "end", "worker_end", "raw_end"])
def test_a_flush_racing_the_session_end_never_revives_it(holder, dirty, monkeypatch, finish):
    """The flush has taken the heartbeat and waits for the writer while the session finishes."""
    from persistence.sqlite.workers._lifecycle import worker_end
    ended, other = dirty(2)
    real, taken, release = holder._execute_write, threading.Event(), threading.Event()

    def gated(fn, *args, **kwargs):
        if threading.current_thread().name.startswith("flush-under-test"):
            taken.set()
            assert release.wait(10)
        return real(fn, *args, **kwargs)
    monkeypatch.setattr(holder, "_execute_write", gated)
    timer = holder._activity_flush_timer
    timer.cancel()
    racing = threading.Timer(0, timer.function, args=timer.args)
    racing.name = "flush-under-test"
    holder._activity_flush_timer = racing
    racing.start()
    assert taken.wait(10)

    finishers = {
        "clear": lambda: clear_session_activity_labels(holder, ended),
        "end": lambda: end_session(holder, ended, "completed"),
        "worker_end": lambda: real(lambda conn: worker_end(holder, conn, ended, {"end_reason": "completed"})),
        # Another process, or a path that never calls the coalescer.
        "raw_end": lambda: real(lambda conn: conn.execute("UPDATE sessions SET ended_at=1 WHERE id=?", (ended,))),
    }
    generation = holder._activity_coalesce_entries[ended].generation
    finisher = threading.Thread(target=finishers[finish])
    finisher.start()
    if finish in ("clear", "end"):  # these drain: the generation moves first, then they wait for the flush
        state = holder._activity_coalesce_entries[ended]
        wait_until(lambda: state.generation > generation, timeout=5.0, what="generation bump")
    else:
        finisher.join(timeout=10)
    release.set()
    finisher.join(timeout=10)
    racing.join(timeout=10)
    assert not finisher.is_alive() and not racing.is_alive()

    at, label = _activity(holder, ended)
    assert at == 1000.0, "the queued heartbeat landed on a finished session"
    if finish == "clear":
        assert label == ""
    assert _activity(holder, other)[0] == 1001.0, "the other session's heartbeat was lost"


def test_a_label_change_commits_at_once_and_supersedes_the_queued_heartbeat(holder, dirty):
    (sid,) = dirty(1)
    _touch(holder, sid, 1002.0, description="Reading file")
    assert _activity(holder, sid) == (1002.0, "Reading file")
    assert holder._activity_flush_timer is None, "nothing is dirty, so nothing waits"


def test_close_leaves_no_flush_thread(holder, dirty):
    dirty(5)
    timer = holder._activity_flush_timer
    assert timer.is_alive()
    sess_mod._close_activity_coalescer(holder)
    assert holder._activity_flush_timer is None
    timer.join(timeout=5)
    assert not timer.is_alive()
    _touch(holder, "s-0", 1002.0)  # a write racing the close is written through, never queued
    assert holder._activity_flush_timer is None
