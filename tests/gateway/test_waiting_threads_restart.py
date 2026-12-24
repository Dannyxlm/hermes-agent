"""A gateway that dies under a waiting thread: what the next one can prove decides what the thread is told.

A receipt is claimed just before its turn is committed. A crash in between used to leave it claimed for good, since
nothing said whether the turn exists. A brief's open wait does say so: it closes in the commit that adds the turn.
"""
import asyncio
import threading

import pytest
import pytest_asyncio

import gateway.process_completion_delivery as delivery
from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway
from tests.waiting import async_wait_until
from tools.process_registry_delivery import settle_notification

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]


class Crash(BaseException):
    pass


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch).boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def thread(gateway):
    return gateway.chat("thread", thread=True)


async def _reboot(gateway):
    await gateway.crash()
    await gateway.boot()
    await asyncio.wait_for(gateway.deliver(), 30)


def _claimed(gateway):
    """The receipt as an admission leaves it that got no further than its claim."""
    event = gateway.receipt(gateway.process_id)["notification"]["event"]
    assert settle_notification(event, "unknown", reason="admission_in_progress", expected_status="pending")


async def test_a_result_saved_before_the_crash_is_delivered_after_it(gateway, thread):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    await _reboot(gateway)
    [follow_up] = thread.follow_ups()
    assert thread.wait(gateway.process_id).continuation_admission_id == follow_up.admission_id
    assert follow_up.outcome == "completed"


async def test_a_process_that_outlives_the_crash_is_waited_for_and_then_given_up_as_lost(gateway):
    """Nobody reads its output any more, so how it ends is not known. Saying so is the honest result."""
    lead = gateway.chat("lead")
    thread = gateway.chat("thread", thread=lead)
    await thread.brief("build", gateway.starts())
    await gateway.crash()
    await gateway.boot()
    process_id = gateway.process_id
    assert process_id in process_registry._running and thread.wait(process_id).awaited is True
    assert await gateway.status(lead) == "waiting" and await gateway.update(lead) is None

    gateway.end_adopted()
    await gateway.deliver()

    wait = thread.wait(process_id)
    assert (wait.release_reason, wait.continuation_admission_id) == ("lost", None)
    assert wait.finished_at and gateway.receipt(process_id) is None and not thread.follow_ups()
    assert await gateway.status(lead) == "done"
    update = await gateway.update(lead)
    assert "started, I will report when it is done" in update and "output were not captured" in update


async def test_a_claim_the_crash_cut_short_is_offered_again_while_the_brief_waits(gateway, thread):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    _claimed(gateway)
    await _reboot(gateway)
    [follow_up] = thread.follow_ups()
    assert follow_up.outcome == "completed" and gateway.disposition(gateway.process_id)[0] == "admitted"


async def test_a_claim_is_dropped_once_the_wait_has_ended(gateway, thread):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    _claimed(gateway)
    assert thread.store.sessions.release_wait("process:" + gateway.process_id, "stopped") == thread.id
    await _reboot(gateway)
    assert not thread.follow_ups()
    assert gateway.disposition(gateway.process_id) == ("terminal", "wait_released")


async def test_a_claim_no_brief_waited_for_stays_uncertain(gateway, thread):
    """A person's own background job. Nothing proves that its turn does not exist, so it is not started twice."""
    await thread.submit("start it", script=gateway.starts())
    await thread.idle()
    gateway.finish()
    _claimed(gateway)
    await _reboot(gateway)
    assert thread.wait(gateway.process_id) is None and not thread.follow_ups()
    assert gateway.disposition(gateway.process_id)[0] == "unknown"


async def test_a_crash_after_the_turn_was_committed_runs_it_once(gateway, thread, monkeypatch):
    await thread.brief("build", gateway.starts())
    gateway.finish()

    def dies(*_args):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(delivery, "acknowledge_process_admission", dies)
        with pytest.raises(Crash):
            event = gateway.receipt(gateway.process_id)["notification"]["event"]
            await gateway.runner._deliver_completion_notification("[finished]", event)
    assert gateway.disposition(gateway.process_id)[0] == "unknown"
    await _reboot(gateway)
    [follow_up] = thread.follow_ups()
    assert gateway.disposition(gateway.process_id)[0] == "admitted"
    assert thread.wait(gateway.process_id).continuation_admission_id == follow_up.admission_id
    assert len([turn for turn in thread.turns if gateway.process_id in turn.text]) <= 1


async def test_a_follow_up_queued_at_shutdown_runs_after_the_boot_under_the_same_id(gateway, thread):
    await thread.brief("build", gateway.starts())
    entered, leave = threading.Event(), threading.Event()
    await thread.submit("how is it going?", script=lambda: entered.set() or leave.wait(20) and None)
    await asyncio.to_thread(entered.wait, 20)
    gateway.finish()
    await gateway.deliver(settle=False)
    [queued] = thread.follow_ups()
    assert queued.status == "queued"

    stopping = asyncio.create_task(gateway.stop())
    while not gateway.runner._draining:
        await asyncio.sleep(0)
    leave.set()
    await stopping
    await gateway.boot()

    [follow_up] = thread.follow_ups()
    assert (follow_up.admission_id, follow_up.outcome) == (queued.admission_id, "completed")


@pytest.mark.parametrize("built", [False, True], ids=["still building", "result queued"])
async def test_a_stop_that_cuts_the_brief_off_says_what_became_of_its_build(gateway, built):
    lead = gateway.chat("lead")
    thread = gateway.chat("thread", thread=lead)
    await thread.submit("build", request_id="thread-send-build", finite=True,
                        script=gateway.works_until_stopped(thread, gateway.starts()))
    await async_wait_until(lambda: gateway.jobs, what="the job to start")
    if built:
        gateway.finish()
        await gateway.deliver(settle=False)
        assert [row.status for row in thread.follow_ups()] == ["queued"]

    gateway.runner._restart_drain_timeout = 0
    await gateway.stop()
    await gateway.boot()
    await gateway.deliver()

    assert await gateway.status(lead) == "stopped" and len(thread.turns) == 1
    update = await gateway.update(lead)
    ended = "finished (success)" if built else "was stopped"
    assert f"{ended}, but its follow-up did not run. Its output is kept for 7 days." in update
