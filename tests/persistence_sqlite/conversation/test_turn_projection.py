"""Application turn data survives through the public conversation repositories."""

from contextlib import closing
import sqlite3

from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence.core.identity import SessionId
from sqlite_support import read_only_db_uri
from tests.persistence_sqlite.conftest import store_for


def test_replay_excludes_only_the_staged_uid_before_merging_adjacent_users(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SessionId("chat"), "cli"))
    store.messages.append_batch("chat", [
        NewMessage("user", "again", message_uid="earlier"),
        NewMessage("user", "again", message_uid="staged"),
    ])
    request = ConversationRequest(
        include_row_ids=True, repair_alternation=True, exclude_message_uid="staged")
    (earlier,) = store.messages.read_conversation("chat", request)
    assert earlier.content == "again" and earlier.message_uid == "earlier"
    assert earlier.row_id is not None and not earlier.absorbed_message_uids
    assert [m.message_uid for m in store.messages.read_conversation("chat")] == ["earlier", "staged"]


def test_usage_queue_preserves_distinct_turns_on_the_same_route(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SessionId("chat"), "cli"))
    for turn_id, tokens in (("a", 3), ("b", 7)):
        store.usage.queue_usage("chat", UsageDelta(
            tokens=TokenCounts(input_tokens=tokens), api_call_count=1,
            route=BillingRoute(model="example"), source="cli", turn_id=turn_id))
    assert store.usage.flush_usage()
    with closing(sqlite3.connect(read_only_db_uri(store_for(scope_a)), uri=True)) as conn:
        events = conn.execute(
            "SELECT turn_id, input_tokens FROM usage_events WHERE session_id=? ORDER BY turn_id", ("chat",)
        ).fetchall()
    assert events == [("a", 3), ("b", 7)]


def test_usage_rollup_follows_helper_to_owner_and_excludes_independent_branch(backend, scope_a):
    from hermes_state_rollup import read_usage_rollup
    from tests.fixtures.storage_seed import seed_session

    store = backend.open(scope_a)
    seed_session(store, "owner", "cli")
    seed_session(store, "helper", "subagent", parent_session_id="owner", model_config={"_delegate_from": "owner"})
    seed_session(store, "fork", "subagent", parent_session_id="owner", model_config={"_branched_from": "owner"})
    for sid, tokens in (("owner", 3), ("helper", 7), ("fork", 11)):
        store.usage.queue_usage(sid, UsageDelta(
            tokens=TokenCounts(input_tokens=tokens), api_call_count=1,
            route=BillingRoute(model="example"), source="cli", turn_id=sid))
    assert store.usage.flush_usage()
    with closing(sqlite3.connect(read_only_db_uri(store_for(scope_a)), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        start, end = conn.execute("SELECT min(occurred_at), max(occurred_at)+1 FROM usage_events").fetchone()
        for sid, total, turns, chat in (("owner", 10, 2, "owner"), ("helper", 10, 2, "owner"), ("fork", 11, 1, "fork")):
            summary = read_usage_rollup(conn, start=start, end=end, profile="fixture", session_id=sid)
            assert summary["totals"]["input_tokens"] == total
            assert summary["totals"]["turn_count"] == turns
            assert [row["session_id"] for row in summary["top_chats"]] == [chat]
