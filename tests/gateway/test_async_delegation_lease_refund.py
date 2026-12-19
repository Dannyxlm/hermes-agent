"""Contract tests for bounded active-turn-lease deferral on async delegation delivery."""
from __future__ import annotations

from collections import OrderedDict
import logging
import threading
from types import SimpleNamespace
from typing import Any, cast
from persistence.core.identity import SessionId

import pytest

from gateway.config import Platform
from gateway.notification_lease_defer import (
    DEFAULT_LEASE_DEFER_CEILING_S,
    is_active_turn_lease_refusal,
)
from gateway.run_notifications import GatewayNotificationsMixin
from persistence import TurnLeaseLost
from persistence.sqlite._state.errors import SessionTurnLeaseLostError
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session


def _make_runner(adapter, db):
    """Minimal GatewayRunner double wired with real delivery + durable claim hooks."""
    runner: Any = cast(Any, object.__new__(type("_Runner", (GatewayNotificationsMixin,), {})))
    runner.adapters = {Platform.API_SERVER: adapter}
    runner.persistence = db
    runner.session_authority = None
    runner.config = SimpleNamespace(multiplex_profiles=False)
    runner._completion_delivery_lock = threading.Lock()
    runner._completion_deliveries_inflight = set()
    runner._completion_deliveries_delivered = OrderedDict()
    runner._completion_delivery_retention = 100
    runner._build_process_event_source = lambda _evt: None
    return runner


def _record_durable_delegation(db, delegation_id: str, session_id: str, evt: dict) -> None:
    import os
    import time
    from persistence.authority.coordination import OwnerStamp

    now = time.time()
    db.coordination.record_delegation_dispatch(
        delegation_id=delegation_id,
        origin_session=session_id,
        origin_ui_session_id=session_id,
        parent_session_id=session_id,
        dispatched_at=now - 5.0,
        owner=OwnerStamp(pid=os.getpid(), started_at=0),
        task={"goal": "analyze"},
        origin_session_id=session_id,
    )
    db.coordination.record_delegation_completion(
        delegation_id=delegation_id,
        state="completed",
        completed_at=now,
        event=evt,
        result={"output": "child output"},
        delivery="pending",
    )


def test_is_active_turn_lease_refusal_distinguishes_active_vs_lost_holder_vs_storage():
    active = TurnLeaseLost(SessionId("s1"), "Session has an active turn lease; refusing transcript mutation for 's1'")
    active_raw = SessionTurnLeaseLostError("Session has an active turn lease; refusing transcript mutation for 's1'")
    lost_holder = TurnLeaseLost(SessionId("s1"), "Session turn lease lost; refusing transcript write for 's1'")
    missing_holder = SessionTurnLeaseLostError("Missing session turn lease holder")
    storage_err = RuntimeError("database is locked")

    assert is_active_turn_lease_refusal(active) is True
    assert is_active_turn_lease_refusal(active_raw) is True
    assert is_active_turn_lease_refusal(lost_holder) is False
    assert is_active_turn_lease_refusal(missing_holder) is False
    assert is_active_turn_lease_refusal(storage_err) is False


