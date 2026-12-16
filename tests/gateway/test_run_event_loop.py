"""Exercise the standalone gateway's runner selection through the launch profile's config.yaml."""

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import gateway.run as gateway
from hermes_cli.config import DEFAULT_CONFIG, atomic_config_write
from hermes_constants import get_hermes_home


def test_gateway_schema_defaults_to_asyncio():
    assert DEFAULT_CONFIG["gateway"]["event_loop"] == "asyncio"


@pytest.fixture
def startup(monkeypatch):
    monkeypatch.setattr(gateway, "_hermes_home", get_hermes_home())
    monkeypatch.setattr(sys, "argv", ["gateway.run"])
    monkeypatch.setattr(gateway, "_best_effort", lambda step: None)
    monkeypatch.setattr("hermes_cli.venv_sync.check_runtime", lambda root: None)
    monkeypatch.setattr("hermes_cli.boot_bootstrap.maybe_run_boot_bootstrap", lambda root: None)
    arm = Mock()
    monkeypatch.setattr("gateway.run_exit_backstop.arm_post_teardown_exit", arm)
    start = AsyncMock(return_value=True)
    exit_gateway = Mock()
    monkeypatch.setattr(gateway, "start_gateway", start)
    monkeypatch.setattr(gateway, "_exit_after_graceful_shutdown", exit_gateway)

    # Both spies drive a real coroutine. Only the selected runner should see it.
    stdlib = Mock(wraps=asyncio.run)
    uvloop = Mock(wraps=asyncio.run)
    monkeypatch.setattr(asyncio, "run", stdlib)
    monkeypatch.setitem(sys.modules, "uvloop", SimpleNamespace(run=uvloop))
    return SimpleNamespace(stdlib=stdlib, uvloop=uvloop, start=start, arm=arm, exit=exit_gateway)


@pytest.mark.parametrize("settings", [{}, {"gateway": {}}, {"gateway": {"event_loop": "asyncio"}}])
def test_default_uses_asyncio(settings, startup, caplog):
    atomic_config_write(get_hermes_home() / "config.yaml", settings)
    gateway.main()
    startup.stdlib.assert_called_once()
    startup.uvloop.assert_not_called()
    startup.start.assert_awaited_once_with(None)
    startup.exit.assert_called_once_with(0)
    assert "gateway.event_loop" not in caplog.text


def test_uvloop_preserves_teardown_and_exit_code(startup):
    atomic_config_write(get_hermes_home() / "config.yaml", {"gateway": {"event_loop": "uvloop"}})
    startup.start.side_effect = SystemExit(78)
    gateway.main()
    startup.uvloop.assert_called_once()
    startup.stdlib.assert_not_called()
    startup.start.assert_awaited_once_with(None)
    assert startup.arm.call_args.args == (78,)
    startup.exit.assert_called_once_with(78)


def test_import_error_inside_gateway_does_not_retry_startup(startup):
    atomic_config_write(get_hermes_home() / "config.yaml", {"gateway": {"event_loop": "uvloop"}})
    startup.start.side_effect = ImportError("gateway startup failed")
    with pytest.raises(ImportError, match="gateway startup failed"):
        gateway.main()
    startup.uvloop.assert_called_once()
    startup.stdlib.assert_not_called()
    startup.start.assert_awaited_once_with(None)


def test_missing_uvloop_warns_and_uses_asyncio(startup, monkeypatch, caplog):
    atomic_config_write(get_hermes_home() / "config.yaml", {"gateway": {"event_loop": "uvloop"}})
    monkeypatch.setitem(sys.modules, "uvloop", None)
    with caplog.at_level(logging.WARNING):
        gateway.main()
    startup.stdlib.assert_called_once()
    startup.start.assert_awaited_once_with(None)
    startup.exit.assert_called_once_with(0)
    assert any("gateway.event_loop" in msg and "uvloop" in msg and "asyncio" in msg for msg in caplog.messages)


@pytest.mark.parametrize("value", ["trio", None, False, 42, ["uvloop"], {"name": "uvloop"}])
def test_invalid_event_loop_warns_and_uses_asyncio(value, startup, caplog):
    atomic_config_write(get_hermes_home() / "config.yaml", {"gateway": {"event_loop": value}})
    with caplog.at_level(logging.WARNING):
        gateway.main()
    startup.stdlib.assert_called_once()
    startup.uvloop.assert_not_called()
    startup.exit.assert_called_once_with(0)
    assert any("gateway.event_loop" in msg and "asyncio" in msg for msg in caplog.messages)
