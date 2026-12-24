"""The minute-by-minute check that ends the waits nothing else can end, and none that are still good."""
import asyncio
import threading
import time

import pytest
import pytest_asyncio

from gateway import thread_wake
from gateway.restart_when_idle import process_units
from gateway.thread_waits import LOOKS_APART_S, WaitReconciler, ending
from session_rules.launches import WAIT_LIMIT_S
from terminal_backends.process_registry import process_registry
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.waiting_gateway import WaitingGateway
from tests.waiting import async_wait_until
from tools.process_registry_delivery import settle_notification

LONG_AGO = WAIT_LIMIT_S + 60


def _note(status, reason=None, **more):
    return {"status": status, "reason": reason, **more}


@pytest.mark.parametrize("notification, how, expected, after_a_day", [
    (None, {"live": True}, None, "ceiling"),
    (None, {}, "lost", "lost"),
    (None, {"recovered": False}, None, "ceiling"),
    (_note("pending"), {}, None, "undeliverable"),
    (_note("unknown", "admission_in_progress"), {}, None, "undeliverable"),
    (_note("unknown", "legacy_consumer_handoff"), {}, "undeliverable", "undeliverable"),
    (_note("unknown", "cross_home_mismatch_parked"), {}, "undeliverable", "undeliverable"),
    (_note("terminal", "consumed"), {}, "consumed", "consumed"),
    (_note("terminal", "target_gone"), {}, "undeliverable", "undeliverable"),
    ({}, {}, "undeliverable", "undeliverable"),
])
def test_what_ends_a_wait(notification, how, expected, after_a_day):
    how = {"live": False, "recovered": True, **how}
    for expired, reason in ((False, expected), (True, after_a_day)):
        assert ending(notification, expired=expired, **how) == (reason and (reason, None))


def test_an_admitted_result_names_its_turn():
    note = _note("admitted", "fifo_accepted", admission_id="c1")
    assert ending(note, live=False, recovered=True, expired=False) == ("admitted", "c1")


# ── on a real gateway ───────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch, "matisse").boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def thread(gateway):
    return gateway.chat("thread", "matisse", thread=True)


class Clock:
    """The reconciler, and the time its next look happens at."""

    def __init__(self, gateway):
        self.now, self._reconciler = 1000.0, WaitReconciler(gateway.homes.values)

    def look(self, later=0.0):
        self.now += later
        self._reconciler.look(self.now)


@pytest.fixture
def clock(gateway):
    return Clock(gateway)


async def _dies_unseen(gateway, thread):
    """The process ends between two gateways: nobody has its result, and nobody will."""
    await thread.brief("build", gateway.starts())
    await gateway.crash()
    gateway.end_adopted()
    await gateway.boot()
    assert process_registry.get(gateway.process_id) is None and thread.wait(gateway.process_id).awaited is True


