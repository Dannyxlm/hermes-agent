"""Subagent → parent background-process handoff (process_manage action='handoff').

Ownership is the process's ``owner_task_id``: completion notices are stamped from it at exit and the parent's
``drain_notifications`` suppresses ``sa-`` owners, so a child's watcher never reaches the parent and is killed at child
teardown. A validated handoff flips the owner so the completion lands in the parent's chat; anything not handed off is
named on the child's result as orphaned before teardown kills it.
"""

import json
import shlex
import socket
import sys
import time
import weakref
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from agent.subagents.child_run import _ChildRun
from agent.subagents.spawn import _register_subagent, _unregister_subagent
from tools.process_manage_tool import _handle_process
from terminal_backends.process_registry import ProcessRegistry, process_registry
from agent.completion_notices.rendering import _process_accounting_lines, format_process_notification
from tests.fixtures.thread_turns import ROUTE, Thread
from tests.gateway.fixtures.storage_handles import close_storage_handles
from tools import process_waits
from tools.terminal_tool import terminal_tool


class _Parent:
    def __init__(self):
        self.session_id = "sess-handoff"
        self._current_task_id = "parent-turn-1"


class _Child:
    def __init__(self, parent):
        self._delegate_parent_ref = weakref.ref(parent)


def _register(sid, child):
    _register_subagent({"subagent_id": sid, "parent_id": None, "depth": 0, "goal": "g", "model": "m",
                        "started_at": time.time(), "status": "running", "tool_count": 0, "agent": child})


@pytest.fixture(autouse=True)
def _plain_spawn(monkeypatch):
    """Spawn plain children: the systemd-run --user --scope wrapper is irrelevant here and stalls under pytest."""
    from gateway import systemd_scope
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", False)


@pytest.fixture
def clean_queue():
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()
    yield
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def test_handed_off_process_completion_reaches_parent_and_leftover_is_reported(clean_queue):
    """A real child-owned process handed off carries the parent's owner id (so the parent's drain accepts it, with the
    handoff purpose), while a sibling the child did not hand off is still owned by the child and is listed as orphaned
    on the child's result."""
    sid = "sa-0-handoff01"
    parent = _Parent()
    child = _Child(parent)
    _register(sid, child)
    gate = socket.socket()
    gate.bind(("127.0.0.1", 0))
    gate.listen()
    gate.settimeout(10)
    peer = None
    try:
        # Keep the child alive until ownership is transferred, regardless of
        # config/receipt I/O spent spawning its sibling on a busy machine.
        code = (f"import socket; s=socket.create_connection({gate.getsockname()!r}); "
                "s.recv(1); print('ci-green')")
        handed = process_registry.spawn_local(
            f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}", task_id=sid, owner_task_id=sid)
        peer, _ = gate.accept()
        handed.notify_on_complete = True
        leftover = process_registry.spawn_local("sleep 30", task_id=sid, owner_task_id=sid)

        out = json.loads(_handle_process(
            {"action": "handoff", "session_id": handed.id, "data": "CI watcher for PR 1"}, task_id=sid))
        assert out["status"] == "handed_off"
        assert handed.owner_task_id == "parent-turn-1" and handed.session_key == "sess-handoff"
        assert child._handed_off_processes[0]["session_id"] == handed.id

        # Only the un-handed sibling is left in the child's name — this is what the result entry reports as orphaned.
        assert [s.id for s in process_registry.running_owned_by(sid)] == [leftover.id]
        assert not handed.exited
        peer.sendall(b"x")

        # Let it exit on its own — a registry wait() would mark the completion consumed (that is the parent-observed path).
        deadline = time.time() + 10
        while process_registry.completion_queue.empty() and time.time() < deadline:
            time.sleep(0.05)
        assert handed.exited
        # The parent drains with the default suppression of sa- owners: the handed-off completion passes it.
        events = process_registry.drain_notifications(owns_event=lambda e: True)
        mine = [(e, text) for e, text in events if e.get("session_id") == handed.id]
        assert len(mine) == 1
        evt, text = mine[0]
        assert evt["owner_task_id"] == "parent-turn-1"
        assert "Handed off to you by a subagent" in text and "CI watcher for PR 1" in text
    finally:
        if peer is not None:
            peer.close()
        gate.close()
        process_registry.kill_all(source="test")
        _unregister_subagent(sid)


