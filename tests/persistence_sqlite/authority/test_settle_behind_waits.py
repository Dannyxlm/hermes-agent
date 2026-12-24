"""Settling a thread that is owed a background result: "when done" means after the turn that reports it, however many
briefs wait and whatever ends the wait. Nothing else settles such a chat."""
from __future__ import annotations

import os
import sqlite3

import pytest

from persistence.authority import runtime as rt
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._inbox_chat_batch import inbox_settle_chats
from persistence.sqlite.authority._settle import format_lease_fence
from persistence.sqlite.housekeeping._auto_settle import auto_settle_inactive_sessions
from tests.fixtures.thread_waits import ThreadLedger

DAY = 86400.0


class Chat(ThreadLedger):
    def _session(self, session_id=None):
        with sqlite3.connect(self.store.store_path) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM sessions WHERE id=?", (session_id or self.session_id,)).fetchone()

    def settle_chat(self, session_id=None, **command):
        revision = self._session(session_id)["runtime_revision"]
        return self.store.runtime.mutate(
            self.epoch, principal_id="user", session_id=session_id or self.session_id, request_id=f"settle-{revision}",
            expected_revision=revision, command=rt.Sidebar(**command), owner=None).result

    @property
    def fence(self):
        return self._session()["settle_after_run"]

    @property
    def settled(self):
        return bool(self._session()["settled"])

    def runs(self, outcome="completed"):
        """The next queued turn, start to end."""
        turn = self.claim()
        self.settle(turn, outcome)
        return turn


@pytest.fixture
def chat(backend, scope_a):
    return Chat(backend.open(scope_a))


def test_when_done_waits_for_the_turn_that_reports_the_result(chat):
    root = chat.waiting_brief("one", "p1")
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        chat.settle_chat(settled=True)
    armed = chat.settle_chat(when_done=True)
    assert (armed["settled"], armed["settle_after_run"]) == (False, True)
    assert chat.fence == "wait:" + root.admission_id

    chat.completion("p1")
    turn = chat.claim()
    assert (chat.settled, chat.fence) == (False, "wait:" + root.admission_id)
    chat.settle(turn)
    assert (chat.settled, chat.fence) == (True, None)


def test_a_report_that_is_queued_but_not_running_can_be_waited_for(chat):
    root = chat.waiting_brief("one", "p1")
    chat.completion("p1")
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        chat.settle_chat(settled=True)
    chat.settle_chat(when_done=True)
    assert chat.fence == "wait:" + root.admission_id
    chat.runs()
    assert chat.settled


def test_a_running_brief_that_leaves_a_build_behind_settles_after_it(chat):
    chat.brief("one")
    root = chat.claim()
    chat.settle_chat(when_done=True)
    assert chat.fence.startswith("adm:")
    chat.arm("p1", root)
    chat.settle(root)
    assert (chat.settled, chat.fence) == (False, "wait:" + root.admission_id)
    chat.completion("p1")
    chat.runs()
    assert chat.settled


def test_a_report_that_starts_another_build_keeps_the_chat_open(chat):
    root = chat.waiting_brief("one", "p1")
    chat.settle_chat(when_done=True)
    chat.completion("p1")
    turn = chat.claim()
    chat.arm("p2", root)
    chat.settle(turn)
    assert (chat.settled, chat.fence) == (False, "wait:" + root.admission_id)
    chat.completion("p2")
    chat.runs()
    assert chat.settled


@pytest.mark.parametrize("order", [("p1", "p2"), ("p2", "p1")])
def test_two_waiting_briefs_settle_once_after_the_last_report(chat, order):
    chat.waiting_brief("one", "p1")
    chat.waiting_brief("two", "p2")
    chat.settle_chat(when_done=True)
    chat.completion(order[0])
    chat.runs()
    assert not chat.settled and chat.fence.startswith("wait:")
    chat.completion(order[1])
    chat.runs()
    assert (chat.settled, chat.fence) == (True, None)


def test_one_turn_that_reports_two_results_settles_it(chat):
    chat.waiting_brief("one", "p1")
    chat.waiting_brief("two", "p2")
    chat.settle_chat(when_done=True)
    first = chat.completion("p1")
    chat.completion("p1", "p2", fold=first)
    chat.runs()
    assert (chat.settled, chat.fence) == (True, None)


def test_a_result_read_by_the_reporting_turn_still_settles(chat):
    root = chat.waiting_brief("one", "p1", "p2")
    chat.settle_chat(when_done=True)
    chat.completion("p1")
    turn = chat.claim()
    chat.release("p2", "consumed", consumer=turn)
    assert chat.fence == "wait:" + root.admission_id
    chat.settle(turn)
    assert chat.settled


