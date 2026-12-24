"""Arming and releasing a wait: who may arm it, that the first release wins, and what a stop ends."""
from __future__ import annotations

import sqlite3

import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.conversation._store import launch_waits
from tests.fixtures.thread_waits import ThreadLedger, process_launch, summary


@pytest.fixture
def thread(backend, scope_a):
    return ThreadLedger(backend.open(scope_a))


def _refusal(call):
    with pytest.raises(AuthorityRefusal) as refused:
        call()
    return refused.value.reason


def _marker(thread, session_id="thread"):
    with sqlite3.connect(thread.store.store_path) as conn:
        return conn.execute("SELECT settle_after_run, runtime_revision FROM sessions WHERE id=?", (session_id,)).fetchone()


def _set_marker(thread, marker):
    thread.store.holder()._execute_write(
        lambda conn: conn.execute("UPDATE sessions SET settle_after_run=? WHERE id='thread'", (marker,)))


def test_a_brief_of_another_store_cannot_be_waited_on_here(thread, backend, scope_b):
    elsewhere = ThreadLedger(backend.open(scope_b))
    elsewhere.brief("theirs")
    root = elsewhere.claim()
    assert _refusal(lambda: thread.arm("p1", root)) == "root_not_here"
    assert thread.wait("p1") is None
    assert elsewhere.arm("p1", root)


def test_arming_records_a_missing_launch_and_repeats_safely(thread):
    thread.brief("one")
    root = thread.claim()
    assert thread.arm("p1", root)
    first = thread.wait("p1")
    assert (first.awaited, first.root_admission_id, first.title, first.process_id) == (True, root.admission_id, "just build", "p1")
    assert thread.arm("p1", root)
    assert thread.wait("p1") == first
    assert [wait.launch_id for wait in thread.store.sessions.open_waits()] == ["process:p1"]


def test_arming_keeps_the_launch_the_spawn_recorded(thread):
    thread.brief("one")
    root = thread.claim()
    launch = process_launch("p1", title="a title that is much longer than forty characters, so it is cut")
    thread.store.sessions.record_launch(launch["launch_id"], **{k: v for k, v in launch.items() if k != "launch_id"})
    assert thread.store.sessions.arm_wait(launch, root_admission_id=root.admission_id, cap=8)
    changed = {**launch, "launcher_session_id": "someone-else"}
    assert _refusal(lambda: thread.store.sessions.arm_wait(changed, root_admission_id=root.admission_id, cap=8)) == "launch_conflict"


def test_a_second_brief_cannot_take_a_process_the_first_waits_on(thread):
    first = thread.waiting_brief("one", "p1")
    thread.brief("two")
    second = thread.claim()
    assert thread.arm("p1", second) is False
    assert thread.wait("p1").root_admission_id == first.admission_id


def test_a_process_that_already_ended_is_not_awaited(thread):
    thread.brief("one")
    root = thread.claim()
    launch = process_launch("p1")
    thread.store.sessions.record_launch(launch["launch_id"], **{k: v for k, v in launch.items() if k != "launch_id"})
    thread.exit("p1")
    assert _refusal(lambda: thread.arm("p1", root)) == "already_finished"
    assert thread.wait("p1") is None


def test_only_a_running_turn_of_the_brief_can_arm(thread):
    root = thread.brief("one")
    assert _refusal(lambda: thread.arm("p1", root)) == "turn_ended"  # still queued
    turn = thread.claim()
    assert thread.arm("p1", turn)
    thread.settle(turn)
    # A tool thread the settled turn left behind.
    assert _refusal(lambda: thread.arm("p2", turn)) == "turn_ended"
    thread.exit("p1")
    thread.completion("p1")
    assert _refusal(lambda: thread.arm("p2", turn)) == "turn_ended"
    thread.claim()  # the brief's follow-up runs now, and may wait again under it
    assert thread.arm("p2", turn)


def test_a_brief_gets_at_most_its_cap_of_follow_ups(thread):
    thread.brief("one")
    root = thread.claim()
    assert all(thread.arm(f"p{n}", root, cap=3) for n in range(3))
    assert _refusal(lambda: thread.arm("p3", root, cap=3)) == "follow_up_cap"
    # Two results in one follow-up count once. One read in the turn costs nothing.
    thread.completion("p0", "p1")
    thread.release("p2", "consumed", root)
    assert all(thread.arm(f"q{n}", root, cap=3) for n in range(2))
    assert _refusal(lambda: thread.arm("q2", root, cap=3)) == "follow_up_cap"


def test_the_first_release_wins(thread):
    root = thread.waiting_brief("one", "p1")
    assert thread.release("p1", "lost") == "thread"
    assert thread.release("p1", "ceiling") is None
    assert summary(thread.wait("p1")).__dict__ == {"awaited": False, "reason": "lost", "root": root.admission_id, "turn": None}
    assert thread.store.sessions.open_waits() == []
    assert thread.release("never-armed", "lost") is None


def test_the_turn_that_read_a_result_is_linked_unless_a_brief_did(thread):
    root = thread.waiting_brief("one", "p1", "p2", "p3", "p4")
    thread.exit("p1")
    completion = thread.completion("p1")
    own = thread.claim()
    assert own.admission_id == completion.admission_id
    thread.release("p2", "consumed", own)
    assert thread.wait("p2").continuation_admission_id == own.admission_id
    thread.settle(own)

    thread.admit("hello")
    person = thread.claim()
    thread.release("p3", "consumed", person)
    assert thread.wait("p3").continuation_admission_id == person.admission_id
    assert person.root_admission_id is None
    thread.settle(person)

    thread.brief("two")
    other = thread.claim()
    thread.release("p4", "consumed", other)
    assert summary(thread.wait("p4")).__dict__ == {"awaited": False, "reason": "consumed", "root": root.admission_id, "turn": None}