def _backdate(thread, process_id, column, seconds):
    raw_holder(thread.store)._execute_write(lambda conn: conn.execute(
        f"UPDATE work_launches SET {column}={column}-? WHERE launch_id=?", (seconds, "process:" + process_id)))


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_a_process_that_died_unseen_is_lost_on_the_second_look(gateway, thread, clock):
    await _dies_unseen(gateway, thread)
    clock.look()
    clock.look(later=LOOKS_APART_S - 1)
    assert thread.wait(gateway.process_id).awaited is True
    clock.look(later=1)
    wait = thread.wait(gateway.process_id)
    assert wait.release_reason == "lost" and wait.finished_at
    assert (str(gateway.homes["matisse"]), thread.id) in thread_wake._targets  # its lead is looked at next


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["its home was not recovered", "its recovery was put off"])
async def test_nothing_is_called_lost_that_was_never_looked_for(gateway, thread, clock, why):
    await _dies_unseen(gateway, thread)
    if why == "its home was not recovered":
        process_registry.recovered_homes.discard(gateway.homes["matisse"])
    else:
        process_registry._deferred_entries[gateway.process_id] = {"session_id": gateway.process_id}
    clock.look()
    clock.look(later=3600)
    assert thread.wait(gateway.process_id).awaited is True

    _backdate(thread, gateway.process_id, "awaited_at", LONG_AGO)
    clock.look()
    clock.look(later=LOOKS_APART_S)
    assert thread.wait(gateway.process_id).release_reason == "ceiling"


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_a_result_still_on_its_way_is_left_to_delivery(gateway, thread, clock):
    await thread.brief("build", gateway.starts())
    clock.look()
    gateway.finish()
    clock.look(later=3600)
    clock.look(later=3600)
    await gateway.deliver()
    assert thread.wait(gateway.process_id).release_reason == "admitted"


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_a_result_another_consumer_took_is_given_up(gateway, thread, clock):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    process_registry.pending_watchers.clear()
    event = gateway.receipt(gateway.process_id, "matisse")["notification"]["event"]
    with gateway.scope("matisse"):
        assert settle_notification(event, "unknown", reason="legacy_consumer_handoff")
    clock.look()
    assert thread.wait(gateway.process_id).awaited is True
    clock.look(later=LOOKS_APART_S)
    assert thread.wait(gateway.process_id).release_reason == "undeliverable"


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_after_a_day_the_brief_stops_waiting_and_the_process_runs_on(gateway, thread, clock):
    """Its watcher has to end too: while it runs, no idle restart can."""
    await thread.brief("build", gateway.starts())
    [watcher] = process_registry.pending_watchers
    process_registry.pending_watchers.clear()
    watching = asyncio.create_task(gateway.runner._run_process_watcher({**watcher, "check_interval": 0.01}))
    await async_wait_until(lambda: process_units(gateway.runner, time.time()), what="the watcher started")
    _backdate(thread, gateway.process_id, "awaited_at", LONG_AGO)

    clock.look()
    clock.look(later=LOOKS_APART_S)

    assert thread.wait(gateway.process_id).release_reason == "ceiling"
    await asyncio.wait_for(watching, 20)
    assert process_units(gateway.runner, time.time()) == []
    assert process_registry.get(gateway.process_id).exited is False
    gateway.finish()
    await gateway.deliver()
    assert not thread.follow_ups()


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_a_launch_left_open_for_a_day_is_closed_unless_it_still_runs(gateway, thread, clock):
    """Launches of processes whose end nobody recorded, which show as running for good."""
    await thread.submit("start it", script=gateway.starts())  # a person's own job, still running
    await thread.idle()
    sessions, gone = thread.store.sessions, "proc_9d3bd481"
    sessions.record_launch("process:" + gone, kind="process", launcher_profile="matisse",
                           launcher_session_id=thread.id, child_profile="matisse")
    for process_id in (gone, gateway.process_id):
        _backdate(thread, process_id, "created_at", LONG_AGO)

    def open_launches():
        return set(sessions.stale_process_launches(before=time.time() - WAIT_LIMIT_S))

    clock.look()
    assert open_launches() == {"process:" + gone, "process:" + gateway.process_id}
    clock.look(later=LOOKS_APART_S)
    assert open_launches() == {"process:" + gateway.process_id}


def test_hints_do_not_make_it_look_again():
    """Two looks a quarter of a second apart would prove nothing."""
    stop, looks, passes = threading.Event(), [], []

    def homes():
        passes.append(1)
        if len(passes) < 5:
            for _ in range(20):
                thread_wake.hint()
        else:
            stop.set()
        return []

    thread_wake.hint()
    thread_wake.Sweeper(homes, lambda: looks.append(1)).run(stop, interval=3600)
    assert len(passes) >= 5 and not looks


def test_it_looks_once_per_interval():
    stop, looks = threading.Event(), []

    def look():
        looks.append(1)
        stop.set()

    thread_wake.Sweeper(list, look).run(stop, interval=0)
    assert looks == [1]