def test_a_brief_that_reads_what_it_took_over_settles_itself(chat):
    chat.brief("one")
    failed = chat.claim()
    chat.arm("p1", failed)
    heir = chat.brief("two")
    chat.settle(failed, "failed")
    chat.settle_chat(when_done=True)  # queued, with nothing running: only the wait names it
    assert chat.fence == "wait:" + heir.admission_id
    turn = chat.claim()
    chat.release("p1", "consumed", consumer=turn)
    chat.settle(turn)
    assert (chat.settled, chat.fence) == (True, None)


@pytest.mark.parametrize("reason", ["lost", "undeliverable", "ceiling", "stopped"])
def test_a_wait_that_ends_without_a_report_leaves_the_chat_visible(chat, reason):
    chat.waiting_brief("one", "p1")
    chat.settle_chat(when_done=True)
    if reason == "stopped":
        chat.stop()
    else:
        chat.release("p1", reason)
    assert (chat.settled, chat.fence) == (False, None)


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_a_report_that_does_not_complete_leaves_the_chat_visible(chat, outcome):
    chat.waiting_brief("one", "p1")
    chat.settle_chat(when_done=True)
    chat.completion("p1")
    chat.runs(outcome)
    assert (chat.settled, chat.fence) == (False, None)


def test_another_message_queued_behind_the_report_disarms_it(chat):
    chat.waiting_brief("one", "p1")
    chat.completion("p1")
    chat.brief("two")
    chat.settle_chat(when_done=True)
    chat.runs()
    assert (chat.settled, chat.fence) == (False, None)


def test_another_message_that_runs_first_does_not_settle_it(chat):
    root = chat.waiting_brief("one", "p1")
    chat.brief("two")
    chat.settle_chat(when_done=True)
    chat.runs()
    assert (chat.settled, chat.fence) == (False, "wait:" + root.admission_id)
    chat.completion("p1")
    chat.runs()
    assert chat.settled


def test_a_leased_turn_hands_its_settle_to_the_report(chat):
    root = chat.waiting_brief("one", "p1")
    holder = f"pid={os.getpid()}:turn=side"
    turns = chat.store.coordination
    assert turns.try_acquire_turn_lease(session_id=chat.session_id, holder=holder, ttl_seconds=120.0)
    acquired_at, _ = turns.turn_lease_info(session_id=chat.session_id, holder=holder)
    chat.settle_chat(when_done=True)
    assert chat.fence == format_lease_fence(holder, acquired_at)
    assert not turns.finalize_sidecar_settle_after_run(
        session_id=chat.session_id, holder=holder, acquired_at=acquired_at, clean=True)
    turns.release_turn_lease(session_id=chat.session_id, holder=holder)
    assert (chat.settled, chat.fence) == (False, "wait:" + root.admission_id)
    chat.completion("p1")
    chat.runs()
    assert chat.settled


def test_settling_the_lead_leaves_a_waiting_thread_open(chat):
    chat.store.sessions.create(NewSession(session_id="lead", source="gui"))
    chat.store.sessions.record_launch(launch_id="thread:t", kind="lane", launcher_profile="profile-a",
                                      launcher_session_id="lead", child_profile="profile-a")
    chat.store.sessions.bind_launch("thread:t", child_session_id=chat.session_id)
    chat.waiting_brief("one", "p1")
    result = chat.settle_chat("lead", settled=True, cascade_children=True)
    assert (result["settled"], result["cascaded_targets"], chat.settled) == (True, [], False)


@pytest.mark.parametrize("queued", [False, True], ids=["build running", "report queued"])
def test_the_inbox_and_the_quiet_days_sweep_leave_a_waiting_chat_alone(chat, queued):
    chat.waiting_brief("one", "p1")
    if queued:
        chat.completion("p1")
    holder = chat.store.holder()
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        inbox_settle_chats(holder, [chat.session_id], single=True)
    assert inbox_settle_chats(holder, [chat.session_id])[:2] == ([], [chat.session_id])
    later = chat._session()["last_activity_at"] or chat._session()["started_at"]
    assert auto_settle_inactive_sessions(holder, default_days=1, now=later + 9 * DAY) == ()
    assert not chat.settled

    chat.release("p1", "lost") if not queued else chat.runs()
    assert auto_settle_inactive_sessions(holder, default_days=1, now=later + 9 * DAY) == (chat.session_id,)
