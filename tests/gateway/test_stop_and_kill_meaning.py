"""Three ways to end a process a thread waits for, and what each means: a person's ``/stop`` keeps its output, so the
thread reports that it was stopped; a kill in the app shows that output to whoever clicked; ``thread stop`` says the
lead wants none of it. The last one is also the only one another chat may never use."""
import pytest
import pytest_asyncio

from hermes_cli.gateway_client import GatewayRPCError
from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway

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


def _claim(lead, thread, **changed):
    return {"launch_id": "thread:" + thread.id, "launcher_profile": lead.profile, "launcher_session_id": lead.id, **changed}


async def test_a_persons_stop_is_reported_by_the_thread(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    assert (await gateway.frame(thread, "process.stop"))["killed"] == 1
    assert thread.wait(gateway.process_id).awaited is True and await gateway.status(lead) == "waiting"

    thread.scripts.append(lambda: "You stopped the build, so nothing was deployed.")
    await gateway.deliver()
    assert thread.wait(gateway.process_id).release_reason == "admitted" and gateway.process_id in thread.turns[-1].text
    assert "nothing was deployed" in await gateway.update(lead)


async def test_a_kill_in_the_app_ends_the_wait_with_its_output_read(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    killed = await gateway.frame(thread, "process.kill", process_id=gateway.process_id)
    assert killed["status"] == "killed"
    await gateway.deliver()
    assert thread.wait(gateway.process_id).release_reason == "consumed" and not thread.follow_ups()
    assert await gateway.status(lead) == "done"
    update = await gateway.update(lead)
    assert "started, I will report" in update and "was stopped." in update


async def test_a_thread_stop_takes_the_wait_back_before_the_kill(gateway, lead, thread, monkeypatch):
    await thread.brief("build", gateway.starts())
    kill, at_the_kill = process_registry.kill_process, []

    def recorded(process_id, **how):
        at_the_kill.append(thread.wait(process_id).release_reason)
        return kill(process_id, **how)

    monkeypatch.setattr(process_registry, "kill_process", recorded)
    await gateway.frame(thread, "thread.release_waits", **_claim(lead, thread))
    assert at_the_kill == ["stopped"]
    await gateway.deliver()
    assert not thread.follow_ups() and gateway.disposition(gateway.process_id) == ("terminal", "consumed")


@pytest.mark.parametrize("forged", [
    {"launcher_session_id": "somebody-else"}, {"launcher_profile": "matisse"}, {"launch_id": "thread:another"},
    {"launch_id": "process:p1"}], ids=lambda changed: next(iter(changed)))
async def test_only_the_chat_that_opened_the_thread_may(gateway, lead, thread, forged):
    await thread.brief("build", gateway.starts())
    with pytest.raises(GatewayRPCError, match="permission_denied"):
        await gateway.frame(thread, "thread.release_waits", **_claim(lead, thread, **forged))
    assert thread.wait(gateway.process_id).awaited is True and not process_registry.get(gateway.process_id).exited


async def test_a_process_this_gateway_never_met(gateway, lead, thread, monkeypatch):
    """One it could not reattach to yet still runs, and is said to. One it has no trace of is over."""
    await thread.brief("build", gateway.starts())
    met = process_registry._running.pop(gateway.process_id)
    with monkeypatch.context() as patched:
        patched.setattr(process_registry, "deferred_ids", lambda: {gateway.process_id})
        ended = await gateway.frame(thread, "thread.release_waits", **_claim(lead, thread))
        assert [(p["killed"], bool(p["error"])) for p in ended["released"]] == [(False, True)]
    assert thread.wait(gateway.process_id).finished_at is None

    ended = await gateway.frame(thread, "thread.release_waits", **_claim(lead, thread))
    assert [(p["killed"], p["error"]) for p in ended["released"]] == [(True, None)]
    assert thread.wait(gateway.process_id).finished_at is not None
    assert (await gateway.frame(thread, "thread.release_waits", **_claim(lead, thread)))["released"] == []
    process_registry._running[gateway.process_id] = met