def test_handoff_refuses_exited_foreign_or_non_child_callers(clean_queue):
    """A PID in prose is not a transfer: handoff is an error for a process that already exited, one the caller does
    not own, or a caller that is not a registered subagent — never a silent no-op."""
    sid, other = "sa-0-handoff02", "sa-1-handoff03"
    parent = _Parent()
    _register(sid, _Child(parent))
    try:
        done = process_registry.spawn_local("true", task_id=sid, owner_task_id=sid)
        process_registry.wait(done.id, timeout=10)
        assert "error" in json.loads(_handle_process(
            {"action": "handoff", "session_id": done.id, "data": "x"}, task_id=sid))

        # A notify process that exited while the child was alive and was never read is reported to the parent;
        # the one the child waited on (read) is not.
        unread = process_registry.spawn_local("echo UNREAD_RESULT", task_id=sid, owner_task_id=sid)
        unread.notify_on_complete = True
        deadline = time.time() + 10
        while not unread.exited and time.time() < deadline:
            time.sleep(0.05)
        ids = [s.id for s in process_registry.unread_completions_owned_by(sid)]
        assert ids == [unread.id]
        entry = {}
        _ChildRun.account_background_processes(SimpleNamespace(child=_Child(parent), child_task_id=sid), entry)
        assert "UNREAD_RESULT" in _process_accounting_lines(entry)[0]

        foreign = process_registry.spawn_local("sleep 30", task_id=other, owner_task_id=other)
        assert "error" in json.loads(_handle_process(
            {"action": "handoff", "session_id": foreign.id, "data": "x"}, task_id=sid))
        assert foreign.owner_task_id == other

        assert "error" in json.loads(_handle_process(
            {"action": "handoff", "session_id": foreign.id, "data": "x"}, task_id="not-a-subagent"))

        # A completion for an un-handed child process is still suppressed in the parent.
        reg = ProcessRegistry()
        reg.completion_queue.put({"type": "completion", "session_id": "proc_x", "task_id": other,
                                  "owner_task_id": other, "command": "sleep", "exit_code": 0, "output": ""})
        assert reg.drain_notifications() == []
        assert format_process_notification({"type": "completion", "session_id": "p", "command": "c", "exit_code": 0,
                                            "output": "", "handoff_note": "why"}).count("Handed off to you") == 1
    finally:
        process_registry.kill_all(source="test")
        _unregister_subagent(sid)


# ── a subagent of a thread's brief ──────────────────────────────────────────

@pytest.fixture
def thread(tmp_path, monkeypatch, clean_queue):
    """A thread whose brief runs a subagent, after its chat was compressed into ``thread-2``."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.delenv("HERMES_BACKGROUND_NOTIFICATIONS", raising=False)
    monkeypatch.setattr(process_registry, "pending_watchers", [])
    thread = Thread(tmp_path)
    thread.parent = _Parent()
    thread.parent.session_id = "thread-2"
    thread.child = _Child(thread.parent)
    _register("sa-0-thread", thread.child)
    yield thread
    _unregister_subagent("sa-0-thread")
    thread.end_jobs()


def _hand_over(thread, *, before=None):
    """The subagent starts a job and hands it to the thread's agent: ``(process, reply)``."""
    with thread.turn(), delegated_child_context():
        started = json.loads(terminal_tool(thread.job(), background=True, notify_on_complete=True, task_id="sa-0-thread"))
        assert started["notify_on_complete"] is False
        if before is not None:
            before(started["session_id"])
        reply = json.loads(_handle_process(
            {"action": "handoff", "session_id": started["session_id"], "data": "the release build"}, task_id="sa-0-thread"))
    return process_registry.get(started["session_id"]), reply


