"""A follow-up turn has nobody present to approve anything. On a profile that asks first it may read, build and report,
and it never writes to a remote, however many background results led to it."""
import json

import pytest
import pytest_asyncio

from gateway.session_context import get_session_env
from tests.fixtures.waiting_gateway import WaitingGateway
from tools.terminal_tool import terminal_tool

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]


def _asks_first(home, extra):
    config = home / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "approvals:\n  mode: smart\n" + extra, encoding="utf-8")


@pytest_asyncio.fixture(params=["", "  single_query_mode: approve\n"], ids=["defaults", "finite runs trusted"])
async def gateway(request, tmp_path, monkeypatch):
    """A follow-up is finite too, but trusting a person's own one-shot runs says nothing about it."""
    gateway = WaitingGateway(tmp_path, monkeypatch)
    _asks_first(gateway.homes["default"], request.param)
    await gateway.boot()
    yield gateway
    await gateway.close()


async def test_no_background_result_carries_a_push_to_the_remote(gateway):
    lead = gateway.chat("lead")
    thread = gateway.chat("ship", thread=lead)
    pushes = []

    def pushes_and(*then):
        def script():
            pushes.append(json.loads(terminal_tool(
                "git push origin main", task_id=get_session_env("HERMES_SESSION_CHAT_ID"))))
            for step in then:
                step()
            return "pushed?"
        return script

    await thread.brief("ship it", gateway.starts("build"))
    thread.scripts.append(pushes_and(gateway.starts("tests")))
    gateway.finish("build")
    await gateway.deliver()
    assert await gateway.status(lead) == "waiting"

    thread.scripts.append(pushes_and())
    gateway.finish("tests")
    await gateway.deliver()
    assert await gateway.status(lead) == "done" and len(thread.follow_ups()) == 2
    assert [push["status"] for push in pushes] == ["blocked", "blocked"], pushes
