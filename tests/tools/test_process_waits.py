"""A thread's brief may end its turn while a process it started runs, once its store says it is waiting.

Real processes, the real process registry and the owning profile's real store; only the gateway around the turn is
replaced by the scopes it binds.
"""
import json
import shlex
import threading
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from agent.interrupt_control import InterruptControlMixin
from persistence.core.errors import AuthorityRefusal
from terminal_backends.process_registry import process_registry
from tests.fixtures.thread_turns import Thread
from tests.gateway.fixtures.storage_handles import close_storage_handles
from tests.waiting import wait_until
from tools import process_waits
from tools.process_manage_tool import _handle_process
from tools.terminal_tool import terminal_tool

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    from gateway import systemd_scope
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.delenv("HERMES_BACKGROUND_NOTIFICATIONS", raising=False)
    monkeypatch.setattr(process_registry, "pending_watchers", [])
    (tmp_path / "home").mkdir()
    yield
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


@pytest.fixture
def thread(tmp_path):
    thread = Thread(tmp_path)
    yield thread
    thread.end_jobs()


def _start(command, **args):
    return json.loads(terminal_tool(command, background=True, task_id="thread", **args))


def _queued(session_id):
    return [e for e in list(process_registry.completion_queue.queue) if e.get("session_id") == session_id]


def _flags(session_id):
    session = process_registry.get(session_id)
    return session.awaited, session.notify_on_complete


def _checkpoint(thread, session_id):
    entries = json.loads((thread.home / "processes.json").read_text(encoding="utf-8"))
    return next(e for e in entries if e["session_id"] == session_id)


# ── notify=true ─────────────────────────────────────────────────────────────

def test_notify_records_the_wait_and_says_the_exit_will_be_told(thread):
    with thread.turn():
        reply = _start(thread.job(), notify_on_complete=True)
    session_id = reply["session_id"]
    assert reply["notify_on_complete"] is True and "notify_unsupported" not in reply
    wait = thread.wait(session_id)
    assert (wait.awaited, wait.root_admission_id) == (True, thread.root.admission_id)
    assert _flags(session_id) == (True, True)
    assert [w["session_id"] for w in process_registry.pending_watchers] == [session_id]
    entry = _checkpoint(thread, session_id)
    assert entry["awaited"] is True and entry["notify_on_complete"] is True and entry["watcher_interval"]
    [listed] = [p for p in process_registry.list_sessions() if p["session_id"] == session_id]
    assert listed["awaited"] is True


def test_an_exit_after_the_turn_leaves_the_wait_open_for_its_follow_up(thread):
    with thread.turn():
        session_id = _start(thread.job(), notify_on_complete=True)["session_id"]
    thread.finish(session_id)
    assert thread.wait(session_id).awaited and thread.wait(session_id).finished_at


def test_a_persons_turn_in_the_thread_notifies_without_a_wait(thread):
    with thread.turn(mode="none", root=False):
        reply = _start(thread.job(), notify_on_complete=True)
    assert reply["notify_on_complete"] is True
    assert thread.wait(reply["session_id"]) is None and _flags(reply["session_id"]) == (False, True)


def _storage_down(monkeypatch):
    def down(session):
        raise OSError("disk full")
    monkeypatch.setattr(process_waits, "_owner_store", down)


@pytest.mark.parametrize("break_it, reason", [
    (lambda thread, mp: _storage_down(mp), "could not be recorded"),
    (lambda thread, mp: mp.setattr(process_waits, "MAX_FOLLOW_UPS", 0), "background results"),
    (lambda thread, mp: thread.ledger.settle(thread.root), "already ended"),
    (lambda thread, mp: thread.config("display:\n  background_process_notifications: 'off'\n"), "background_process_notifications"),
], ids=["storage", "cap", "turn_ended", "notifications_off"])
def test_a_wait_that_could_not_be_recorded_leaves_notify_off(thread, monkeypatch, break_it, reason):
    break_it(thread, monkeypatch)
    with thread.turn():
        reply = _start(thread.job(), notify_on_complete=True)
    assert reply["notify_on_complete"] is False
    assert reason in reply["notify_unsupported"] and "process_manage(action='wait')" in reply["notify_unsupported"]
    assert _flags(reply["session_id"]) == (False, False) and not process_registry.pending_watchers
    wait = thread.wait(reply["session_id"])
    assert wait is None or not wait.awaited


def test_the_wait_is_on_disk_before_the_process_is_told_to_notify(thread, monkeypatch):
    seen = []
    claim = process_waits.claim_notify

    def claims(registry, session, **kwargs):
        seen.append((thread.wait(session.id).awaited, session.notify_on_complete))
        return claim(registry, session, **kwargs)

    monkeypatch.setattr(process_waits, "claim_notify", claims)
    with thread.turn():
        _start(thread.job(), notify_on_complete=True)
    assert seen == [(True, False)]


def _exit_during(thread, monkeypatch, *, before_write):
    """The job ends just before its wait is written, or just after it and before the notify flag."""
    write = process_waits._record_wait

    def record(session, turn):
        if before_write:
            thread.finish(session.id)
        state = write(session, turn)
        if not before_write:
            thread.finish(session.id)
        return state

    monkeypatch.setattr(process_waits, "_record_wait", record)


