"""Cross-backend checks for launch binding, session reads and delegation retention."""

import pytest

from persistence import AuthorityRefusal, SessionId
from persistence.authority.coordination import DeliveryState, OwnerStamp
from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence.conversation.sessions import NewSession, SessionCountQuery, SessionQuery, SessionWindow
from tests.fixtures.thread_waits import ThreadLedger


def test_launch_reservations_keep_bound_profile_and_distinguish_detached_work(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    other = backend.open(scope_b)
    store.sessions.create(NewSession(SessionId("parent"), "cli", profile_name="owner"))
    lid = store.sessions.reserve_background(
        parent_session_id="parent", child_session_id="bg", title="work", source="cli",
    )
    store.sessions.reserve_helper(
        parent_session_id="parent", child_session_id="helper", metadata={"launch_id": "child", "title": "work"},
    )
    assert store.sessions.get("bg").parent_session_id is None
    assert store.sessions.get("helper").model_config["_delegate_from"] == "parent"
    for key, sid in ((lid, "bg"), ("child", "helper")):
        store.sessions.finish_launch(key, "success")
        assert store.sessions.thread_launch(key) == {
            "child_session_id": sid, "launcher_session_id": "parent", "launcher_profile": "owner",
        }
        assert store.sessions.family_matches_owner(sid, "owner")
        assert not store.sessions.family_matches_owner(sid, "other")
        assert other.sessions.thread_launch(key) is None
    assert not store.sessions.has_unowned_sessions()
    assert not store.sessions.family_matches_owner("missing", "owner")


def test_listing_filters_before_paging_and_hydrates_only_selected_roots(backend, scope_a):
    store = backend.open(scope_a)
    epoch = store.runtime.begin_epoch(instance_id="fixture")
    for sid in ("chat", "archived", "thread"):
        store.sessions.create(NewSession(SessionId(sid), "cli"))
    store.sessions.set_title("chat", "unique")
    assert store.sessions.unique_title_id("unique") == "chat"
    assert store.sessions.unique_title_id("missing") is None
    store.sessions.set_archived("archived", True)
    fields = dict(started_by_session="chat", started_by_profile=store.sessions.store_owner(), launch_id="thread:one")
    store.bindings.bind_resumed_launch(epoch=epoch + 1, session_id="thread", fields=fields)
    assert store.sessions.thread_launch("thread:one") is None
    store.bindings.bind_resumed_launch(epoch=epoch, session_id="thread", fields=fields)
    assert store.lineage.thread_parents(["chat", "thread"]) == {"thread": "chat"}
    query, window = SessionQuery(sources=("cli",)), SessionWindow(limit=1)
    store.messages.append_batch("chat", [NewMessage("user", "a preview")])
    selected = store.sessions.listing_rows(query, window, selection_only=True, exclude_threads=True)
    assert [row["id"] for row in selected] == ["chat"]
    hydrated = store.sessions.hydrate_listing(selected, compact_rows=True)
    assert [(row["id"], row["preview"]) for row in hydrated] == [("chat", "a preview")]
    assert store.sessions.listing_rows(query, window, root_ids=[]) == []
    assert store.sessions.listing_counts(SessionCountQuery(), exclude_threads=True) == (1, 1)
    assert store.sessions.listing_counts(SessionCountQuery()) == (2, 1)


def test_read_watermark_visible_dialogue_and_replay_preserve_distinct_identity(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SessionId("chat"), "cli"))
    store.sessions.track_read_from_birth("chat")
    assert store.sessions.get("chat").last_read_at == 0.0
    store.sessions.set_read("chat")
    stamp = store.sessions.get("chat").last_read_at
    store.sessions.track_read_from_birth("chat")
    assert store.sessions.get("chat").last_read_at == stamp > 0
    store.messages.append_batch("chat", [
        NewMessage("user", "again", message_uid="earlier"),
        NewMessage("user", "again", message_uid="staged"),
    ])
    request = ConversationRequest(include_row_ids=True, repair_alternation=True, exclude_message_uid="staged")
    assert [row.message_uid for row in store.messages.read_conversation("chat", request)] == ["earlier"]
    store.messages.append_batch("chat", [NewMessage("assistant", "internal", display_kind="hidden")])
    assert store.messages.latest_visible_dialogue("chat") == {
        "role": "user", "content": "again", "display_kind": None, "display_metadata": None,
    }


