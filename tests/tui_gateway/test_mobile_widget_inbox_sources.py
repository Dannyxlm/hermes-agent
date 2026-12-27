"""The widget Inbox carries only sources the app can show there, and nothing else moves its version."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tests.tui_gateway.test_mobile_widget_inbox import register
from tui_gateway import mobile_widget_inbox

ELIGIBLE = ["cli", "codex", "desktop", "gateway", "gui", "local", "tui", "webui", "mobile"]
EXCLUDED = ["cron", "tool", "subagent", "kanban", "oneshot", "acp", "telegram", "photon", "api_server", "imessage", "brand-new"]


@pytest.fixture
def inbox(push_service, mobile_home, peer, monkeypatch):
    from hermes_cli import web_server

    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    path = mobile_home / "profiles" / "ops" / "state.db"
    params, _ = register(peer)
    client = TestClient(web_server.app)
    auth = {"Authorization": "Bearer " + params["read_token"]}

    def get(headers=None, **query):
        return client.get("/api/mobile/widgets/snapshot", params={"inbox": "1", **query}, headers={**auth, **(headers or {})})

    def chat(sid, source, *, at, **kwargs):
        with SessionDB(db_path=path) as db:
            db.create_session(sid, source, **kwargs)
            db.append_message(sid, "assistant", f"reply in {sid}", timestamp=at)

    def ids(**query):
        return [item["session_id"] for item in get(**query).json()["items"]]

    return SimpleNamespace(path=path, get=get, chat=chat, ids=ids)


def test_exactly_the_apps_inbox_sources_are_listed(inbox):
    for n, source in enumerate(ELIGIBLE + EXCLUDED):
        inbox.chat(f"from-{source}", source, at=100 + n)
    listed = {sid for sid in inbox.ids() if sid.startswith("from-")}
    assert listed == {f"from-{source}" for source in ELIGIBLE}


def test_source_spelling_is_normalized_and_a_missing_source_is_not_listed(inbox):
    for sid, source in (("padded", "  GUI\n"), ("upper", "Desktop"), ("blank", "   ")):
        inbox.chat(sid, source, at=100)
    listed = inbox.ids()
    assert {"padded", "upper"} <= set(listed)
    assert "blank" not in listed


def test_excluded_chats_take_no_page_slots_and_are_never_read_for_attention(inbox, monkeypatch):
    # Every cron run is newer than every chat, so filtering a finished page would return an empty one.
    for n in range(101):
        inbox.chat(f"chat-{n:03}", "desktop", at=100 + n)
    for n in range(120):
        inbox.chat(f"cron-{n:03}", "cron", at=10_000 + n)
    seen = []
    original = mobile_widget_inbox.page_attention

    def page_attention(rows, home):
        seen.extend(row["source"] for row in rows)
        return original(rows, home)

    monkeypatch.setattr(mobile_widget_inbox, "page_attention", page_attention)
    first = inbox.get().json()
    assert len(first["items"]) == 100
    assert not any(item["session_id"].startswith("cron-") for item in first["items"])
    second = inbox.get(cursor=first["next_cursor"]).json()
    listed = [item["session_id"] for item in first["items"] + second["items"]]
    assert len(listed) == len(set(listed)) and second["next_cursor"] is None
    assert {f"chat-{n:03}" for n in range(101)} <= set(listed)
    assert "cron" not in seen
    whole = inbox.get(page_size="500").json()
    assert [item["session_id"] for item in whole["items"]] == listed and whole["next_cursor"] is None


@pytest.mark.parametrize("page_size", [None, "500"])
def test_background_runs_keep_the_etag_so_the_phone_gets_304(inbox, page_size):
    query = {"page_size": page_size} if page_size else {}
    inbox.chat("mine", "mobile", at=100)
    inbox.chat("nightly", "cron", at=200)
    first = inbox.get(**query)
    assert first.status_code == 200
    # New runs, new replies in old runs, renames and delegated children: none is Inbox evidence.
    inbox.chat("nightly-2", "cron", at=300)
    inbox.chat("helper", "subagent", at=301, parent_session_id="mine")
    with SessionDB(db_path=inbox.path) as db:
        db.append_message("nightly", "assistant", "another run", timestamp=302)
        db.connection.execute("UPDATE sessions SET title='Renamed run', last_read_at=5 WHERE id='nightly'")
        db.connection.commit()
    unchanged = inbox.get(headers={"If-None-Match": first.headers["etag"]}, **query)
    assert unchanged.status_code == 304
    assert unchanged.headers["etag"] == first.headers["etag"]
    assert inbox.get(**query).json()["revision"] == first.json()["revision"]
    if page_size is None:
        page = first.json()
        epoch = page["inbox_summary_scope"]["pending_epoch"]
        assert inbox.get(if_revision=page["revision"], if_epoch=epoch).status_code == 304

    inbox.chat("mine-2", "mobile", at=400)
    changed = inbox.get(headers={"If-None-Match": first.headers["etag"]}, **query)
    assert changed.status_code == 200
    assert "mine-2" in {item["session_id"] for item in changed.json()["items"]}


def test_a_cron_write_between_pages_does_not_restart_paging(inbox):
    for n in range(101):
        inbox.chat(f"chat-{n:03}", "desktop", at=100 + n)
    first = inbox.get().json()
    inbox.chat("nightly", "cron", at=10_000)
    # Another process (the :9121 to :9120 handoff) holds no retained cut and must recompute the same one.
    mobile_widget_inbox._CUTS.clear()
    mobile_widget_inbox._PROJECTIONS.clear()
    second = inbox.get(cursor=first["next_cursor"])
    assert second.status_code == 200
    assert second.json()["revision"] == first["revision"]


def test_a_compressed_chat_keeps_its_root_identity_and_latest_reply(inbox):
    inbox.chat("root-chat", "gui", at=100)
    with SessionDB(db_path=inbox.path) as db:
        db.end_session("root-chat", end_reason="compression")
    inbox.chat("tip", "gui", at=9000, parent_session_id="root-chat")
    items = {item["session_id"]: item for item in inbox.get().json()["items"]}
    assert "tip" not in items
    assert items["root-chat"]["reply"]["at"] == 9000


def test_widget_limits_durable_work_to_inbox_lineages(inbox, monkeypatch):
    from persistence.sqlite.conversation import mobile
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository

    inbox.chat("scheduled", "cron", at=1)
    inbox.chat("visible", "\u2003GUI\t", at=2)
    with SessionDB(db_path=inbox.path) as db:
        db.end_session("visible", end_reason="compression")
    inbox.chat("continuation", "cron", at=3, parent_session_id="visible")
    fetched = []
    listed = []
    stats = mobile._fetch_message_stats_for_sessions
    listing = SQLiteSessionRepository.listing_rows

    def record_stats(holder, ids):
        fetched.extend(ids)
        return stats(holder, ids)

    def record_listing(*args, **kwargs):
        rows = listing(*args, **kwargs)
        listed.extend(row["id"] for row in rows)
        return rows

    monkeypatch.setattr(mobile, "_fetch_message_stats_for_sessions", record_stats)
    monkeypatch.setattr(SQLiteSessionRepository, "listing_rows", record_listing)
    first = inbox.get()
    item = next(i for i in first.json()["items"] if i["session_id"] == "visible")
    assert item["reply"]["at"] == 3
    assert {"visible", "continuation"} <= set(fetched)
    assert "scheduled" not in fetched and "scheduled" not in listed
    inbox.chat("new-scheduled", "cron", at=4)
    assert inbox.get(headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    assert "new-scheduled" not in fetched


def test_raw_reply_visibility_change_invalidates_widget(inbox):
    inbox.chat("visible", "desktop", at=1)
    with SessionDB(db_path=inbox.path) as db:
        db.append_message("visible", "assistant", "later", timestamp=2)
    first = inbox.get()
    with SessionDB(db_path=inbox.path) as db:
        db.connection.execute(
            "UPDATE messages SET finish_reason='tool_calls' WHERE session_id='visible' AND timestamp=2"
        )
        db.connection.commit()
    changed = inbox.get(headers={"If-None-Match": first.headers["etag"]})
    assert changed.status_code == 200
    item = next(i for i in changed.json()["items"] if i["session_id"] == "visible")
    assert item["reply"]["at"] == 1


def test_widget_reset_receipt_changes_membership_without_a_parent_edge(inbox):
    import json

    inbox.chat("old", "api_server", at=1)
    with SessionDB(db_path=inbox.path) as db:
        db.end_session("old", end_reason="session_reset")
        db.create_session("head", "local")
    first = inbox.get()
    assert next(i for i in first.json()["items"] if i["session_id"] == "head")["reply"] is None
    with SessionDB(db_path=inbox.path) as db:
        db.connection.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            ("gateway.local_policy.v1:old", json.dumps({"session_id": "old", "lineage": ["old", "head"]})),
        )
        db.connection.commit()
    second = inbox.get(headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 200
    assert next(i for i in second.json()["items"] if i["session_id"] == "head")["reply"]["at"] == 1


def test_widget_reset_receipt_includes_delegate_or_archived_segment_without_parent_edge(inbox):
    """P2-1: receipt lineage segments marked delegate/archived must still invalidate the signature."""
    import json

    with SessionDB(db_path=inbox.path) as db:
        db.create_session("seg-a", "local")
        db.end_session("seg-a", end_reason="session_reset")
        db.create_session("seg-b", "local", model_config={"_delegate_from": "other"})
        db.append_message("seg-b", "assistant", "delegate segment reply", timestamp=5)
        db.end_session("seg-b", end_reason="session_reset")
        db.connection.execute("UPDATE sessions SET archived=1 WHERE id='seg-b'")
        db.create_session("head", "local")
        db.connection.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            ("gateway.local_policy.v1:seg-a", json.dumps({"session_id": "seg-a", "lineage": ["seg-a", "seg-b", "head"]})),
        )
        db.connection.commit()
    first = inbox.get()
    assert first.status_code == 200
    assert next(i for i in first.json()["items"] if i["session_id"] == "head")["reply"]["at"] == 5
    with SessionDB(db_path=inbox.path) as db:
        db.append_message("seg-b", "assistant", "newer reply on delegate segment", timestamp=9)
        db.connection.commit()
    second = inbox.get(headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 200
    assert next(i for i in second.json()["items"] if i["session_id"] == "head")["reply"]["at"] == 9


def test_widget_inbox_returns_empty_when_only_ineligible_sources_exist(inbox):
    """Guard the empty-sources short-circuit so no ineligible sessions leak into widget snapshots."""
    with SessionDB(db_path=inbox.path) as db:
        db.connection.execute("DELETE FROM sessions")
        db.connection.commit()
    inbox.chat("cron-only", "cron", at=1)
    inbox.chat("tool-only", "tool", at=2)
    resp = inbox.get()
    assert resp.status_code == 200
    assert resp.json()["items"] == []


@pytest.mark.parametrize("mutation", ["unarchive", "unsettle", "source_change"])
def test_widget_signature_invalidates_on_unarchive_unsettle_and_source_change(inbox, mutation):
    inbox.chat("chat-1", "local", at=1)
    with SessionDB(db_path=inbox.path) as db:
        if mutation == "unarchive":
            db.connection.execute("UPDATE sessions SET archived=1 WHERE id='chat-1'")
        elif mutation == "unsettle":
            db.connection.execute("UPDATE sessions SET settled=1 WHERE id='chat-1'")
        elif mutation == "source_change":
            db.connection.execute("UPDATE sessions SET source='cron' WHERE id='chat-1'")
        db.connection.commit()
    before = inbox.get()
    assert before.status_code == 200
    assert "chat-1" not in {i["session_id"] for i in before.json()["items"]}

    with SessionDB(db_path=inbox.path) as db:
        if mutation == "unarchive":
            db.connection.execute("UPDATE sessions SET archived=0 WHERE id='chat-1'")
        elif mutation == "unsettle":
            db.connection.execute("UPDATE sessions SET settled=0 WHERE id='chat-1'")
        elif mutation == "source_change":
            db.connection.execute("UPDATE sessions SET source='local' WHERE id='chat-1'")
        db.connection.commit()
    after = inbox.get(headers={"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert "chat-1" in {i["session_id"] for i in after.json()["items"]}
