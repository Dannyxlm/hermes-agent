"""A completion and the waits it answers commit together, or not at all."""
from __future__ import annotations

import json
import sqlite3

import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority import _admission_store
from tests.fixtures.thread_waits import ThreadLedger, completion_id


@pytest.fixture
def thread(backend, scope_a):
    return ThreadLedger(backend.open(scope_a))


def _ledger(thread):
    with sqlite3.connect(thread.store.store_path) as conn:
        return (conn.execute("SELECT * FROM session_admissions ORDER BY seq").fetchall(),
                conn.execute("SELECT * FROM work_launches ORDER BY launch_id").fetchall())


def _refusal(call):
    with pytest.raises(AuthorityRefusal) as refused:
        call()
    return refused.value.reason


def test_a_completion_takes_its_wait_over_and_its_claim_names_the_brief(thread):
    root = thread.waiting_brief("one", "p1")
    thread.exit("p1")
    assert thread.is_waiting("p1")  # the process ending releases nothing
    follow_up = thread.completion("p1")
    wait = thread.wait("p1")
    assert (wait.awaited, wait.release_reason, wait.continuation_admission_id) == (False, "admitted", follow_up.admission_id)
    claimed = thread.claim()
    assert (claimed.admission_id, claimed.root_admission_id) == (follow_up.admission_id, root.admission_id)


def test_a_failure_after_the_link_leaves_neither_the_turn_nor_the_link(thread, monkeypatch):
    thread.waiting_brief("one", "p1")
    before = _ledger(thread)

    def disk_full(conn, admission_id):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(_admission_store, "_admission", disk_full)
    with pytest.raises(Exception, match="disk is full"):
        thread.completion("p1")
    monkeypatch.undo()
    assert _ledger(thread) == before
    assert thread.is_waiting("p1")


@pytest.mark.parametrize("reason", ["stopped", "consumed", "ceiling"])
def test_a_result_nobody_is_owed_any_more_admits_no_turn(thread, reason):
    thread.waiting_brief("one", "p1", "p2")
    for process_id in ("p1", "p2"):
        thread.release(process_id, reason)
    before = _ledger(thread)
    assert _refusal(lambda: thread.completion("p1", "p2")) == "wait_released"
    assert _ledger(thread) == before


def test_an_exact_replay_after_a_release_returns_the_admitted_turn(thread):
    thread.waiting_brief("one", "p1")
    first = thread.completion("p1")
    thread.settle(thread.claim())
    assert thread.completion("p1").admission_id == first.admission_id


def test_a_batch_links_the_waits_that_are_still_open(thread):
    thread.waiting_brief("one", "p1", "p2")
    thread.release("p1", "ceiling")
    follow_up = thread.completion("p1", "p2")
    assert thread.wait("p1").continuation_admission_id is None
    assert thread.wait("p2").continuation_admission_id == follow_up.admission_id


def test_a_fold_moves_the_earlier_link_to_the_turn_that_carries_both(thread):
    root = thread.waiting_brief("one", "p1", "p2")
    first = thread.completion("p1")
    both = thread.completion("p1", "p2", fold=first)
    assert {thread.wait(p).continuation_admission_id for p in ("p1", "p2")} == {both.admission_id}
    assert thread.row(first).outcome == "cancelled"
    assert thread.claim().root_admission_id == root.admission_id


def test_a_fold_never_mixes_a_threads_result_with_a_persons(thread):
    """The caller answers ``stale_generation`` by admitting the completion on its own."""
    thread.waiting_brief("one", "ours")
    persons = thread.completion("theirs")
    before = _ledger(thread)
    assert _refusal(lambda: thread.completion("theirs", "ours", fold=persons)) == "stale_generation"
    assert _ledger(thread) == before

    ours = thread.completion("ours")
    assert _refusal(lambda: thread.completion("ours", "also-theirs", fold=ours)) == "stale_generation"
    assert thread.row(ours).status == "queued"


def test_a_stopped_result_cannot_ride_a_persons_queued_completion(thread):
    thread.waiting_brief("one", "stopped")
    persons = thread.completion("theirs")
    thread.release("stopped", "stopped")
    assert _refusal(lambda: thread.completion("theirs", "stopped", fold=persons)) == "stale_generation"
    assert _refusal(lambda: thread.completion("stopped")) == "wait_released"
    assert thread.row(persons).status == "queued"


def test_a_process_no_brief_waits_on_is_admitted_as_before(thread):
    first = thread.completion("theirs")
    second = thread.completion("theirs", "also-theirs", fold=first)
    claimed = thread.claim()
    assert (claimed.admission_id, claimed.root_admission_id) == (second.admission_id, None)
    assert thread.wait("theirs") is None


def test_only_an_automation_admission_can_answer_a_wait(thread):
    thread.waiting_brief("one", "p1")
    thread.admit(completion_id("p1"), payload={"text": "typed by a client"})
    assert thread.is_waiting("p1")


@pytest.mark.parametrize("identity", ["not json", json.dumps(["heartbeat", "p1", 1.0]), json.dumps("completion"), json.dumps(["completion"])])
def test_other_automation_identities_answer_nothing(thread, identity):
    thread.waiting_brief("one", "p1")
    thread.admit(identity, principal_id="automation:local:thread")
    assert thread.is_waiting("p1")
