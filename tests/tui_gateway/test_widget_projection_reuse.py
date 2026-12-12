"""A coherent Inbox cut reuses durable work without hiding relevant changes."""
import pytest

from persistence.sqlite.conversation.mobile import SQLiteMobileReads
from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
from persistence_assembly import open_persistence_reader
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_mobile_widget_snapshot_consistency import inbox_reader as inbox_reader  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tui_gateway import mobile_widget_inbox as inbox


def test_pages_and_unrelated_writes_reuse_one_projection(inbox_reader, monkeypatch):
    path, read, _, _ = inbox_reader
    calls = []
    original = SQLiteSessionRepository.listing_rows

    def listing(db, *args, **kwargs):
        calls.append(1)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(SQLiteSessionRepository, "listing_rows", listing)
    first = read().json()
    original_signature = SQLiteMobileReads.widget_signature

    def no_rebuild(_db):
        pytest.fail("cursor continuation must not read the current database")

    monkeypatch.setattr(SQLiteMobileReads, "widget_signature", no_rebuild)
    with SessionDB(db_path=path) as writer:
        writer.append_message("unrelated", "assistant", "excluded write")
    second = read(first["next_cursor"])
    assert second.status_code == 200
    assert second.json()["revision"] == first["revision"]
    monkeypatch.setattr(SQLiteMobileReads, "widget_signature", original_signature)
    assert read().json()["items"] == first["items"]
    assert len(calls) == 1, "unchanged Inbox pages rebuilt durable projection"
    with SessionDB(db_path=path) as writer:
        writer.connection.execute("UPDATE sessions SET title='Changed' WHERE id='chat-000'")
        writer.connection.commit()
    retained = read(first["next_cursor"])
    assert retained.status_code == 200
    assert retained.json()["revision"] == first["revision"]
    fresh = read().json()
    assert fresh["revision"] != first["revision"]
    assert read(fresh["next_cursor"]).status_code == 200
    assert len(calls) == 2, "one relevant change must rebuild exactly once"
    now = inbox.time.monotonic()
    monkeypatch.setattr(inbox.time, "monotonic", lambda: now + 61)
    assert read(first["next_cursor"]).status_code == 409
    assert read(fresh["next_cursor"]).status_code == 409


def test_cached_attention_is_not_frozen(inbox_reader, monkeypatch):
    _, read, _, _ = inbox_reader
    first = read().json()
    tail = read(first["next_cursor"]).json()["items"]
    monkeypatch.setattr(inbox, "page_attention", lambda rows, home: {
        "chat-104": {"kind": "approval", "count": 1, "revision": "new-request"}})
    retained = read(first["next_cursor"])
    assert retained.status_code == 200
    assert retained.json()["revision"] == first["revision"]
    assert retained.json()["items"] == tail
    fresh = read().json()
    assert fresh["revision"] != first["revision"]
    assert any(item["attention"] for item in fresh["items"])


@pytest.mark.parametrize("change", ["rewrite", "delete_reply"])
def test_cached_reply_refreshes_on_in_place_transcript_changes(inbox_reader, change):
    path, read, _, _ = inbox_reader
    first = read().json()
    tail = read(first["next_cursor"]).json()["items"]
    with SessionDB(db_path=path) as writer:
        if change == "rewrite":
            writer.connection.execute("UPDATE messages SET timestamp=9000 WHERE session_id='chat-000'")
        else:
            writer.connection.execute("DELETE FROM messages WHERE session_id='chat-000'")
        writer.connection.commit()
    retained = read(first["next_cursor"])
    assert retained.status_code == 200
    assert retained.json()["revision"] == first["revision"]
    assert retained.json()["items"] == tail
    assert read().json()["revision"] != first["revision"]


def test_subagent_activity_does_not_rebuild_parent_inbox(inbox_reader, monkeypatch):
    path, read, _, _ = inbox_reader
    with SessionDB(db_path=path) as writer:
        writer.create_session("child", "tool", parent_session_id="chat-104")
        writer.connection.execute("UPDATE sessions SET model_config=? WHERE id='child'",
                             ('{"_delegate_from":"chat-104"}',))
        writer.connection.commit()
    calls = []
    original = SQLiteSessionRepository.listing_rows

    def listing(db, *args, **kwargs):
        calls.append(1)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(SQLiteSessionRepository, "listing_rows", listing)
    first = read().json()
    with SessionDB(db_path=path) as writer:
        writer.append_message("child", "assistant", "child activity")
    assert read().json()["items"] == first["items"]
    assert len(calls) == 1


def test_reply_markers_match_shared_projection_through_compression(inbox_reader):
    from tui_gateway.inbox_summaries import page_replies

    path, read, _, _ = inbox_reader
    with SessionDB(db_path=path) as writer:
        writer.end_session("chat-104", end_reason="compression")
        writer.create_session("tip", "desktop", parent_session_id="chat-104")
        writer.append_message("tip", "assistant", "eligible reply", timestamp=9000.123456789)
        writer.append_message("tip", "assistant", "tool request", finish_reason="tool_calls")
        writer.connection.execute("UPDATE messages SET active=0,compacted=1 WHERE session_id='chat-104'")
        writer.connection.execute("UPDATE sessions SET last_read_at=0 WHERE id IN ('tip','chat-104')")
        writer.connection.commit()
    with SessionDB(db_path=path, read_only=True) as db:
        rows = db.list_sessions_rich(limit=-1, compact_rows=True, order_by_last_active=True, include_pinned=False)
    with open_persistence_reader(path) as reader:
        expected = {row.get('_lineage_root_id') or row['id']: {
            k: v for k, v in reply.items() if k != 'preview'}
            for row in rows if (reply := page_replies(reader, [row]).get(row['id']))}
    first = read().json()
    second = read(first['next_cursor']).json()
    actual = {item['session_id']: item['reply'] for item in first['items'] + second['items'] if item['reply']}
    assert actual == expected
