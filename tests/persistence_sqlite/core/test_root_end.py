"""What happens to a brief's background results when it ends without completing, through every way it can end."""
from __future__ import annotations

import sqlite3

import pytest

from persistence.authority.admissions import QueuedReplacement
from session_rules.launches import WAIT_LIMIT_S
from tests.fixtures.thread_waits import ThreadLedger

ENDINGS = ("failed", "interrupted", "rejected", "discarded", "cancelled", "edited")


class Ending:
    """A brief holding waits on ``running`` and ``ended``, and the call that ends it without completing. A queued
    brief holds the waits it took over from one that failed."""

    def __init__(self, thread, how):
        self.thread, self.how = thread, how
        thread.brief("root" if how not in ("cancelled", "edited") else "zero")
        self.root = thread.claim()
        for process_id in ("running", "ended"):
            assert thread.arm(process_id, self.root)
        if how in ("cancelled", "edited"):
            heir = thread.brief("root")
            thread.settle(self.root, "failed")
            self.root = heir
        assert {wait.root_admission_id for wait in thread.store.sessions.open_waits()} == {self.root.admission_id}

    def end(self):
        """End the brief; the ids of the follow-ups that ended with it."""
        thread, admissions = self.thread, self.thread.store.admissions
        if self.how == "cancelled":
            return thread.cancel(self.root).cancelled_follow_ups
        if self.how == "edited":
            thread.admit("an edited message", replaces=QueuedReplacement(self.root.admission_id))
            return admissions.cancelled_follow_ups(admission_id=self.root.admission_id)
        if self.how == "discarded":
            thread.epoch = thread.store.runtime.begin_epoch(instance_id="after-the-crash")
            admissions.recover(epoch=thread.epoch)
            assert thread.row(self.root).status == "unknown"
            return admissions.resolve_unknown(epoch=thread.epoch, admission_id=self.root.admission_id,
                                              generation=self.root.generation).cancelled_follow_ups
        return thread.settle(self.root, self.how).cancelled_follow_ups


@pytest.fixture
def thread(backend, scope_a):
    return ThreadLedger(backend.open(scope_a))


@pytest.fixture(params=ENDINGS)
def ending(request, thread):
    return Ending(thread, request.param)


def _assert_follow_ups_run_after_their_brief(thread):
    with sqlite3.connect(thread.store.store_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM work_launches w JOIN session_admissions r ON r.admission_id=w.root_admission_id "
            "JOIN session_admissions c ON c.admission_id=w.continuation_admission_id WHERE c.seq<=r.seq").fetchone() == (0,)


def test_a_queued_follow_up_ends_with_its_brief_and_is_not_moved(thread, ending):
    thread.exit("ended")
    follow_up = thread.completion("ended")
    later = thread.brief("later")

    assert ending.end() == (follow_up.admission_id,)

    row = thread.row(follow_up)
    assert (row.status, row.outcome) == ("terminal", "cancelled")
    wait = thread.wait("ended")
    assert (wait.root_admission_id, wait.continuation_admission_id) == (ending.root.admission_id, follow_up.admission_id)
    assert thread.row(later).status == "queued"
    # A retry that finds the ending committed learns the same ids.
    assert thread.store.admissions.cancelled_follow_ups(admission_id=ending.root.admission_id) == (follow_up.admission_id,)


def test_a_running_process_goes_to_the_next_queued_brief_with_its_clock(thread, ending):
    thread.exit("ended")
    since = thread.wait("running").awaited_at
    thread.admit("a person's message")
    heir, _ = thread.brief("next"), thread.brief("after-next")

    assert ending.end() == ()

    moved, finished = thread.wait("running"), thread.wait("ended")
    assert (moved.awaited, moved.root_admission_id, moved.awaited_at) == (True, heir.admission_id, since)
    assert (finished.awaited, finished.release_reason, finished.root_admission_id) == (False, "root_ended", ending.root.admission_id)
    thread.exit("running")
    follow_up = thread.completion("running")
    assert thread.wait("running").continuation_admission_id == follow_up.admission_id
    _assert_follow_ups_run_after_their_brief(thread)


