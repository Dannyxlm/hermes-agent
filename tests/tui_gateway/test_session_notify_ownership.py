"""Stale teardown cannot retire a replacement."""

from types import SimpleNamespace

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from tui_gateway import server


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(gate, "_gateway_notify_cbs", {})
    monkeypatch.setattr(gate, "_gateway_queues", {})
    monkeypatch.setattr(server, "_wire_callbacks", lambda *_: None)
    monkeypatch.setattr(gate, "load_permanent_allowlist", lambda: None)
    monkeypatch.setattr(server, "_finalize_session", lambda *a, **k: None)
    monkeypatch.setattr(server, "_announce_session_reclaimed", lambda *_: None)
    events = []
    monkeypatch.setattr(server, "_broadcast_global_event", lambda *args: events.append(args))
    return events


@pytest.mark.parametrize("path", ["branch", "late_build", "teardown", "rotated", "late_wire", "_lease_taken_over", "_finalized"])
def test_cleanup_leaves_replacement_notification_routing_intact(isolated, monkeypatch, path):
    key = "fixture"
    agent = SimpleNamespace(close=lambda: None)
    old = {"session_key": key, "agent": agent}
    server._sessions["old"] = old
    server._wire_session_agent("old", key, agent)
    first = gate._gateway_notify_cbs[key]
    replacement = []
    entry = _ApprovalEntry({"request_id": "replacement"})

    def install_replacement(*args):
        new = SimpleNamespace()
        server._sessions["new"] = {"session_key": key, "agent": new}
        server._wire_session_agent("new", key, new)
        replacement.append(gate._gateway_notify_cbs[key])
        gate._gateway_queues[key] = [entry]

    match path:
        case "branch":
            old["_notif_stop"] = SimpleNamespace(set=install_replacement)
            server._rollback_branch_registration("old", key, agent)
        case "late_build":
            server._sessions.pop("old")
            install_replacement()
            server._finish_agent_build("old", key, old, notify_registered=True, scopes=None, session_db=None)
        case "rotated":
            install_replacement()
            monkeypatch.setattr(server, "_transfer_active_session_slot", lambda *a, **k: True)
            monkeypatch.setattr("approval.yolo.transfer_session_yolo", lambda *_: None)
            agent.session_id = "continuation"
            server._sync_session_key_after_compress("old", old, restart_slash_worker=False)
            assert gate._gateway_notify_cbs["continuation"] is not first
            server._sessions.pop("old")
            server._teardown_session(old)
            assert "continuation" not in gate._gateway_notify_cbs
        case "late_wire":
            server._sessions.pop("old")
            install_replacement()
            assert server._wire_session_agent("old", key, agent) is False
        case "_lease_taken_over" | "_finalized":
            old[path] = True
            install_replacement()
            assert server._wire_session_agent("old", key, agent) is False
        case "teardown":
            server._sessions.pop("old")
            monkeypatch.setattr(server, "_finalize_session", lambda *a, **k: install_replacement())
            server._teardown_session(old)
    assert replacement[0] is not first
    assert gate._gateway_notify_cbs.get(key) is replacement[0]
    assert not entry.event.is_set()
    assert gate._gateway_queues[key] == [entry]
    assert not isolated


def test_teardown_still_cancels_its_own_wait_and_removes_its_callback(isolated):
    agent = SimpleNamespace(close=lambda: None)
    session = {"session_key": "key", "agent": agent}
    server._sessions["old"] = session
    assert server._wire_session_agent("old", "key", agent)
    entry = _ApprovalEntry({"request_id": "own"})
    gate._gateway_queues["key"] = [entry]
    server._sessions.pop("old")
    server._teardown_session(session)
    assert entry.event.is_set()
    assert "key" not in gate._gateway_queues and "key" not in gate._gateway_notify_cbs
    assert [(name, data["request_ids"]) for name, data in isolated] == [("approval.cancelled", ["own"])]