def _flags(process):
    return process.awaited, process.notify_on_complete


def test_a_process_handed_to_a_thread_is_waited_on_and_routed_to_its_chat(thread):
    process, reply = _hand_over(thread)
    assert reply["status"] == "handed_off" and "will receive its completion" in reply["note"]
    wait = thread.wait(process.id)
    assert (wait.awaited, wait.root_admission_id) == (True, thread.root.admission_id)
    assert _flags(process) == (True, True)
    # The route is the chat's own; its raw session id would lead nowhere from another profile or after a compression.
    assert (process.owner_task_id, process.session_key, process.parent_session_id) == ("parent-turn-1", ROUTE, "thread-2")
    [watcher] = process_registry.pending_watchers
    assert (watcher["session_id"], watcher["session_key"], watcher["parent_session_id"]) == (process.id, ROUTE, "thread-2")


def test_the_completion_and_its_receipt_agree_whoever_the_watcher_was_built_for(thread):
    from gateway.run_notifications import GatewayNotificationsMixin
    from tools.process_registry_delivery import settle_notification

    process, _ = _hand_over(thread)
    thread.finish(process.id)
    stale = {"session_id": process.id, "session_key": "sa-route", "parent_session_id": "sa-session", "platform": "local",
             "chat_id": "thread"}
    event = GatewayNotificationsMixin._build_process_completion_event(stale, process, process.id)
    assert (event["session_key"], event["parent_session_id"]) == (ROUTE, "thread-2")
    assert settle_notification(event, "unknown", expected_status="pending")


def test_the_wait_is_written_before_the_process_changes_hands(thread, monkeypatch):
    seen = []
    transfer = process_registry.transfer_ownership

    def transfers(session_id, **kwargs):
        seen.append((thread.wait(session_id).awaited, _flags(process_registry.get(session_id))))
        return transfer(session_id, **kwargs)

    monkeypatch.setattr(process_registry, "transfer_ownership", transfers)
    _hand_over(thread)
    assert seen == [(True, (False, False))]


def test_a_handoff_that_could_not_be_recorded_says_the_parent_must_wait(thread, monkeypatch):
    def down(session):
        raise OSError("disk full")

    monkeypatch.setattr(process_waits, "_owner_store", down)
    process, reply = _hand_over(thread)
    assert reply["status"] == "handed_off" and reply["notify_on_complete"] is False
    assert "NOT be told" in reply["note"] and process.id == reply["session_id"]
    assert _flags(process) == (False, False) and process.owner_task_id == "parent-turn-1"
    assert not process_registry.pending_watchers


@pytest.mark.parametrize("when", ["before_the_wait", "after_the_wait"])
def test_a_process_that_exits_first_is_not_handed_over(thread, monkeypatch, when):
    transfer = process_registry.transfer_ownership

    def exits_first(session_id, **kwargs):
        thread.finish(session_id)
        return transfer(session_id, **kwargs)

    if when == "after_the_wait":
        monkeypatch.setattr(process_registry, "transfer_ownership", exits_first)
    process, reply = _hand_over(thread, before=thread.finish if when == "before_the_wait" else None)
    assert "already exited" in reply["error"] and _flags(process) == (False, False)
    wait = thread.wait(process.id)
    assert wait is None if when == "before_the_wait" else wait.release_reason == "exited_before_arm"
    assert process_registry.completion_queue.empty()


def test_a_handoff_to_a_subagent_in_between_leaves_the_brief_alone(thread):
    """The receiving agent is itself a subagent: its processes end with it, so no later turn could report this one."""
    top = _Parent()
    thread.parent._delegate_parent_ref = weakref.ref(top)
    process, reply = _hand_over(thread)
    assert reply["status"] == "handed_off" and thread.wait(process.id) is None
    assert _flags(process) == (False, False)
