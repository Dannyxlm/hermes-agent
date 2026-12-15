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
