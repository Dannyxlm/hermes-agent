"""``thread stop`` while the thread is still at work: what a turn starts, or is just starting, during the stop ends with
it, is named to the lead, and never continues the thread, not even under the lead's next message."""
import contextvars
import threading

import pytest
import pytest_asyncio

from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway
from tests.waiting import async_wait_until
from tools import process_waits, thread_tool

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch).boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def lead(gateway):
    return gateway.chat("lead")


@pytest.fixture
def thread(gateway, lead):
    return gateway.chat("rebuild", thread=lead)


async def _send(thread, name, script):
    """The lead's message, with its turn still running."""
    await thread.submit(name, request_id="thread-send-" + name, finite=True, script=script)
    await async_wait_until(lambda: not thread.scripts, what=f"{name} to start")


async def _stop(gateway, lead, thread):
    out = await gateway.tool(lead, action="stop", thread_id=thread.id)
    assert out["success"], out
    return out


def _killed(out):
    return {process["id"]: process["killed"] for process in out.get("stopped_background", ())}


async def _nothing_follows(gateway, lead, thread, status="stopped"):
    turns = len(thread.turns)
    assert not process_registry._running
    assert await gateway.status(lead) == status
    await gateway.deliver()
    assert len(thread.turns) == turns and not thread.store.sessions.open_waits()


async def test_a_follow_up_that_restarts_the_build_a_stop_killed_is_stopped_too(gateway, lead, thread):
    await thread.brief("build", gateway.starts("front", "back"))
    back = process_registry.get(gateway.process_id)
    gateway.finish("front")

    def restarts():
        assert back._completion_event.wait(20)  # it sees the stop's kill before the stop reaches it
        gateway.starts("again")()

    thread.scripts.append(gateway.works_until_stopped(thread, restarts))
    await gateway.deliver(settle=False)
    await async_wait_until(lambda: len(thread.turns) == 2, what="the follow-up to start")

    out = await _stop(gateway, lead, thread)

    await thread.idle()
    assert _killed(out) == dict.fromkeys(gateway.process_ids[1:], True) and "warning" not in out
    assert thread.wait(gateway.process_id).release_reason == "stopped"
    await _nothing_follows(gateway, lead, thread)
    assert await gateway.update(lead) is None


@pytest.mark.parametrize("left_behind", [False, True], ids=["ends in the turn", "outlives the turn"])
@pytest.mark.parametrize("follow_up", [False, True], ids=["brief", "follow-up"])
async def test_a_build_just_starting_at_a_stop_ends_with_it(gateway, lead, thread, monkeypatch, follow_up, left_behind):
    """The process runs before its wait is recorded, and an interrupted agent waits only so long for a tool call."""
    starting, turn_ended = threading.Event(), threading.Event()
    record, calls = process_waits._record_wait, []

    def records_late(session, turn):
        if len(gateway.jobs) == int(follow_up):
            starting.set()
            assert (turn_ended if left_behind else thread.agent.interrupted).wait(20)
        return record(session, turn)

    def works():
        call = threading.Thread(target=contextvars.copy_context().run, args=(gateway.starts("late"),))
        calls.append(call)
        call.start()
        assert thread.agent.interrupted.wait(20)
        if not left_behind:
            call.join(20)

    monkeypatch.setattr(process_waits, "_record_wait", records_late)
    if follow_up:
        await thread.brief("build", gateway.starts("front"))
        gateway.finish("front")
        thread.scripts.append(works)
        await gateway.deliver(settle=False)
    else:
        await _send(thread, "build", works)
    await async_wait_until(starting.is_set, what="the build to start")
    [late] = process_registry._running

    out = await _stop(gateway, lead, thread)

    await thread.idle()
    turn_ended.set()
    calls[0].join(20)
    assert process_registry.get(late).termination_source == "thread.stop"
    assert "warning" not in out and _killed(out) == ({} if left_behind else {late: True})
    await _nothing_follows(gateway, lead, thread)
    await thread.brief("next")
    assert not thread.store.sessions.open_waits() and await gateway.status(lead) == "done"


async def test_stopping_after_a_failed_brief_ends_the_build_it_left_running(gateway, lead, thread):
    def fails():
        gateway.starts()()
        raise RuntimeError("the model gave up")

    await thread.brief("build", fails)
    assert thread.wait(gateway.process_id).release_reason == "root_ended" and process_registry._running

    out = await _stop(gateway, lead, thread)

    assert _killed(out) == {gateway.process_id: True} and not {"note", "warning"} & set(out)
    await _nothing_follows(gateway, lead, thread, status="failed")
    await thread.brief("next")
    assert thread.wait(gateway.process_id).release_reason == "stopped" and await gateway.status(lead) == "done"


async def test_the_next_message_after_a_stop_can_wait_again(gateway, lead, thread):
    await _send(thread, "build", gateway.works_until_stopped(thread, gateway.starts("first")))
    await async_wait_until(lambda: gateway.jobs, what="the build to start")
    out = await _stop(gateway, lead, thread)
    await thread.idle()
    assert out["status"] == "stopping" and _killed(out) == {gateway.process_id: True}

    await thread.brief("again", gateway.starts("second"))
    assert await gateway.status(lead) == "waiting" and thread.wait(gateway.process_id).awaited
    gateway.finish("second")
    await gateway.deliver()
    assert await gateway.status(lead) == "done" and "finished: done." in await gateway.update(lead)


async def test_a_message_whose_turn_starts_during_the_stop_leaves_nothing_behind(gateway, lead, thread, monkeypatch):
    """The turn the stop first saw ends by itself, and the next one starts a build before the stop reaches it."""
    first_ends = threading.Event()
    await _send(thread, "one", lambda: first_ends.wait(20) and "done")
    await thread.submit("two", request_id="thread-send-two", finite=True,
                        script=gateway.works_until_stopped(thread, gateway.starts("second")))
    release, releases = thread_tool._stop_background, []

    async def then_the_next_turn_starts(client, at):
        ended = await release(client, at)
        releases.append(ended)
        if len(releases) == 1:
            first_ends.set()
            await async_wait_until(lambda: gateway.jobs, what="the second message's build to start")
        return ended

    monkeypatch.setattr(thread_tool, "_stop_background", then_the_next_turn_starts)

    out = await _stop(gateway, lead, thread)

    await thread.idle()
    assert out["status"] == "stopping" and _killed(out) == {gateway.process_id: True}
    await _nothing_follows(gateway, lead, thread)


@pytest.mark.parametrize("noticed", [True, False], ids=["its watcher has ended", "its watcher has not noticed"])
async def test_a_given_up_process_is_watched_again_for_the_next_message(gateway, lead, thread, noticed):
    await thread.brief("build", gateway.starts())
    process = process_registry.get(gateway.process_id)
    assert thread.store.sessions.release_wait("process:" + process.id, "ceiling")
    process_registry.stop_waiting(process.id)
    if noticed:
        watcher = process_registry.pending_watchers.pop()
        await gateway.runner._run_process_watcher({**watcher, "check_interval": 0})  # returns: nobody waits for it

    def polls():
        for _ in range(2):
            gateway.manage("poll", process.id)

    await thread.brief("how is it going?", polls)
    assert thread.wait(process.id).awaited is True
    assert [w["session_id"] for w in process_registry.pending_watchers] == [process.id] * (1 if noticed else 2)
    gateway.finish()
    await gateway.deliver()
    assert [row.outcome for row in thread.follow_ups()] == ["completed"] and process.id in thread.turns[-1].text
