"""A result a thread's brief waits for has one consumer, the gateway, whoever else has the thread open.

A Desktop view that took it would answer the person looking at the thread and leave its lead waiting. A view that
merely put it back would spin, so it never meets one on the queue the views share.
"""
import queue

import pytest
import pytest_asyncio

from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway
from tools.process_registry_delivery import restore_process_completions
from tui_gateway.session_notifications import _notif_handle_event

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch).boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def thread(gateway):
    return gateway.chat("thread", thread=True)


def _queued():
    return process_registry.completion_queue.qsize(), process_registry.awaited_completion_queue.qsize()


async def _continues(gateway, thread):
    await gateway.deliver()
    [follow_up] = thread.follow_ups()
    assert thread.wait(gateway.process_id).continuation_admission_id == follow_up.admission_id
    assert _queued() == (0, 0)


async def test_a_live_exit_is_left_to_the_gateways_watcher(gateway, thread):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    assert _queued() == (0, 0)
    await _continues(gateway, thread)


async def test_a_restored_result_is_queued_for_the_gateway_only(gateway, thread):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    process_registry.pending_watchers.clear()  # the watcher is lost
    gateway.offer_receipts()
    gateway.offer_receipts()  # and the next sweep does not offer it twice
    assert _queued() == (0, 1)
    await _continues(gateway, thread)


async def test_a_watcher_that_gave_up_hands_it_to_the_gateway(gateway, thread, monkeypatch):
    from gateway import run_notifications

    async def refused(*_args, **_kwargs):
        return False

    monkeypatch.setattr(run_notifications, "_MAX_COMPLETION_INJECTION_ATTEMPTS", 1)
    await thread.brief("build", gateway.starts())
    gateway.finish()
    with monkeypatch.context() as patched:
        patched.setattr(gateway.runner, "_enqueue_process_completion_notification", refused)
        [watcher] = process_registry.pending_watchers
        await gateway.runner._run_process_watcher({**watcher, "check_interval": 0})
    process_registry.pending_watchers.clear()
    assert _queued() == (0, 1)
    await _continues(gateway, thread)


@pytest.mark.parametrize("owned", [False, True], ids=["poller", "end-of-turn drain"])
async def test_a_view_that_meets_one_gives_it_to_the_gateway(gateway, thread, owned):
    await thread.brief("build", gateway.starts())
    gateway.finish()
    process_registry.pending_watchers.clear()
    event = gateway.receipt(gateway.process_id)["notification"]["event"]
    process_registry.completion_queue.put(event)
    assert process_registry.drain_notifications(thread.route, owns_event=lambda _event: True) == []
    event = process_registry.completion_queue.get_nowait()

    handled = _notif_handle_event(
        thread.id, {"session_key": thread.route}, event, set(), process_registry, None, None, owned=owned)

    assert handled is True and _queued() == (0, 1)
    await _continues(gateway, thread)


async def test_a_process_without_that_queue_leaves_the_result_alone(gateway, thread):
    """A dashboard or a CLI that shares the profile restores its own results, not this one."""
    await thread.brief("build", gateway.starts())
    gateway.finish()
    theirs = queue.Queue()
    restore_process_completions(theirs)
    assert theirs.empty() and gateway.disposition(gateway.process_id)[0] == "pending"
    await _continues(gateway, thread)


async def test_a_persons_own_job_still_reaches_the_view(gateway, thread):
    await thread.submit("start it", script=gateway.starts())
    await thread.idle()
    gateway.finish()
    assert _queued() == (1, 0)
    process_registry.completion_queue.get_nowait()
