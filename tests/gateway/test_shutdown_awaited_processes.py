"""Stopping or restarting the gateway keeps the result of a process a thread waits on.

Closing an agent kills the processes it started and marks their output read. For a thread whose turn had already ended
that threw away the one result its lead was promised, and the thread went quiet for good.
"""
import asyncio
import threading

import pytest
import pytest_asyncio

from gateway import shutdown_waits
from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]

SIGTERM, RESTART = {}, {"restart": True, "service_restart": True}


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch).boot()
    yield gateway
    await gateway.close()


async def _reports_after_boot(gateway, thread):
    """The next boot runs exactly one follow-up turn, and it is told how the process ended."""
    process_id = gateway.process_id
    assert gateway.disposition(process_id)[0] == "pending"
    turns = len(thread.turns)
    await gateway.boot()
    assert thread.wait(process_id).release_reason is None
    await gateway.deliver()
    [follow_up] = thread.follow_ups()
    [told] = [turn.text for turn in thread.turns[turns:]]
    assert (follow_up.outcome, process_id in told) == ("completed", True)
    wait = thread.wait(process_id)
    assert (wait.release_reason, wait.continuation_admission_id) == ("admitted", follow_up.admission_id)


@pytest.mark.parametrize("how", [SIGTERM, RESTART], ids=["sigterm", "restart"])
async def test_a_stop_with_only_an_idle_thread_keeps_its_result(gateway, how):
    thread = gateway.chat("thread", thread=True)
    await thread.brief("build", gateway.starts())
    assert not gateway.runner._running_agents and thread.route in gateway.runner._agent_cache

    await gateway.stop(**how)

    assert not process_registry._running
    await _reports_after_boot(gateway, thread)


async def test_a_stop_during_a_later_turn_of_the_thread_keeps_its_result(gateway):
    thread = gateway.chat("thread", thread=True)
    await thread.brief("build", gateway.starts())
    entered, leave = threading.Event(), threading.Event()

    def somebody_asks():
        entered.set()
        assert leave.wait(20)

    await thread.submit("how is it going?", script=somebody_asks)
    await asyncio.to_thread(entered.wait, 20)
    stopping = asyncio.create_task(gateway.stop())
    while not gateway.runner._draining:
        await asyncio.sleep(0)
    leave.set()
    await stopping

    await _reports_after_boot(gateway, thread)


@pytest.mark.parametrize("cached", [True, False], ids=["the agent's close", "the last sweep"])
async def test_a_kill_that_outlasts_its_budget_is_retried_and_still_unread(gateway, monkeypatch, cached):
    thread = gateway.chat("thread", thread=True)
    await thread.brief("build", gateway.starts())
    if not cached:
        gateway.runner._agent_cache.clear()
    kill, calls, retried = process_registry.kill_process, [], threading.Event()

    def slow_once(process_id, **how):
        calls.append(how["source"])
        if len(calls) == 1:
            assert retried.wait(20)
        else:
            retried.set()
        return kill(process_id, **how)

    with monkeypatch.context() as patched:
        patched.setattr(process_registry, "kill_process", slow_once)
        patched.setattr(shutdown_waits, "_STOP_S", 0.01)
        await gateway.stop()

    assert calls[:2] == ["gateway_shutdown", "agent_close" if cached else "gateway_shutdown"]
    assert gateway.disposition(gateway.process_id)[0] == "pending"


async def test_closing_an_idle_agent_does_not_read_an_awaited_result(gateway):
    thread = gateway.chat("thread", thread=True)
    await thread.brief("build", gateway.starts())

    await asyncio.to_thread(thread.agent.close)
    assert gateway.disposition(gateway.process_id)[0] == "pending"

    await gateway.deliver()
    [follow_up] = thread.follow_ups()
    assert thread.wait(gateway.process_id).continuation_admission_id == follow_up.admission_id
    assert follow_up.outcome == "completed"
