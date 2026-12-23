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