def test_receipt_metadata_omits_payload_and_retention_marks_dropped_results(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SessionId("chat"), "cli"))
    epoch = store.runtime.begin_epoch(instance_id="fixture")
    record, _ = store.admissions.admit(
        epoch=epoch, session_id="chat", principal_id="p", request_id="turn", payload={"text": "fixture"},
    )
    keys = ("admission_id", "target_session_id", "principal_id", "seq", "status", "outcome", "owner_epoch", "generation")
    assert store.admissions.receipt_metadata(admission_id=record.admission_id) == {key: getattr(record, key) for key in keys}
    ledger = store.coordination
    ledger.record_delegation_dispatch(
        delegation_id="id", origin_session="origin", origin_ui_session_id="ui", parent_session_id="chat",
        dispatched_at=1, owner=OwnerStamp(pid=1, started_at=None), task={},
    )
    ledger.record_delegation_completion(delegation_id="id", state="completed", completed_at=2, event={}, result={"ok": True})
    ledger.prune_delegation_history(now=10, cutoff=0, max_completed=1, max_pending=0)
    dropped = ledger.get_delegation(delegation_id="id")
    assert dropped.delivery_state == DeliveryState.DROPPED
    assert dropped.result == {"ok": True}


def _wait_facts(thread, process_id):
    wait = thread.wait(process_id)
    return wait.awaited, wait.release_reason, wait.root_admission_id, wait.continuation_admission_id, wait.session_id


def test_a_wait_is_armed_linked_and_claimed_with_its_brief(backend, scope_a, scope_b):
    thread, elsewhere = ThreadLedger(backend.open(scope_a)), ThreadLedger(backend.open(scope_b))
    root = thread.waiting_brief("one", "p1", "p2")
    assert [wait.process_id for wait in thread.store.sessions.open_waits()] == ["p1", "p2"]
    assert elsewhere.store.sessions.open_waits() == [] and elsewhere.wait("p1") is None
    follow_up = thread.completion("p1")
    assert _wait_facts(thread, "p1") == (False, "admitted", root.admission_id, follow_up.admission_id, "thread")
    claimed = thread.claim()
    assert claimed.root_admission_id == root.admission_id
    assert thread.release("p2", "consumed", claimed) == "thread"
    assert _wait_facts(thread, "p2") == (False, "consumed", root.admission_id, follow_up.admission_id, "thread")
    assert thread.release("p2", "lost") is None
    thread.brief("two")
    for call, reason in ((lambda: elsewhere.arm("p3", root), "root_not_here"), (lambda: thread.arm("p3", thread.brief("three")), "turn_ended"),
                         (lambda: thread.completion("p2"), "wait_released")):
        with pytest.raises(AuthorityRefusal) as refused:
            call()
        assert refused.value.reason == reason


def test_a_failed_brief_cancels_its_follow_up_and_hands_running_work_on(backend, scope_a):
    thread = ThreadLedger(backend.open(scope_a))
    thread.brief("one")
    root = thread.claim()
    for process_id in ("ended", "running"):
        thread.arm(process_id, root)
    follow_up, heir = thread.completion("ended"), thread.brief("two")
    assert thread.settle(root, "failed").cancelled_follow_ups == (follow_up.admission_id,)
    assert thread.store.admissions.cancelled_follow_ups(admission_id=root.admission_id) == (follow_up.admission_id,)
    assert thread.row(follow_up).outcome == "cancelled"
    assert _wait_facts(thread, "running") == (True, None, heir.admission_id, None, "thread")
    assert thread.cancel(heir).cancelled_follow_ups == ()
    assert thread.wait("running").release_reason == "root_ended"
    new = thread.brief("three")
    assert _wait_facts(thread, "running") == (True, None, new.admission_id, None, "thread")


