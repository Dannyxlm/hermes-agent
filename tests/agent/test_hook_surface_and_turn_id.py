"""Verify pre_llm_call / post_llm_call forward surface metadata and tool dispatch forwards turn_id."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

from agent.turn_context import _collect_pre_llm_call_context
from agent.turn_finalizer import _apply_output_hooks
from tools.calls import CallIds, _execute_tool


def test_pre_llm_call_forwards_chat_type_subagent_and_depth():
    captured: list[dict] = []

    def fake_invoke(hook_name: str, **kwargs):
        captured.append({"hook": hook_name, **kwargs})
        return []

    agent = SimpleNamespace(
        session_id="sess-1",
        model="test-model",
        platform="telegram",
        _parent_session_id="",
        _user_id="owner-1",
        _chat_type="dm",
        _delegate_depth=0,
        _persist_disabled=False,
    )
    with patch("hermes_cli.lifecycle.invoke_hook", side_effect=fake_invoke):
        _collect_pre_llm_call_context(
            agent,
            effective_task_id="task-1",
            turn_id="turn-1",
            original_user_message="hi",
            messages=[{"role": "user", "content": "hi"}],
            conversation_history=[],
        )

    assert len(captured) == 1
    ev = captured[0]
    assert ev["hook"] == "pre_llm_call"
    assert ev["chat_type"] == "dm"
    assert ev["is_subagent"] is False
    assert ev["delegation_depth"] == 0
    assert ev["parent_session_id"] == ""
    assert ev["sender_id"] == "owner-1"

    # Subagent child forwards is_subagent=True, parent_session_id, and delegation_depth
    captured.clear()
    child = SimpleNamespace(
        session_id="sess-child",
        model="test-model",
        platform="subagent",
        _parent_session_id="sess-1",
        _user_id="owner-1",
        _chat_type="group",
        _delegate_depth=2,
        _persist_disabled=False,
    )
    with patch("hermes_cli.lifecycle.invoke_hook", side_effect=fake_invoke):
        _collect_pre_llm_call_context(
            child,
            effective_task_id="task-2",
            turn_id="turn-2",
            original_user_message="subtask",
            messages=[{"role": "user", "content": "subtask"}],
            conversation_history=[],
        )
    assert len(captured) == 1
    ev = captured[0]
    assert ev["chat_type"] == "group"
    assert ev["is_subagent"] is True
    assert ev["delegation_depth"] == 2
    assert ev["parent_session_id"] == "sess-1"


def test_post_llm_call_forwards_surface_and_delegation_metadata():
    captured: list[dict] = []

    def fake_invoke_safely(hook_name: str, _logger, **kwargs):
        captured.append({"hook": hook_name, **kwargs})
        return []

    agent = SimpleNamespace(
        session_id="sess-post",
        model="test-model",
        platform="photon",
        _parent_session_id="parent-9",
        _user_id="owner-9",
        _chat_type="dm",
        _delegate_depth=1,
        _persist_disabled=False,
    )
    with (
        patch("agent.turn_finalizer._invoke_hook_safely", side_effect=fake_invoke_safely),
        patch("agent.turn_finalizer.apply_llm_output_transform", return_value=("done", False, None)),
        patch("agent.side_question_lease.issue_side_question_token", return_value=None),
        patch("hermes_cli.lifecycle.has_hook", return_value=False),
    ):
        _apply_output_hooks(
            agent,
            "done",
            logging.getLogger("test"),
            platform="photon",
            effective_task_id="task-9",
            turn_id="turn-9",
            original_user_message="hello",
            messages=[{"role": "user", "content": "hello"}],
            memory_review_due=False,
            skill_review_due=False,
        )

    post_events = [e for e in captured if e["hook"] == "post_llm_call"]
    assert len(post_events) == 1
    ev = post_events[0]
    assert ev["parent_session_id"] == "parent-9"
    assert ev["sender_id"] == "owner-9"
    assert ev["chat_type"] == "dm"
    assert ev["is_subagent"] is True
    assert ev["delegation_depth"] == 1


def test_execute_tool_forwards_turn_id_to_plugin_and_narrow_handlers():
    seen: list[dict] = []

    def fake_dispatch(name: str, args: dict, **kwargs):
        seen.append({"name": name, "args": args, **kwargs})
        return json.dumps({"ok": True})

    ids = CallIds(task_id="t-1", session_id="s-1", conversation_id="c-1", turn_id="turn-42", tool_call_id="tc-1")
    with patch("tools.calls.registry.dispatch", side_effect=fake_dispatch):
        out = _execute_tool(
            "ava_live_context",
            {"slices": ["calendar"]},
            {"slices": ["calendar"]},
            ids,
            user_task="check calendar",
            enabled_tools=None,
            skip_tool_execution_middleware=True,
        )
    assert json.loads(out)["ok"] is True
    assert len(seen) == 1
    assert seen[0]["turn_id"] == "turn-42"
    assert seen[0]["session_id"] == "s-1"
    assert seen[0]["conversation_id"] == "c-1"
    assert seen[0]["task_id"] == "t-1"


def test_execute_tool_real_registry_dispatch_forwards_turn_id_without_breaking_narrow_handlers():
    """End-to-end through real tools.registry.registry.dispatch (no mock): narrow handlers stay intact, wide handlers receive turn_id."""
    from tools.registry import registry

    narrow_seen: list[dict] = []
    wide_seen: list[dict] = []

    def narrow_handler(args: dict) -> str:
        narrow_seen.append(dict(args))
        return json.dumps({"ok": True, "kind": "narrow"})

    def wide_handler(args: dict, *, turn_id: str | None = None, session_id: str | None = None) -> str:
        wide_seen.append({"args": dict(args), "turn_id": turn_id, "session_id": session_id})
        return json.dumps({"ok": True, "kind": "wide", "turn_id": turn_id})

    schema = {"name": "_probe_narrow_turn_id", "description": "probe", "parameters": {"type": "object", "properties": {}}}
    schema_w = {"name": "_probe_wide_turn_id", "description": "probe", "parameters": {"type": "object", "properties": {}}}
    registry.register(name="_probe_narrow_turn_id", toolset="_probe_turn_id", schema=schema, handler=narrow_handler)
    registry.register(name="_probe_wide_turn_id", toolset="_probe_turn_id", schema=schema_w, handler=wide_handler)
    try:
        ids = CallIds(task_id="t-real", session_id="s-real", conversation_id="c-real", turn_id="turn-real-99", tool_call_id="tc-real")
        out_n = json.loads(_execute_tool(
            "_probe_narrow_turn_id", {}, {}, ids,
            user_task="probe", enabled_tools=None, skip_tool_execution_middleware=True,
        ))
        out_w = json.loads(_execute_tool(
            "_probe_wide_turn_id", {}, {}, ids,
            user_task="probe", enabled_tools=None, skip_tool_execution_middleware=True,
        ))
        assert out_n == {"ok": True, "kind": "narrow"}
        assert out_w == {"ok": True, "kind": "wide", "turn_id": "turn-real-99"}
        assert len(narrow_seen) == 1
        assert wide_seen == [{"args": {}, "turn_id": "turn-real-99", "session_id": "s-real"}]
    finally:
        registry.deregister("_probe_narrow_turn_id")
        registry.deregister("_probe_wide_turn_id")
