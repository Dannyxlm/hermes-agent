"""``process_manage(action="handoff")``: a subagent hands a running background process to its parent."""

from __future__ import annotations

from typing import Optional

from gateway.session_context import get_session_env
from gateway.session_finite import current_continuation
from tools.process_waits import arm_handoff
from tools.terminal_tool_background import _register_completion_watcher, _stamp_gateway_routing

_MAX_HANDOFFS_PER_CHILD = 3


def handoff_process(session_id: str, args: dict, task_id: Optional[str]) -> dict:
    """Subagent-only: transfer a running background process to the parent agent so its completion is delivered THERE
    (child-owned process notices are suppressed and child teardown kills what it owns). Validated against the live spawn
    tree: the caller must be a registered child and must own the process; anything else is an error, never a silent
    no-op, so a PID mentioned in prose can't masquerade as a transfer."""
    from terminal_backends.process_registry import process_registry
    from agent.subagents.registry import _active_subagents, _active_subagents_lock
    from tools.terminal_tool import _resolve_container_task_id
    with _active_subagents_lock:
        record = _active_subagents.get(str(task_id or ""))
    child = record.get("agent") if record else None
    parent_ref = getattr(child, "_delegate_parent_ref", None)
    parent = parent_ref() if callable(parent_ref) else None
    if child is None or parent is None:
        return {"error": "handoff is only available to a running subagent with a live parent; you are not one."}
    parent_owner = str(getattr(parent, "_current_task_id", "") or getattr(parent, "session_id", "") or "")
    if not parent_owner:
        return {"error": "parent has no process owner id yet; retry after the parent's turn has started."}
    handed = getattr(child, "_handed_off_processes", None)
    if handed is None:
        handed = []
        child._handed_off_processes = handed
    if len(handed) >= _MAX_HANDOFFS_PER_CHILD:
        return {"error": f"handoff cap reached ({_MAX_HANDOFFS_PER_CHILD} per subagent); wait on or kill the rest yourself."}
    note = str(args.get("data") or "").strip()
    if not note:
        return {"error": "handoff requires `data`: one sentence saying what the process is for and what the parent should do with its result."}
    transfer = {"from_owner": str(task_id or ""), "to_owner": parent_owner,
                "to_task_id": _resolve_container_task_id(parent_owner), "note": note}
    parent_session_id = str(getattr(parent, "session_id", "") or "")
    refusal = ""
    if _answers_a_brief(parent):
        session, refusal = _hand_to_thread(process_registry, session_id, parent_session_id, transfer)
    else:
        session = _hand_to_parent(process_registry, session_id, parent_session_id, transfer)
    if session is None:
        return {"error": f"cannot hand off {session_id}: not a running process you own (already exited? read its result "
                         "with poll/log and report it instead)."}
    handed.append({"session_id": session.id, "command": session.command, "note": note})
    if refusal:
        return {"status": "handed_off", "session_id": session.id, "command": session.command, "notify_on_complete": False,
                "note": "Your parent now owns this process, but it will NOT be told when it exits: it must wait on it "
                        "(process_manage wait) before it ends its turn. Say so in your final answer, with the session_id."}
    return {"status": "handed_off", "session_id": session.id, "command": session.command,
            "note": "Your parent now owns this process and will receive its completion; you will not. Mention the handoff "
                    "in your final answer."}


def _hand_to_parent(registry, session_id, parent_session_id, transfer):
    """A timeout adoption starts silent. Give its exit a destination when its parent takes it."""
    session = registry.get(session_id)
    if session is None or not session.expires_at:
        return registry.transfer_ownership(session_id, to_session_key=parent_session_id, **transfer)
    if session.owner_task_id != transfer["from_owner"]:
        return None
    _stamp_gateway_routing(session, get_session_env)
    route = get_session_env("HERMES_SESSION_KEY", "") or parent_session_id
    moved = registry.transfer_ownership(session_id, to_session_key=route, parent_session_id=parent_session_id,
                                        notify_on_complete=True, **transfer)
    if moved is not None:
        if moved.watcher_platform:
            _register_completion_watcher(registry, moved, route)
        registry._write_checkpoint()
    return moved


def _answers_a_brief(parent) -> bool:
    """The parent is the agent of a thread's turn, not a subagent in between."""
    grandparent = getattr(parent, "_delegate_parent_ref", None)
    return current_continuation().root_admission_id is not None and not (callable(grandparent) and grandparent())


def _hand_to_thread(process_registry, session_id: str, parent_session_id: str, transfer: dict):
    """The thread's turn may end while the process runs: record that its brief waits, and route the exit to the thread's
    chat. A subagent's own spawn was given no route and no watcher, so both are made here."""
    session = process_registry.get(session_id)
    if session is not None and not session.watcher_platform:
        _stamp_gateway_routing(session, get_session_env)
    session, refusal = arm_handoff(process_registry, session_id, parent_session_id=parent_session_id, **transfer)
    if session is not None and not refusal:
        if session.watcher_platform and not session.watcher_interval:
            _register_completion_watcher(process_registry, session, session.session_key)
        process_registry._write_checkpoint()
    return session, refusal