def test_a_turn_ahead_of_its_brief_is_never_linked_as_its_follow_up(thread):
    """A queued brief can take a wait over. A person's turn already ahead of it may then read the result."""
    thread.brief("one")
    first = thread.claim()
    thread.arm("p1", first)
    person = thread.admit("hello")
    heir = thread.brief("two")
    thread.settle(first, "failed")
    assert thread.wait("p1").root_admission_id == heir.admission_id
    running = thread.claim()
    assert running.admission_id == person.admission_id
    thread.release("p1", "consumed", running)
    assert summary(thread.wait("p1")).__dict__ == {"awaited": False, "reason": "consumed", "root": heir.admission_id, "turn": None}


@pytest.mark.parametrize("reason,consumer,kept", [
    ("consumed", "root", True), ("consumed", "own", True), ("consumed", "person", False), ("consumed", None, False),
    ("exited_before_arm", "own", True), ("lost", None, False), ("ceiling", None, False), ("undeliverable", None, False)])
def test_a_release_keeps_the_armed_settle_only_when_the_briefs_own_chain_has_the_result(thread, reason, consumer, kept):
    root = thread.waiting_brief("one", "p1", "p2")
    thread.completion("p1")
    turns = {"root": root, None: None}
    if consumer == "person":
        thread.settle(thread.claim())
        thread.admit("hello")
    turns[consumer if consumer not in turns else "running"] = thread.claim()
    fence = launch_waits.format_wait_fence(root.admission_id)
    _set_marker(thread, fence)
    revision = _marker(thread)[1]
    thread.release("p2", reason, turns[consumer])
    assert _marker(thread) == ((fence, revision) if kept else (None, revision + 1))


@pytest.mark.parametrize("reason,consumer,kept", [("lost", None, False), ("consumed", "root", True)])
def test_a_lost_result_keeps_the_thread_listed_whichever_brief_the_settle_is_armed_on(thread, reason, consumer, kept):
    root = thread.waiting_brief("one", "p1")
    other = launch_waits.format_wait_fence(thread.waiting_brief("two", "p2").admission_id)
    _set_marker(thread, other)
    thread.release("p1", reason, consumer and root)
    assert _marker(thread)[0] == (other if kept else None)


@pytest.mark.parametrize("marker", ["adm:3:other", "lease:pid=1:1.0", None])
def test_a_release_never_touches_another_settle_marker(thread, marker):
    thread.waiting_brief("one", "p1")
    _set_marker(thread, marker)
    before = _marker(thread)
    thread.release("p1", "lost")
    assert _marker(thread) == before


def test_stop_ends_every_wait_and_queued_follow_up_of_the_thread(thread):
    first = thread.waiting_brief("one", "p1", "p2")
    second = thread.waiting_brief("two", "p3")
    thread.exit("p1")
    follow_up = thread.completion("p1")
    person = thread.admit("hello")
    _set_marker(thread, launch_waits.format_wait_fence(first.admission_id))

    released = thread.stop()

    assert [p["process_id"] for p in released.processes] == ["p2", "p3"]
    assert released.cancelled_follow_ups == [follow_up.admission_id]
    assert set(released.roots) == {first.admission_id, second.admission_id}
    assert (thread.row(follow_up).status, thread.row(follow_up).outcome) == ("terminal", "cancelled")
    assert thread.row(person).status == "queued"
    assert _marker(thread)[0] is None
    assert [thread.wait(p).release_reason for p in ("p1", "p2", "p3")] == ["admitted", "stopped", "stopped"]


def test_a_second_stop_lists_only_what_is_still_running(thread):
    thread.waiting_brief("one", "p1", "p2")
    thread.stop()
    thread.exit("p1", "parent_stop")
    again = thread.stop()
    assert ([p["process_id"] for p in again.processes], again.roots, again.cancelled_follow_ups) == (["p2"], [], [])


def test_a_stop_needs_the_owners_epoch(thread):
    thread.waiting_brief("one", "p1")
    thread.store.runtime.begin_epoch(instance_id="next-owner")
    with pytest.raises(AuthorityRefusal):
        thread.stop()
    assert thread.is_waiting("p1")


def test_stale_launches_are_open_processes_nobody_waits_on(thread):
    thread.waiting_brief("one", "waited", "released")
    thread.release("released", "ceiling")
    for process_id in ("silent", "ended"):
        launch = process_launch(process_id)
        thread.store.sessions.record_launch(launch["launch_id"], **{k: v for k, v in launch.items() if k != "launch_id"})
    thread.exit("ended")
    created = thread.wait("waited").awaited_at
    assert thread.store.sessions.stale_process_launches(before=created - 60) == []
    assert thread.store.sessions.stale_process_launches(before=created + 60) == ["process:released", "process:silent"]


def test_the_wait_reads_use_their_indexes(thread):
    thread.waiting_brief("one", "p1")
    holder = thread.store.holder()
    statements = []
    with holder._read_ctx() as conn:
        conn.set_trace_callback(statements.append)
        try:
            launch_waits.open_wait_root_on_conn(conn, ["thread"])
            launch_waits.open_waits(holder)
            launch_waits.root_of_on_conn(conn, "turn", "automation:local")
        finally:
            conn.set_trace_callback(None)
        plan = [row[3] for sql in statements if sql.lstrip().startswith("SELECT")
                for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    assert not any(line.startswith("SCAN w") and "INDEX" not in line for line in plan), plan
    assert not any(line.startswith("SCAN") and "session_admissions" in line for line in plan), plan
    for index in ("idx_work_launches_awaited", "idx_work_launches_continuation"):
        assert any(index in line for line in plan), plan
