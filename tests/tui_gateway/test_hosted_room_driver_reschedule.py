"""A real room change merits a follow-up. Finishing a follow-up must let idle rooms sleep."""

import threading

import pytest

from gateway import hosted_rooms
from tests.tui_gateway import test_hosted_room_driver_runtime as fixtures
from tests.tui_gateway.test_hosted_room_driver_runtime import FakeSessionRPC, RecordingTurnLocks
from tui_gateway.hosted_room_driver import HostedRoomBinding, HostedRoomRuntime

store = fixtures.store_fixture
db = fixtures.db


@pytest.mark.parametrize("another_change", [False, True])
def test_overlapping_room_followups_only_rearm_on_another_change(store, another_change):
    gates = {room: threading.Event() for room in ("first", "second")}
    for room in gates:
        hosted_rooms.create_room(
            store, placement="profile", room_id=room, name=room,
            members=[{"profile": "ops", "handle": "ops"}],
            authority_gateway_id="gateway-a", now=100.0)

    def prepare(binding):
        assert gates[binding.room_id].wait(10), "room was never released"

    runtime = HostedRoomRuntime(
        store=store, placement="profile", rpc=FakeSessionRPC(), turn_lock=RecordingTurnLocks(),
        rooms=[HostedRoomBinding(room, "gateway-a", 1) for room in gates],
        prepare_room=prepare, max_concurrent_rooms=2, clock=lambda: 100.0)
    # Step the supervisor here while the real room workers overlap in a controlled order.
    runtime._thread = threading.current_thread()

    def finish(room):
        worker = runtime._room_threads[room]
        gates[room].set()
        worker.join(10)
        assert not worker.is_alive()
        assert runtime.status()["last_error"] is None
        gates[room].clear()

    def scan():
        assert runtime._supervisor_wake.is_set()
        runtime._supervisor_wake.clear()
        runtime._run_cycle()

    try:
        runtime._run_cycle()
        runtime.wakeup()
        scan()  # Both slots are busy. Each room owes a pass when its slot opens.
        finish("first")
        scan()
        if another_change:
            runtime.wakeup()
            scan()  # The first replacement now owes another pass.
        finish("second")
        scan()
        finish("first")
        assert runtime._supervisor_wake.is_set() is another_change
        runtime._supervisor_wake.clear()
        finish("second")
        assert not runtime._supervisor_wake.is_set()
    finally:
        with runtime._status_lock:
            workers = tuple(runtime._room_threads.values())
        for gate in gates.values():
            gate.set()
        for worker in workers:
            worker.join(10)
        runtime._release_idle_leases()


def test_terminal_poll_cannot_consume_supervisor_wake(db, store):
    """A room change during the supervisor scan is still pending after a member observes it."""
    rpc = FakeSessionRPC(auto_complete=False)
    runtime = fixtures._runtime(store, rpc, lease_ttl_seconds=30, poll_interval_seconds=5)
    task = fixtures._identity()
    fixtures._admit(store, task)
    polling, changed, repolled = threading.Event(), threading.Event(), threading.Event()

    def on_info():
        if polling.is_set():
            repolled.set()
        else:
            polling.set()
            assert changed.wait(10)

    rpc.on_info = on_info
    runtime._thread = threading.current_thread()
    runtime.wakeup()  # The admission preceded this worker.
    runtime._supervisor_wake.clear()
    runtime._run_cycle()
    worker = runtime._room_threads[task.room_id]
    try:
        assert polling.wait(10)
        assert not runtime._wake.is_set(), "a stale admission would repeat the first member read"
        runtime.wakeup()
        changed.set()
        assert repolled.wait(10)
        assert runtime._supervisor_wake.is_set(), "a worker cleared the next supervisor pass"
    finally:
        changed.set()
        runtime._stop.set()
        runtime.wakeup()
        worker.join(10)
        assert not worker.is_alive()
        runtime._release_idle_leases()