def test_without_a_next_brief_the_waits_end_with_it(thread, ending):
    thread.admit("a person's message")
    ending.end()
    assert [thread.wait(p).release_reason for p in ("running", "ended")] == ["root_ended", "root_ended"]
    assert thread.store.sessions.open_waits() == []


def test_a_brief_sent_just_after_takes_over_what_still_runs(thread, ending):
    thread.exit("ended")
    since = thread.wait("running").awaited_at
    ending.end()
    thread.admit("a person's message")
    assert not thread.is_waiting("running")
    new = thread.brief("new")
    wait = thread.wait("running")
    assert (wait.awaited, wait.root_admission_id, wait.awaited_at, wait.release_reason) == (True, new.admission_id, since, None)
    assert thread.wait("ended").release_reason == "root_ended"


def test_a_follow_up_shared_with_a_brief_that_did_not_fail_stays(backend, scope_a):
    for number, how in enumerate(ENDINGS):
        thread = ThreadLedger(backend.open(scope_a), f"thread-{number}")
        good = thread.waiting_brief("good", f"theirs-{number}")
        thread.brief("bad")
        bad = thread.claim()
        thread.arm(f"ours-{number}", bad)
        if how in ("cancelled", "edited"):
            heir = thread.brief("heir")
            thread.settle(bad, "failed")
            bad = heir
        shared = thread.completion(f"theirs-{number}", f"ours-{number}")
        ending = Ending.__new__(Ending)
        ending.thread, ending.how, ending.root = thread, how, bad
        assert ending.end() == ()
        assert thread.row(shared).status == "queued"
        if how != "discarded":  # the edit's own turn runs first there
            follow_up = thread.claim()
            while follow_up.admission_id != shared.admission_id:
                thread.settle(follow_up)
                follow_up = thread.claim()
            assert follow_up.root_admission_id == bad.admission_id  # the newer of the two
        assert thread.wait(f"theirs-{number}").root_admission_id == good.admission_id


def test_a_stopped_wait_is_never_taken_over(thread):
    ending = Ending(thread, "failed")
    thread.stop()
    ending.end()
    thread.brief("new")
    assert [thread.wait(p).release_reason for p in ("running", "ended")] == ["stopped", "stopped"]


def test_a_wait_past_its_limit_is_not_taken_over(thread):
    ending = Ending(thread, "failed")
    ending.end()
    thread.store.holder()._execute_write(lambda conn: conn.execute(
        "UPDATE work_launches SET awaited_at=awaited_at-? WHERE launch_id='process:running'", (WAIT_LIMIT_S,)))
    new = thread.brief("new")
    assert not thread.is_waiting("running")
    assert thread.wait("ended").root_admission_id == new.admission_id


def test_another_threads_brief_takes_nothing_over(thread):
    Ending(thread, "failed").end()
    ThreadLedger(thread.store, "other-thread").brief("new")
    assert thread.wait("running").release_reason == "root_ended"


def test_a_completed_brief_keeps_its_waits_and_follow_ups(thread):
    root = thread.waiting_brief("one", "p1", "p2")
    follow_up = thread.completion("p1")
    assert thread.store.admissions.cancelled_follow_ups(admission_id=root.admission_id) == ()
    assert thread.cancel(root).cancelled_follow_ups == ()  # a terminal row is returned unchanged
    assert thread.row(follow_up).status == "queued"
    assert thread.is_waiting("p2")


def test_a_failed_follow_up_leaves_its_briefs_other_waits_open(thread):
    thread.waiting_brief("one", "p1", "p2")
    thread.completion("p1")
    turn = thread.claim()
    assert thread.settle(turn, "failed").cancelled_follow_ups == ()
    assert thread.is_waiting("p2")