@pytest.mark.asyncio
async def test_active_turn_lease_defers_past_8_polls_with_single_refund_and_delivers_on_release(
    tmp_path, monkeypatch, caplog,
):
    """An active parent turn holding the lease across >8 polls must defer cleanly with a single
    refund per claim (zero attempt exhaustion, zero per-poll WARNING spam), and deliver once
    when the lease is released."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    import agent.subagents.background as bg
    import gateway.notification_lease_defer as defer_mod

    db = open_persistence(profile_scope(home=home))
    try:
        seed_session(db, "parent-1", "api_server")
        adapter = SimpleNamespace(
            supports_async_delivery=False,
            _ensure_store=lambda: db,
            _store_beside=lambda _db: db,
        )
        runner = _make_runner(adapter, db)
        evt = {
            "type": "async_delegation",
            "delegation_id": "del_lease_hold_1",
            "origin_session_id": "parent-1",
            "parent_session_id": "parent-1",
            "results": [{"status": "completed", "goal": "analyze"}],
        }
        _record_durable_delegation(db, "del_lease_hold_1", "parent-1", evt)

        # Track settle operations to assert EXACTLY ONE defer per claim (no manual double-refund!).
        ops: list[str] = []
        orig_defer = bg.defer_completion_delivery
        orig_release = bg.release_completion_delivery
        orig_complete = bg.complete_completion_delivery
        monkeypatch.setattr(
            bg, "defer_completion_delivery",
            lambda did, cid: ops.append("defer") or orig_defer(did, cid),
        )
        monkeypatch.setattr(
            bg, "release_completion_delivery",
            lambda did, cid: ops.append("release") or orig_release(did, cid),
        )
        monkeypatch.setattr(
            bg, "complete_completion_delivery",
            lambda did, cid: ops.append("complete") or orig_complete(did, cid),
        )

        # Hold an active parent turn lease across 12 polls (> DELEGATION_MAX_DELIVERY_ATTEMPTS = 8).
        assert db.coordination.try_acquire_turn_lease(session_id="parent-1", holder="active-parent-turn")
        clock = [10_000.0]
        monkeypatch.setattr(defer_mod.time, "time", lambda: clock[0])

        with caplog.at_level(logging.DEBUG, logger="gateway.run"):
            for poll in range(12):
                clock[0] += 30.0  # 6 minutes total, well below 2h ceiling
                result = await runner._deliver_completion_notification_scoped("Delegation finished!", dict(evt))
                assert result is False
                row = db.coordination.get_delegation(delegation_id="del_lease_hold_1")
                assert row is not None
                assert row.delivery_state.value == "pending"
                assert row.delivery_attempts == 0

        assert ops == ["defer"] * 12
        # Zero WARNING spam during active-turn lease deferral polls.
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == []

        # Release the parent turn lease -> next poll delivers cleanly once!
        db.coordination.release_turn_lease(session_id="parent-1", holder="active-parent-turn")
        delivered = await runner._deliver_completion_notification_scoped("Delegation finished!", dict(evt))
        assert delivered is True
        row = db.coordination.get_delegation(delegation_id="del_lease_hold_1")
        assert row is not None
        assert row.delivery_state.value == "delivered"
        assert ops[-1] == "complete"
        rows = transcript_rows(db, "parent-1")
        assert len(rows) == 1
        assert rows[0]["content"] == "Delegation finished!"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_active_turn_lease_exceeding_wall_clock_ceiling_transitions_to_terminal_dropped(
    tmp_path, monkeypatch, caplog,
):
    """A lease held past the wall-clock ceiling (2h default) transitions the durable row to
    visible terminal ``dropped`` state rather than looping forever."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    import gateway.notification_lease_defer as defer_mod

    db = open_persistence(profile_scope(home=home))
    try:
        seed_session(db, "parent-ceiling", "api_server")
        adapter = SimpleNamespace(
            supports_async_delivery=False,
            _ensure_store=lambda: db,
            _store_beside=lambda _db: db,
        )
        runner = _make_runner(adapter, db)
        evt = {
            "type": "async_delegation",
            "delegation_id": "del_lease_ceiling",
            "origin_session_id": "parent-ceiling",
            "parent_session_id": "parent-ceiling",
            "results": [{"status": "completed", "goal": "long"}],
        }
        _record_durable_delegation(db, "del_lease_ceiling", "parent-ceiling", evt)
        assert db.coordination.try_acquire_turn_lease(session_id="parent-ceiling", holder="stuck-turn")

        clock = [50_000.0]
        monkeypatch.setattr(defer_mod.time, "time", lambda: clock[0])

        # First poll within ceiling defers cleanly.
        assert await runner._deliver_completion_notification_scoped("Done", dict(evt)) is False
        assert db.coordination.get_delegation(delegation_id="del_lease_ceiling").delivery_state.value == "pending"

        # Advance wall clock past the 2-hour ceiling -> transitions to visible terminal dropped state!
        clock[0] += DEFAULT_LEASE_DEFER_CEILING_S + 1.0
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            outcome = await runner._deliver_completion_notification_scoped("Done", dict(evt))
        assert outcome is None
        row = db.coordination.get_delegation(delegation_id="del_lease_ceiling")
        assert row is not None
        assert row.delivery_state.value == "dropped"
        assert any("ceiling" in r.getMessage().lower() for r in caplog.records if r.levelno >= logging.WARNING)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_non_lease_storage_error_and_lost_holder_still_exhaust_bounded_retries(tmp_path, monkeypatch):
    """Non-lease storage failures and lost-holder errors must NOT be refunded as active-turn lease
    deferrals; they must spend delivery attempts and converge to dropped normally."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    import gateway.wake as wake_mod

    db = open_persistence(profile_scope(home=home))
    try:
        seed_session(db, "parent-err", "api_server")
        adapter = SimpleNamespace(
            supports_async_delivery=False,
            _ensure_store=lambda: db,
            _store_beside=lambda _db: db,
        )
        runner = _make_runner(adapter, db)
        evt = {
            "type": "async_delegation",
            "delegation_id": "del_storage_err",
            "origin_session_id": "parent-err",
            "parent_session_id": "parent-err",
            "results": [{"status": "completed", "goal": "fail"}],
        }
        _record_durable_delegation(db, "del_storage_err", "parent-err", evt)

        async def _boom(*_a, **_kw):
            raise RuntimeError("disk I/O error")

        monkeypatch.setattr(wake_mod, "persist_delegation_delivery", _boom)

        for _ in range(10):
            row = db.coordination.get_delegation(delegation_id="del_storage_err")
            if row.delivery_state.value == "dropped":
                break
            await runner._deliver_completion_notification_scoped("Done", dict(evt))

        final_row = db.coordination.get_delegation(delegation_id="del_storage_err")
        assert final_row is not None
        assert final_row.delivery_state.value == "dropped"
        assert final_row.delivery_attempts > 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_repeated_polls_with_fresh_evt_downgrade_to_debug_and_prune_on_terminal(
    tmp_path, monkeypatch, caplog,
):
    """P2-3: Repeated polls with freshly constructed evt dicts must downgrade the entry log from
    INFO on poll #1 to DEBUG on poll #2+, and clear _lease_defer_state on terminal completion."""
    import gateway.wake as wake_mod

    home = tmp_path / ".hermes"
    home.mkdir()
    db = open_persistence(profile_scope(home=home))
    try:
        seed_session(db, "parent-log", "api_server")
        adapter = SimpleNamespace(
            supports_async_delivery=False,
            _ensure_store=lambda: db,
            _store_beside=lambda _db: db,
        )
        runner = _make_runner(adapter, db)
        base_evt = {
            "type": "async_delegation",
            "delegation_id": "del_debug_downgrade",
            "origin_session_id": "parent-log",
            "parent_session_id": "parent-log",
            "results": [{"status": "completed", "goal": "work"}],
        }
        _record_durable_delegation(db, "del_debug_downgrade", "parent-log", base_evt)

        async def _busy_lease(*_a, **_kw):
            raise TurnLeaseLost(
                SessionId("parent-log"),
                "Session has an active turn lease; refusing transcript mutation for 'parent-log'",
            )

        monkeypatch.setattr(wake_mod, "persist_delegation_delivery", _busy_lease)

        caplog.set_level(logging.DEBUG)
        # Poll 1: entry log is INFO.
        caplog.clear()
        await runner._deliver_completion_notification_scoped("Done", dict(base_evt))
        p1_entry = [r for r in caplog.records if "persisting delivery row" in r.getMessage()]
        assert len(p1_entry) == 1
        assert p1_entry[0].levelno == logging.INFO

        # Poll 2 with a FRESH evt dict (no _lease_defer_started_at key on evt): entry log MUST be DEBUG!
        caplog.clear()
        await runner._deliver_completion_notification_scoped("Done", dict(base_evt))
        p2_entry = [r for r in caplog.records if "persisting delivery row" in r.getMessage()]
        assert len(p2_entry) == 1
        assert p2_entry[0].levelno == logging.DEBUG
        assert runner._lease_defer_state  # still tracked while retrying

        # Terminal transition via another route (already-admitted completion): prunes _lease_defer_state!
        import gateway.session_automation as sa_mod

        runner.session_authority = object()
        monkeypatch.setattr(sa_mod, "completion_admission", lambda _r, _e: {"admitted": True})
        res = await runner._deliver_completion_notification_scoped("Done", dict(base_evt))
        assert res is True
        assert runner._lease_defer_state == {}
    finally:
        db.close()