@pytest.mark.parametrize("before_write", [True, False], ids=["already_finished", "exited_before_arm"])
def test_an_exit_that_wins_the_race_is_returned_inline(thread, monkeypatch, before_write):
    _exit_during(thread, monkeypatch, before_write=before_write)
    with thread.turn():
        reply = _start(thread.job(code=3), notify_on_complete=True)
    assert (reply["status"], reply["exit_code"]) == ("exited", 3) and "job built" in reply["output"]
    assert reply["notify_on_complete"] is False
    session_id = reply["session_id"]
    assert _flags(session_id) == (False, False) and not _queued(session_id) and not process_registry.pending_watchers
    if before_write:
        assert thread.wait(session_id) is None
    else:
        wait = thread.wait(session_id)
        assert (wait.awaited, wait.release_reason) == (False, "exited_before_arm")


@pytest.mark.parametrize("mode", ["processes", "none"], ids=["waiting_on", "waiting_off"])
def test_watch_patterns_and_heartbeats_never_continue_a_thread(thread, mode):
    with thread.turn(mode=mode):
        watched = _start(thread.job("a"), watch_patterns=["READY"])
        beating = _start(thread.job("b"), notify_on_complete=True, heartbeat=60)
    assert "only a process's exit" in watched["watch_patterns_ignored"] and "watch_patterns" not in watched
    assert not process_registry.get(watched["session_id"]).watch_patterns
    assert "only a process's exit" in beating["heartbeat_ignored"] and "heartbeat_seconds" not in beating
    assert process_registry.get(beating["session_id"]).heartbeat_seconds == 0
    assert beating["notify_on_complete"] is (mode == "processes")


def test_a_person_in_the_thread_keeps_watch_patterns_and_heartbeats(thread):
    with thread.turn(mode="none", root=False):
        watched = _start(thread.job("a"), watch_patterns=["READY"])
        beating = _start(thread.job("b"), notify_on_complete=True, heartbeat=60)
    assert watched["watch_patterns"] == ["READY"] and beating["heartbeat_seconds"] == 60


def test_a_subagent_of_the_brief_is_told_to_hand_over_or_wait(thread):
    with thread.turn(), delegated_child_context():
        reply = _start(thread.job(), notify_on_complete=True)
    assert reply["notify_on_complete"] is False and "subagent" in reply["notify_unsupported"]
    assert _flags(reply["session_id"]) == (False, False) and thread.wait(reply["session_id"]) is None


# ── repeated wait / poll ────────────────────────────────────────────────────

def _poll(session_id):
    return json.loads(_handle_process({"action": "poll", "session_id": session_id}, task_id="thread"))


def test_repeated_polls_record_the_wait_before_promising_a_message(thread):
    with thread.turn():
        session_id = _start(thread.job())["session_id"]
        first, second = _poll(session_id), _poll(session_id)
    assert "note" not in first and "Do NOT call process_manage" in second["note"]
    assert thread.wait(session_id).awaited and _flags(session_id) == (True, True)


def test_a_refused_promotion_promises_nothing(thread, monkeypatch):
    _storage_down(monkeypatch)
    with thread.turn():
        session_id = _start(thread.job())["session_id"]
        replies = [_poll(session_id) for _ in range(3)]
    assert all("Do NOT call process_manage" not in str(r) for r in replies)
    assert "NOT be told" in replies[-1]["notify_unsupported"]
    assert _flags(session_id) == (False, False)


@pytest.mark.parametrize("before_write", [True, False], ids=["already_finished", "exited_before_arm"])
def test_an_exit_that_beats_the_promotion_is_returned(thread, monkeypatch, before_write):
    _exit_during(thread, monkeypatch, before_write=before_write)
    with thread.turn():
        session_id = _start(thread.job())["session_id"]
        _poll(session_id)
        assert _poll(session_id)["status"] == "exited"
    assert not _queued(session_id)


def test_a_wait_an_ended_brief_left_is_taken_up_by_the_next_poll(thread):
    with thread.turn():
        session_id = _start(thread.job(), notify_on_complete=True)["session_id"]
    thread.ledger.settle(thread.root, "failed")
    assert thread.wait(session_id).release_reason == "root_ended"
    thread.ledger.brief("two")
    thread.root = thread.ledger.claim()
    with thread.turn():
        _poll(session_id)
        assert "Do NOT call process_manage" in _poll(session_id)["note"]
    wait = thread.wait(session_id)
    assert (wait.awaited, wait.root_admission_id) == (True, thread.root.admission_id)


@pytest.mark.parametrize("ended", [True, False], ids=["the brief failed", "the brief still waits"])
def test_a_person_is_promised_only_a_result_that_can_still_come(thread, ended):
    with thread.turn():
        session_id = _start(thread.job(), notify_on_complete=True)["session_id"]
    thread.ledger.settle(thread.root, "failed" if ended else "completed")
    with thread.turn(mode="none", root=False):
        _poll(session_id)
        reply = _poll(session_id)
    if ended:
        assert "that message has ended" in reply["notify_unsupported"] and not {"note", "notify_on_complete"} & set(reply)
    else:
        assert "Do NOT call process_manage" in reply["note"] and "notify_unsupported" not in reply


