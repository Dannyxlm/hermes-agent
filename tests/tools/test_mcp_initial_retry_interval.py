"""A server can enter the parked wait before its first transport setup."""


def test_initial_server_has_default_parked_retry_interval():
    from tools.mcp.connection import MCPServerTask
    from tools.mcp.models import _resolve_parked_retry_interval

    server = MCPServerTask("fixture-server")
    assert server._parked_retry_interval == _resolve_parked_retry_interval({})
