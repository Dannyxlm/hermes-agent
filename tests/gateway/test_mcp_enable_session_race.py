"""A server enabled in config after the gateway's MCP discovery (``hermes mcp enable``) must reach the
next agent the gateway builds, not only the one after the housekeeping reconcile's next tick.

The gateway connects config-added MCP servers on its housekeeping reconcile, once a minute. A turn
whose agent was built inside that window snapshotted a toolset naming the server but holding none of
its tools, and a one-shot ``hermes chat -q`` has no later turn to pick them up."""
from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest

from tests.tools.mcp.fixtures import RunningFakeHttpMcpServer, reset_mcp_state
from tests.waiting import wait_until
from tools.mcp.manager import discover_mcp_tools, mcp_servers_not_connected, mcp_servers_ready
from tools.registry import registry


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def _turn(user_config, enabled_toolsets, seen):
    """A gateway turn up to its fresh agent build; the fake AIAgent records which tools the live
    registry held at the moment the real one would snapshot them."""
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner
    runner = SimpleNamespace(_prefill_messages=None, _refresh_fallback_model=lambda: None)
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    source = SimpleNamespace(platform=Platform.LOCAL, chat_id='c', user_id='u', user_id_alt=None,
                             user_name=None, chat_name=None, chat_type='dm', thread_id=None)

    def build(**kw):
        seen['tools'] = set(registry.get_all_tool_names())
        seen['enabled_toolsets'] = kw['enabled_toolsets']
        return SimpleNamespace()

    turn._ctx = SimpleNamespace(source=source, session_key='c', session_id='c', user_config=user_config,
                                enabled_toolsets=enabled_toolsets, disabled_toolsets=None, AIAgent=build)
    return turn


def _build(turn):
    route = {'model': 'm', 'runtime': {'provider': 'custom'}}
    turn._build_fresh_agent(route, 'cli', None, 10, None, {}, False)


@pytest.fixture
def no_policy(monkeypatch):
    from gateway import session_policy
    monkeypatch.setattr(session_policy, 'policy_for_source', lambda runner, source: None)


def _enable_after_boot(hermes_home, url, **extra):
    """Gateway boot with the server disabled, then ``hermes mcp enable`` (the CLI's own writer)."""
    from hermes_cli.config import load_config
    from hermes_cli.mcp_config import save_mcp_server_enabled
    hermes_home.write_config({'mcp_servers': {'cf': {'url': url, 'trust': 'full', 'enabled': False, **extra}}})
    discover_mcp_tools()  # the gateway's startup discovery: nothing to connect
    assert 'cf' not in mcp_servers_ready()
    save_mcp_server_enabled('cf', True)
    return load_config()


def test_server_enabled_after_boot_reaches_the_next_fresh_agent(hermes_home, no_policy) -> None:
    with RunningFakeHttpMcpServer() as srv:
        config = _enable_after_boot(hermes_home, srv.url)
        seen = {}
        # No housekeeping tick ran: the build itself must bring the newly enabled server up.
        _build(_turn(config, ['cf'], seen))
        assert 'mcp__cf__read_item' in seen['tools']
        assert seen['enabled_toolsets'] == ['cf']


def test_mcp_prefixed_toolset_name_selects_the_server_too(hermes_home, no_policy) -> None:
    with RunningFakeHttpMcpServer() as srv:
        config = _enable_after_boot(hermes_home, srv.url)
        seen = {}
        _build(_turn(config, ['mcp-cf'], seen))
        assert 'mcp__cf__read_item' in seen['tools']


def test_a_build_that_does_not_select_the_server_never_connects_it(hermes_home, no_policy) -> None:
    with RunningFakeHttpMcpServer() as srv:
        config = _enable_after_boot(hermes_home, srv.url)
        seen = {}
        _build(_turn(config, ['terminal'], seen))
        assert not any(name.startswith('mcp__cf__') for name in seen['tools'])
        assert 'cf' not in mcp_servers_ready()  # left to the housekeeping reconcile, as before


def test_a_server_whose_connect_already_failed_is_left_to_the_reconcile(hermes_home, no_policy, fake_clock) -> None:
    from tools.mcp import manager as mcp_manager
    from tools.mcp.models import _server_key, get_runtime_store
    fake_clock.install(mcp_manager)
    hermes_home.write_config({'mcp_servers': {'dead': {'url': 'http://127.0.0.1:1/mcp', 'connect_timeout': 1}}})
    discover_mcp_tools()  # boot: the connect fails and starts its backoff
    store = get_runtime_store()
    assert store.connect_failures.get(_server_key('dead')) == 1
    fake_clock.advance(3600)  # its backoff lapsed: the next reconcile tick would retry it
    from hermes_cli.config import load_config
    seen = {}
    _build(_turn(load_config(), ['dead'], seen))
    # Not on the turn's clock: a broken server is not one config just enabled.
    assert store.connect_failures.get(_server_key('dead')) == 1


def test_an_unresponsive_new_server_delays_the_build_only_by_the_discovery_bound(hermes_home, no_policy) -> None:
    # Accepts the TCP connection and never answers: the connect itself would run to connect_timeout.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen(8)
        stop = threading.Event()
        held = []

        def accept():
            sock.settimeout(0.2)
            while not stop.is_set():
                try:
                    held.append(sock.accept()[0])
                except OSError:
                    continue

        acceptor = threading.Thread(target=accept, daemon=True)
        acceptor.start()
        try:
            hermes_home.write_config({'mcp_single_query_discovery_timeout': 0.5})
            config = _enable_after_boot(hermes_home, f'http://127.0.0.1:{sock.getsockname()[1]}/mcp',
                                        connect_timeout=3)
            seen = {}
            started = time.monotonic()
            _build(_turn(config, ['cf'], seen))
            assert time.monotonic() - started < 2.5
            assert not any(name.startswith('mcp__cf__') for name in seen['tools'])
            # The connect keeps going in the background and settles as an ordinary failure.
            wait_until(lambda: 'cf' in mcp_servers_not_connected(), timeout=15.0, what='abandoned connect settled')
        finally:
            stop.set()
            acceptor.join(5)
            for conn in held:
                conn.close()