def test_a_promoted_process_knows_its_chat_before_it_may_notify(thread, monkeypatch):
    """An exit right after the flag is set publishes with the route the process has then."""
    seen, claim = [], process_waits.claim_notify

    def claims(registry, session, **kwargs):
        seen.append((session.watcher_platform, session.watcher_chat_id))
        return claim(registry, session, **kwargs)

    monkeypatch.setattr(process_waits, "claim_notify", claims)
    with thread.turn():
        session_id = _start(thread.job())["session_id"]
        _poll(session_id)
        _poll(session_id)
    assert seen == [("local", "thread")]


def test_a_second_brief_does_not_take_the_first_ones_wait(thread):
    first = thread.root
    with thread.turn():
        session_id = _start(thread.job(), notify_on_complete=True)["session_id"]
    thread.ledger.settle(first)
    thread.ledger.brief("two")
    thread.root = thread.ledger.claim()
    with thread.turn():
        _poll(session_id)
        reply = _poll(session_id)
    assert "earlier message" in reply["notify_unsupported"] and "note" not in reply
    assert thread.wait(session_id).root_admission_id == first.admission_id


# ── a foreground command the user interrupted with a message ────────────────

class _Agent(InterruptControlMixin):
    _executing_tools = True
    _interrupt_requested = False
    _pending_steer = None
    _pending_redirect = None
    api_mode = "chat_completions"

    def __init__(self):
        self._pending_steer_lock = threading.Lock()
        self._pending_redirect_lock = threading.Lock()
        self._tool_worker_threads = set()
        self._tool_worker_threads_lock = threading.Lock()
        self._execution_thread_id = None


def _yielded(thread, name="job", **turn):
    """Run the job in the foreground and send a message while it runs."""
    agent, reply = _Agent(), {}
    started = thread.tmp / "started"
    command = f"touch {shlex.quote(str(started))}; {thread.job(name)}"

    def work():
        with agent._tool_worker_threads_lock:
            agent._tool_worker_threads.add(threading.current_thread().ident)
        with thread.turn(**turn):
            reply.update(json.loads(terminal_tool(command, task_id="thread", timeout=60)))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    wait_until(started.exists, what="the command started")
    assert agent.redirect("one more thing")
    worker.join(30)
    assert not worker.is_alive()
    return reply


def test_a_yielded_command_records_the_wait(thread):
    reply = _yielded(thread)
    session_id = reply["session_id"]
    assert (reply["status"], reply["notify_on_complete"]) == ("yielded_to_background", True)
    assert "You will be notified when it exits" in reply["note"]
    assert thread.wait(session_id).awaited and _flags(session_id) == (True, True)
    assert _checkpoint(thread, session_id)["awaited"] is True


@pytest.mark.parametrize("mode", ["none", "processes"], ids=["waiting_off", "storage_down"])
def test_a_yielded_command_nobody_waits_for_promises_nothing(thread, monkeypatch, mode):
    if mode == "processes":
        _storage_down(monkeypatch)
    reply = _yielded(thread, mode=mode)
    assert reply["notify_on_complete"] is False and "NOT be told" in reply["note"]
    assert "You will be notified" not in reply["note"]
    assert _flags(reply["session_id"]) == (False, False)
    thread.finish(reply["session_id"])
    assert not _queued(reply["session_id"])


@pytest.mark.parametrize("before_write", [True, False], ids=["already_finished", "exited_before_arm"])
def test_a_yielded_command_that_ends_meanwhile_is_an_ordinary_result(thread, monkeypatch, before_write):
    _exit_during(thread, monkeypatch, before_write=before_write)
    reply = _yielded(thread)
    assert reply["exit_code"] == 0 and "job built" in reply["output"]
    assert "session_id" not in reply and "status" not in reply
    assert not any(_queued(s["session_id"]) for s in process_registry.list_sessions())


def test_a_yielded_command_outside_a_brief_still_notifies(thread):
    reply = _yielded(thread, mode="none", root=False)
    assert reply["notify_on_complete"] is True and thread.wait(reply["session_id"]) is None


# ── what the brief may assume ───────────────────────────────────────────────

def test_every_refusal_reason_of_the_store_has_a_readable_note(thread):
    for reason in ("root_not_here", "launch_conflict", "storage_unavailable", *process_waits._REASONS):
        assert "NOT be told" in process_waits.refusal_note(reason)


def test_a_launch_the_store_calls_finished_while_the_process_runs_is_refused(thread, monkeypatch):
    """The launch row was closed for another reason: the process is not done, so there is no result to return."""
    def closed(session):
        raise AuthorityRefusal("already_finished")

    monkeypatch.setattr(process_waits, "_owner_store", closed)
    session = SimpleNamespace(id="proc_1", launch_id="process:proc_1", owner_profile_home=str(thread.home), sandbox_key="",
                              exited=False, _finish_claimed=False)
    with thread.turn():
        assert process_waits.arm_for_turn(process_registry, session) == "not_recorded"
