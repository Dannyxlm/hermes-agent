"""A member reply that lands after the driver deferred its turn (hosted-room driver).

Topical sibling of ``test_hosted_room_driver_runtime.py``, which stays inside its file-line cap.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gateway import hosted_room_driver as state
from tests.tui_gateway import test_hosted_room_driver_runtime as runtime_fixtures
from tests.tui_gateway.test_hosted_room_driver_runtime import BINDING, FakeSessionRPC, _admit, _identity, _runtime

db = runtime_fixtures.db
store = runtime_fixtures.store_fixture


def _defer_running_attempt(store, runtime, identity, lease):
    """Start ``identity``'s next attempt, lose observation of it, and defer it (member_unavailable)."""
    attempt = state.start_task(
        store, identity, lease, placement="profile",
        expected_cancel_generation=state.get_task(store, identity, placement="profile")["cancel_generation"],
        clock=runtime.clock)
    state.mark_attempt_indeterminate(store, attempt, lease, placement="profile", clock=runtime.clock)
    task = state.get_task(store, identity, placement="profile")
    runtime._fenced(state.defer_indeterminate_task, None, task, lease, reason="member_unavailable")
    assert state.get_task(store, identity, placement="profile")["status"] == "deferred"
    return attempt


def _deferred_attempt(store, runtime, identity):
    lease = runtime._ensure_lease(BINDING)
    _admit(store, identity)
    return _defer_running_attempt(store, runtime, identity, lease), lease


def _late_receipt(text: str) -> dict[str, Any]:
    return {"status": "settled", "settlement_id": "reply:late", "message_id": "reply:late", "text": text}


def test_late_reply_settles_its_own_deferred_attempt(db: Path, store):
    """A member that finishes after the driver deferred its turn (member_unavailable) still
    answered this exact attempt: its terminal callback settles the task with that reply instead
    of leaving it deferred behind a Retry that would run the turn again."""
    identity = _identity()
    runtime = _runtime(store, FakeSessionRPC(auto_complete=False), lease_ttl_seconds=30)
    attempt, _ = _deferred_attempt(store, runtime, identity)

    runtime._on_terminal(BINDING, attempt, _late_receipt("Ready 40 s after the deferral."))

    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "settled"
    assert task["execution_generation"] == attempt.execution_generation
    assert task["result"]["text"] == "Ready 40 s after the deferral."


def test_late_reply_never_settles_a_retried_deferred_turn(db: Path, store):
    """Once Retry requeued the turn the old attempt's reply is stale: it must not settle it."""
    identity = _identity()
    runtime = _runtime(store, FakeSessionRPC(auto_complete=False), lease_ttl_seconds=30)
    attempt, lease = _deferred_attempt(store, runtime, identity)
    state.requeue_deferred_task(
        store, identity, lease, placement="profile",
        expected_execution_generation=attempt.execution_generation,
        expected_cancel_generation=attempt.cancel_generation, clock=runtime.clock)

    runtime._on_terminal(BINDING, attempt, _late_receipt("Stale reply from the first attempt."))

    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "queued"
    assert task["result"] is None


def test_late_reply_of_an_older_generation_never_settles_a_newer_deferred_attempt(db: Path, store):
    """Retry ran the turn again (generation 2) and that attempt was deferred too: the first
    attempt's late reply belongs to generation 1 and must leave generation 2 deferred."""
    identity = _identity()
    runtime = _runtime(store, FakeSessionRPC(auto_complete=False), lease_ttl_seconds=30)
    first, lease = _deferred_attempt(store, runtime, identity)
    state.requeue_deferred_task(
        store, identity, lease, placement="profile",
        expected_execution_generation=first.execution_generation,
        expected_cancel_generation=first.cancel_generation, clock=runtime.clock)
    second = _defer_running_attempt(store, runtime, identity, lease)
    assert second.execution_generation != first.execution_generation

    runtime._on_terminal(BINDING, first, _late_receipt("Stale reply from the first attempt."))

    task = state.get_task(store, identity, placement="profile")
    assert task["status"] == "deferred"
    assert task["execution_generation"] == second.execution_generation
    assert task["result"] == {"reason": "member_unavailable", "retryable": True}
