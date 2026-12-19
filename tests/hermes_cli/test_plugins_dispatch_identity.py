"""Tests for hook call identity precedence, session_id fallback, and distinct skip logging."""

from __future__ import annotations

import logging
import threading

import pytest

from hermes_cli import plugins_dispatch as dispatch
from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest


def test_hook_call_identity_preserves_tool_and_turn_precedence_with_session_id_fallback():
    """on_session_start/end fall back to session_id while keeping tool_call_id > turn_id precedence."""
    for hook in ("on_session_start", "on_session_end"):
        assert dispatch._hook_call_identity({"session_id": "s-1"}, hook) == "s-1"
        assert dispatch._hook_call_identity({"turn_id": "t-1", "session_id": "s-1"}, hook) == "t-1"
        assert dispatch._hook_call_identity(
            {"tool_call_id": "tc-1", "turn_id": "t-1", "session_id": "s-1"}, hook
        ) == "tc-1"
        assert dispatch._hook_call_identity({}, hook) is None


@pytest.mark.parametrize("hook_name", ["on_session_start", "on_session_end"])
def test_concurrent_session_hooks_for_distinct_sessions_both_run_while_duplicate_is_gated(
    hook_name, monkeypatch, caplog
):
    """Distinct session_ids run concurrently without colliding; duplicate session_id is gated
    with a distinct gate-occupied warning (not a timeout-backoff warning)."""
    monkeypatch.setattr("hermes_cli.plugins._resolve_hook_callback_timeout", lambda: 5.0)
    mgr = PluginManager()
    ctx = PluginContext(PluginManifest(name="traceboard-sync"), mgr)

    entered_a = threading.Event()
    entered_b = threading.Event()
    release_all = threading.Event()
    seen: list[str] = []
    seen_lock = threading.Lock()

    def _on_session(session_id: str, **_kwargs):
        with seen_lock:
            seen.append(session_id)
        if session_id == "sess-a":
            entered_a.set()
            release_all.wait(timeout=5.0)
        elif session_id == "sess-b":
            entered_b.set()
            release_all.wait(timeout=5.0)
        return f"ok:{session_id}"

    ctx.register_hook(hook_name, _on_session)

    results: dict[str, list] = {}
    t_a = threading.Thread(
        target=lambda: results.setdefault("a", mgr.invoke_hook(hook_name, session_id="sess-a"))
    )
    t_b = threading.Thread(
        target=lambda: results.setdefault("b", mgr.invoke_hook(hook_name, session_id="sess-b"))
    )
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
            t_a.start()
            assert entered_a.wait(timeout=3.0)
            t_b.start()
            assert entered_b.wait(timeout=3.0), f"Distinct session {hook_name} was wrongly blocked by sess-a"

            # Duplicate call for sess-a while sess-a is still running MUST be gated.
            dup_result = mgr.invoke_hook(hook_name, session_id="sess-a")
            assert dup_result == []
    finally:
        release_all.set()
        t_a.join(timeout=5.0)
        t_b.join(timeout=5.0)

    assert results["a"] == ["ok:sess-a"]
    assert results["b"] == ["ok:sess-b"]
    assert sorted(seen) == ["sess-a", "sess-b"]

    gate_logs = [r.getMessage() for r in caplog.records if "skipped while still running" in r.getMessage()]
    timeout_logs = [r.getMessage() for r in caplog.records if "skipped after previous timeout" in r.getMessage()]
    assert len(gate_logs) == 1 and "sess-a" in gate_logs[0]
    assert timeout_logs == []


def test_timeout_backoff_skip_logs_distinctly_from_gate_occupied(monkeypatch, caplog):
    """After a real timeout, subsequent calls log timeout-backoff suppression distinctly."""
    monkeypatch.setattr("hermes_cli.plugins._resolve_hook_callback_timeout", lambda: 0.05)
    mgr = PluginManager()
    ctx = PluginContext(PluginManifest(name="raft-sync"), mgr)
    release = threading.Event()

    def _hung_hook(session_id: str, **_kwargs):
        release.wait(timeout=5.0)

    ctx.register_hook("on_session_end", _hung_hook)
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
            assert mgr.invoke_hook("on_session_end", session_id="sess-1") == []
            assert mgr.invoke_hook("on_session_end", session_id="sess-2") == []
    finally:
        release.set()

    timeout_skips = [r.getMessage() for r in caplog.records if "skipped after previous timeout" in r.getMessage()]
    gate_skips = [r.getMessage() for r in caplog.records if "skipped while still running" in r.getMessage()]
    assert len(timeout_skips) == 1 and "backoff" in timeout_skips[0]
    assert gate_skips == []
