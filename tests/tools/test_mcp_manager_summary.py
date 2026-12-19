"""Tests for scoped MCP _connected_summary and honest retry-cooldown reporting."""

from __future__ import annotations

import time
from types import SimpleNamespace

from tools.mcp import manager, models


def _reset_store(monkeypatch):
    store = models.MCPRuntimeStore()
    monkeypatch.setattr(models, "_store", store)
    monkeypatch.setattr(manager, "_store", store)
    return store


def test_connected_summary_counts_adopted_shared_servers_in_secondary_scope(monkeypatch):
    """A secondary profile that adopted a shared server owned by another scope counts it as connected."""
    store = _reset_store(monkeypatch)
    owner_scope = "/home/test/.hermes"
    adopter_scope = "/home/test/.hermes/profiles/vox"
    owner_key = (owner_scope, "dbrain")
    fake_server = SimpleNamespace(_registered_tool_names=["mcp_dbrain_search", "mcp_dbrain_about", "mcp_dbrain_query"])

    with store.lock:
        store.servers[owner_key] = fake_server
        store.tool_scopes[owner_key] = {owner_scope, adopter_scope}

    monkeypatch.setattr(models, "_mcp_registry_scope", lambda: adopter_scope)
    tools_count, connected_count, failed = manager._connected_summary(["dbrain"])

    assert tools_count == 3
    assert connected_count == 1
    assert failed == []


def test_connected_summary_only_labels_retry_cooldown_when_cooldown_is_active(monkeypatch):
    """Unconnected servers without an active cooldown never print a false retry-cooldown notice."""
    store = _reset_store(monkeypatch)
    scope = "/home/test/.hermes"
    monkeypatch.setattr(models, "_mcp_registry_scope", lambda: scope)

    # Server A: genuinely cooling down after an earlier failure (no connect_errors entry this pass).
    with store.lock:
        store.connect_retry_after[(scope, "cooling_srv")] = time.monotonic() + 120.0
        # Server B: expired cooldown (not cooling down).
        store.connect_retry_after[(scope, "idle_srv")] = time.monotonic() - 5.0
        # Server C: explicit connect error recorded.
        store.connect_errors[(scope, "broken_srv")] = "Connection refused"

    tools_count, connected_count, failed = manager._connected_summary(
        ["cooling_srv", "idle_srv", "never_seen_srv", "broken_srv"]
    )
    assert tools_count == 0
    assert connected_count == 0
    by_name = dict(failed)
    assert by_name["cooling_srv"] == "not attempted (in retry cooldown)"
    assert by_name["idle_srv"] == "not connected"
    assert by_name["never_seen_srv"] == "not connected"
    assert "cooldown" not in by_name["idle_srv"]
    assert "cooldown" not in by_name["never_seen_srv"]
    assert by_name["broken_srv"] == "Connection refused"