def test_a_stop_releases_waits_and_cancels_queued_follow_ups(backend, scope_a):
    thread = ThreadLedger(backend.open(scope_a))
    root = thread.waiting_brief("one", "p1", "p2")
    first = thread.completion("p1")
    both = thread.completion("p1", "p2", fold=first)
    thread.brief("two")
    released = thread.stop()
    assert (list(released.processes), list(released.cancelled_follow_ups), list(released.roots)) == ([], [both.admission_id], [root.admission_id])
    assert thread.row(both).outcome == "cancelled"
    second = thread.claim()
    thread.arm("p3", second)
    assert [process["process_id"] for process in thread.stop().processes] == ["p3"]
    assert _wait_facts(thread, "p3")[:2] == (False, "stopped")
    again = thread.stop()
    assert ([process["process_id"] for process in again.processes], list(again.roots)) == (["p3"], [])


def _refused(call):
    with pytest.raises(AuthorityRefusal) as refused:
        call()
    return refused.value.reason, refused.value.detail


@pytest.mark.parametrize("in_follow_up", [False, True], ids=["brief", "follow-up"])
def test_a_turn_running_at_a_stop_can_wait_for_nothing_more(backend, scope_a, in_follow_up):
    thread = ThreadLedger(backend.open(scope_a))
    thread.brief("one")
    root = running = thread.claim()
    if in_follow_up:
        thread.arm("first", root)
        thread.settle(root)
        thread.completion("first")
        running = thread.claim()
    assert list(thread.stop().processes) == []

    assert [_refused(lambda: thread.arm("late", root)) for _ in range(2)] == [("turn_ended", "stopped")] * 2
    assert _wait_facts(thread, "late") == (False, "stopped", root.admission_id, None, "thread")
    assert [process["process_id"] for process in thread.stop().processes] == ["late"]  # until it has ended

    thread.settle(running, "interrupted")
    assert _refused(lambda: thread.arm("later", root)) == ("turn_ended", None) and thread.wait("later") is None
    thread.brief("two")
    assert thread.wait("late").release_reason == "stopped"
    assert thread.arm("fresh", thread.claim()) and thread.is_waiting("fresh")


@pytest.mark.parametrize("ending", ["settled", "returned", "resolved"])
def test_what_a_stop_holds_against_a_turn_goes_with_the_turn(backend, scope_a, ending):
    thread = ThreadLedger(backend.open(scope_a))
    thread.brief("one")
    turn, admissions = thread.claim(), thread.store.admissions
    before = set(thread.store.state_meta.list_prefix("thread."))
    thread.stop()
    assert set(thread.store.state_meta.list_prefix("thread.")) != before
    key = {"epoch": thread.epoch, "admission_id": turn.admission_id, "generation": turn.generation}
    if ending == "settled":
        thread.settle(turn)
    elif ending == "returned":
        admissions.return_claim(**key, queued_owner_epoch=turn.queued_owner_epoch)
        assert thread.arm("p1", thread.claim())
    else:
        assert admissions.mark_unknown(**key) == "unknown"
        admissions.resolve_unknown(**key)
    assert set(thread.store.state_meta.list_prefix("thread.")) == before


def test_a_stop_ends_what_a_failed_brief_left_running(backend, scope_a):
    thread = ThreadLedger(backend.open(scope_a))
    thread.brief("one")
    root = thread.claim()
    for process_id in ("ended", "running"):
        thread.arm(process_id, root)
    thread.exit("ended")
    thread.settle(root, "failed")
    released = thread.stop()
    assert ([process["process_id"] for process in released.processes], list(released.roots)) == (["running"], [])
    thread.brief("two")
    assert [thread.wait(process_id).release_reason for process_id in ("ended", "running")] == ["root_ended", "stopped"]


def test_a_turn_that_only_read_a_result_cannot_wait_for_its_brief(backend, scope_a):
    thread = ThreadLedger(backend.open(scope_a))
    root = thread.waiting_brief("one", "p1")
    thread.admit("hello")
    person = thread.claim()
    thread.release("p1", "consumed", person)
    assert thread.wait("p1").continuation_admission_id == person.admission_id
    assert _refused(lambda: thread.arm("p2", root)) == ("turn_ended", None)
