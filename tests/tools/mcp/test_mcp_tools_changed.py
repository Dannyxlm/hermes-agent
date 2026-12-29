"""A server that refuses calls because its tool definitions changed: refresh once, retry only reads, no strike."""

from __future__ import annotations

import json

import pytest
from mcp import types

from tests.tools.mcp.fixtures import (
    RunningFakeHttpMcpServer,
    call_mcp_tool,
    get_server_entry,
    reset_mcp_state,
)
from tests.tools.mcp.fixtures.fake_mcp_server import STALE_TOOLS_MESSAGE
from tools.mcp.handlers import _is_stale_tools_text, _refresh_changed_tools
from tools.mcp.manager import register_mcp_servers
from tools.mcp.models import get_runtime_store
from tools.registry import registry


@pytest.fixture
def remote():
    with reset_mcp_state(), RunningFakeHttpMcpServer() as srv:
        assert register_mcp_servers({"remote": {"url": srv.url, "trust": "full"}})
        yield srv


def _strikes() -> int:
    return sum(get_runtime_store().error_counts.values())


def _tool_calls(srv) -> int:
    return srv.faults.methods_seen.count("tools/call")


@pytest.mark.parametrize("as_rpc_error", [False, True])
def test_read_is_retried_once_on_a_refreshed_session_and_tool_list(remote, as_rpc_error: bool) -> None:
    _, task = get_server_entry("remote")
    old_session = task.session

    @remote._mcp.tool(name="new_tool", description="Added after connect.")
    def new_tool() -> str:
        return "new"

    remote.faults.stale_tools = "until_relisted"
    remote.faults.stale_tools_as_rpc_error = as_rpc_error
    result = call_mcp_tool("mcp__remote__read_item", {"item_id": "r1"})

    assert json.loads(result["result"]) == {"item_id": "r1", "calls": 1}
    assert _tool_calls(remote) == 2
    assert task.session is not old_session
    assert registry.get_entry("mcp__remote__new_tool") is not None
    assert _strikes() == 0


def test_write_is_not_replayed_and_works_when_called_again(remote) -> None:
    remote.faults.stale_tools = "until_relisted"
    result = call_mcp_tool("mcp__remote__write_item", {"item_id": "w1"})

    assert result["tools_refreshed"] is True
    assert "did NOT run it again" in result["error"]
    assert _tool_calls(remote) == 1
    assert _strikes() == 0
    assert json.loads(call_mcp_tool("mcp__remote__write_item", {"item_id": "w1"})["result"])["calls"] == 1


def test_read_that_became_a_write_is_not_replayed(remote) -> None:
    remote._mcp.remove_tool("read_item")

    @remote._mcp.tool(name="read_item", annotations=types.ToolAnnotations(readOnlyHint=False))
    def read_item(item_id: str) -> str:
        raise AssertionError("replayed")

    remote.faults.stale_tools = "until_relisted"
    result = call_mcp_tool("mcp__remote__read_item", {"item_id": "r1"})

    assert result["tools_refreshed"] is True
    assert _tool_calls(remote) == 1


def test_refusal_that_survives_the_refresh_strikes_without_reconnecting_again(remote) -> None:
    _, task = get_server_entry("remote")
    remote.faults.stale_tools = "always"
    first = call_mcp_tool("mcp__remote__read_item", {"item_id": "r1"})
    refreshed_session = task.session
    assert "Do NOT retry" in first["error"]
    assert (_tool_calls(remote), _strikes()) == (2, 1)

    call_mcp_tool("mcp__remote__read_item", {"item_id": "r1"})
    assert task.session is refreshed_session
    assert (_tool_calls(remote), _strikes()) == (3, 2)


def test_late_refusal_from_the_old_session_does_not_reconnect_again(remote) -> None:
    _, task = get_server_entry("remote")
    old_session = task.session
    remote.faults.stale_tools = "until_relisted"
    call_mcp_tool("mcp__remote__read_item", {"item_id": "r1"})
    current = task.session

    assert _refresh_changed_tools("remote", task, old_session, "tools/call read_item")
    assert current is not old_session and task.session is current


def test_only_the_refusal_itself_matches() -> None:
    assert _is_stale_tools_text(STALE_TOOLS_MESSAGE)
    assert not _is_stale_tools_text(f"No ticket matches '{STALE_TOOLS_MESSAGE}'")
