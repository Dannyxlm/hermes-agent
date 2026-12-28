"""The gateway and read plane must be interchangeable between any two list reads."""

import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from hermes_cli.web_routers import sessions
from hermes_cli.web_server_read_plane import create_read_plane_app
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_inbox_summaries import inbox as inbox, mobile_home as mobile_home, request  # noqa: PLC0414 - imported pytest fixtures
from tests.tui_gateway.test_session_change_cursor import PHONE_EXCLUDES
from tui_gateway import inbox_summaries as summaries
from tui_gateway import server, server_requests, session_change_cursor as changes


@pytest.fixture
def plane(inbox, mobile_home, monkeypatch):
    changes.reset_for_tests()
    monkeypatch.setattr(server, "_sessions_db_sig_cache", {})
    credential = secrets.token_urlsafe(32)
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", credential)
    app = create_read_plane_app(webapp_home=mobile_home)
    summaries.start_widget_attention_publisher(mobile_home, interval=60)
    try:
        with TestClient(app, base_url="http://127.0.0.1",
                        headers={"X-Hermes-Session-Token": credential}) as client:
            yield client
    finally:
        summaries.stop_widget_attention_publisher()
        changes.reset_for_tests()


@pytest.fixture
def writer(mobile_home):
    path = mobile_home / "profiles" / "ops" / "state.db"
    with closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as conn:
        yield conn


def get(client, cursor=None, **kwargs):
    query = {"change_cursor": 1} if cursor is None else {"changed_since": cursor}
    return client.get("/api/sessions", params={
        "profile": "ops", "exclude_sources": PHONE_EXCLUDES, **query, **kwargs})


def parity(inbox, plane, cursor=None, **kwargs):
    primary, replica = (get(client, cursor, **kwargs) for client in (inbox, plane))
    assert primary.status_code == replica.status_code == 200, (primary.text, replica.text)
    body = primary.json()
    assert body == replica.json()
    if not body.get("repair"):
        assert body["change_cursor"].startswith("sc2.")
        assert body["inbox_summary_scope"] == {
            "profile": kwargs.get("profile", "ops"), "pending_scope": "process",
            "pending_complete": True, "pending_epoch": server_requests.boot_id(), "replies_complete": True}
    return body


def test_interchangeable_lists_and_deltas(inbox, plane, writer, monkeypatch):
    first = parity(inbox, plane)
    writer.execute("INSERT INTO sessions(id, source, started_at, title) VALUES ('chat','desktop',10,'Chat')")
    created = parity(inbox, plane, first["change_cursor"])
    assert [s["id"] for s in created["sessions"]] == ["chat"]
    writer.execute("UPDATE sessions SET archived=1 WHERE id='chat'")
    archived = parity(inbox, plane, created["change_cursor"])
    assert archived["tombstones"] == ["chat"]
    writer.execute("DELETE FROM sessions WHERE id='chat'")
    assert parity(inbox, plane, archived["change_cursor"])["repair"]
    full = parity(inbox, plane)
    assert "chat" not in {row["id"] for row in full["sessions"]}

    approval = request("ops", "approval")
    server_requests._attention_changed(approval)
    opened = parity(inbox, plane, full["change_cursor"])
    assert opened["sessions"][0]["attention"]["kind"] == "approval"
    with monkeypatch.context() as patch:
        def no_ram(*args, **kwargs):
            pytest.fail("the read plane cannot use gateway RAM")
        patch.setenv("HERMES_READ_PLANE_ONLY", "1")
        patch.delitem(sys.modules, "tui_gateway.server")
        patch.setattr(summaries, "summary_scope", no_ram)
        patch.setattr(summaries, "page_attention", no_ram)
        assert get(plane, full["change_cursor"]).json() == opened
    assert server_requests.cancel("ops") == 1
    # One delta must include both the attention clear and an unrelated SQL change.
    writer.execute("INSERT INTO sessions(id, source, started_at, title) VALUES ('mixed','desktop',11,'Mixed')")
    cleared = parity(inbox, plane, opened["change_cursor"])
    assert {s["id"]: s.get("attention") for s in cleared["sessions"]} == {"same": None, "mixed": None}
    writer.execute("UPDATE sessions SET end_reason='compression', ended_at=20 WHERE id='same'")
    writer.execute("INSERT INTO sessions(id,source,parent_session_id,started_at) VALUES ('tip','desktop','same',21)")
    compressed = parity(inbox, plane, cleared["change_cursor"])
    assert [s["id"] for s in compressed["sessions"]] == ["tip"]
    assert compressed["tombstones"] == ["same"]
    writer.execute("DELETE FROM sessions WHERE id='tip'")
    assert parity(inbox, plane, compressed["change_cursor"])["repair"]
    assert "same" in {s["id"] for s in parity(inbox, plane)["sessions"]}


def _turn(reply):
    return [{"role": "user", "content": "Question"}, {"role": "assistant", "content": reply}]


def _edit_in_place(db):
    db._write_sql("UPDATE messages SET content='New reply' WHERE session_id='same' AND role='assistant'", ())


@pytest.mark.parametrize("rewrite", [
    lambda db: db.replace_messages("same", _turn("New reply")),
    lambda db: db.replace_messages("same", _turn("New reply"), archive_dropped=True),
    lambda db: db.archive_and_compact("same", _turn("New reply")),
    _edit_in_place,
], ids=["replace", "archive-dropped", "compact", "in-place"])
def test_same_length_rewrite_reaches_a_delta_read(inbox, plane, mobile_home, rewrite):
    """A rewrite that keeps the message count still changes the reply the phone shows."""
    path = mobile_home / "profiles" / "ops" / "state.db"
    with SessionDB(db_path=path) as db:
        db.replace_messages("same", _turn("Old reply"))
        before = parity(inbox, plane)
        old = next(row for row in before["sessions"] if row["id"] == "same")
        assert old["last_assistant_reply"]["preview"] == "Old reply"
        rewrite(db)

    delta = parity(inbox, plane, before["change_cursor"])

    assert not delta["repair"]
    assert [row["last_assistant_reply"]["preview"] for row in delta["sessions"]] == ["New reply"]
    assert delta["sessions"][0]["message_count"] == old["message_count"]
    assert parity(inbox, plane, delta["change_cursor"])["sessions"] == []


def test_sidecar_and_journal_are_required(plane, mobile_home, writer):
    path = summaries.widget_attention_sidecar_path(mobile_home)
    valid = json.loads(path.read_text())
    path.unlink()
    assert get(plane).status_code == 503
    assert plane.get("/api/sessions").status_code == 503
    for data in ("{", json.dumps({**valid, "published_at": time.time() - 16}),
                 json.dumps({**valid, "by_home": {"bad": {"id": {}}}}),
                 json.dumps({**valid, "recent_changed": []})):
        path.write_text(data)
        assert get(plane).status_code == 503
    path.write_text(json.dumps(valid))
    assert get(plane).status_code == 200
    writer.execute("DROP TRIGGER session_projection_delete")
    assert get(plane).status_code == 503


def test_one_sqlite_snapshot_and_post_read_publication_check(plane, writer, monkeypatch):
    original = sessions._listing_rows
    def race(*args, **kwargs):
        writer.execute("UPDATE sessions SET title='Racing' WHERE id='same'")
        return original(*args, **kwargs)
    monkeypatch.setattr(sessions, "_listing_rows", race)
    first = get(plane).json()
    assert next(s for s in first["sessions"] if s["id"] == "same")["title"] == "Ordinary"
    assert get(plane, first["change_cursor"]).json()["sessions"][0]["title"] == "Racing"

    def publish(*args, **kwargs):
        rows = original(*args, **kwargs)
        server_requests._attention_changed(request("ops", "approval"))
        return rows
    monkeypatch.setattr(sessions, "_listing_rows", publish)
    assert get(plane).status_code == 503


def test_cursor_repair_and_source_limit(inbox, plane, writer, mobile_home, monkeypatch):
    cursor = parity(inbox, plane)["change_cursor"]
    assert parity(inbox, plane, "sc1.old.tag.1")["repair"]
    assert parity(inbox, plane, cursor, profile="default")["repair"]
    assert parity(inbox, plane, cursor, archived="include")["repair"]
    writer.executemany("INSERT INTO sessions(id,source,started_at) VALUES (?,'kanban',1)",
                       [(f"worker-{i}",) for i in range(205)])
    writer.execute("UPDATE sessions SET title='Visible' WHERE id='same'")
    assert [s["id"] for s in parity(inbox, plane, cursor)["sessions"]] == ["same"]
    writer.execute("DELETE FROM session_projection_changes WHERE seq <= ?", (int(cursor.split(".")[3])+1,))
    assert parity(inbox, plane, cursor)["repair"]
    cursor = parity(inbox, plane)["change_cursor"]
    monkeypatch.setattr(server_requests, "_BOOT_ID", "different")
    summaries.publish_widget_attention_sidecar(mobile_home)
    assert parity(inbox, plane, cursor)["repair"]


def test_offline_attention_window_is_per_home(inbox, plane, mobile_home, monkeypatch):
    ops = str((mobile_home / "profiles" / "ops").resolve())
    cursor = parity(inbox, plane)["change_cursor"]
    other = parity(inbox, plane, profile="default")["change_cursor"]
    monkeypatch.setattr(summaries, "collect_attention_by_home", lambda: {
        ops: {str(i): {"kind": "input", "count": 1, "revision": str(i)} for i in range(513)}})
    summaries.publish_widget_attention_sidecar(mobile_home)
    data = summaries.read_widget_attention_sidecar(mobile_home)
    assert len(data["recent_changed"][ops]) == 512
    assert data["oldest_covered_seq"][ops] > int(cursor.split(".")[-1])
    monkeypatch.setattr(changes, "MAX_DELTA_IDS", 600)
    assert parity(inbox, plane, cursor)["repair"]
    assert parity(inbox, plane, other, profile="default")["sessions"] == []


def test_ordered_publication_failure_recovery_and_shutdown(inbox, plane, mobile_home, monkeypatch):
    from tui_gateway import change_watcher

    path = summaries.widget_attention_sidecar_path(mobile_home)
    ops = mobile_home / "profiles" / "ops"
    changes.refresh(ops / "state.db")
    changes.subscribe(object(), True)
    changes.pump(lambda *_: None, now=0)
    initial = parity(inbox, plane)["change_cursor"]
    before = changes.current_cursor(ops / "state.db")
    events = []
    replace = os.replace

    def rename(src, dst):
        if dst == path:
            events.append(("replace", changes.current_cursor(ops / "state.db")))
        return replace(src, dst)

    def wake():
        events.append(("wake", path.is_file(), changes.current_cursor(ops / "state.db")))

    monkeypatch.setattr(os, "replace", rename)
    monkeypatch.setattr(change_watcher, "wake_change_watcher", wake)
    server_requests._attention_changed(request("ops", "approval"))
    after = changes.current_cursor(ops / "state.db")
    assert after != before
    assert events == [("replace", before), ("wake", True, after)]
    opened = parity(inbox, plane, initial)["change_cursor"]
    assert changes.pump(lambda *_: None, now=1) == 1
    events.clear()

    def fail_replace(src, dst):
        if dst == path:
            raise OSError("simulated publication failure")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        assert server_requests.cancel("ops") == 1
        assert events == [("wake", False, after)]
        frames = []
        changes.pump(lambda _clients, frame: frames.append(frame), now=2)
        assert [frame["changed"] for frame in frames] == [["same"]]
        assert get(plane, opened).status_code == 503
        assert get(inbox, opened).json()["repair"]
        live = get(inbox).json()
        assert live["change_cursor"] is None
        assert all("attention" not in row for row in live["sessions"])
    summaries.publish_widget_attention_sidecar(mobile_home)
    recovered = parity(inbox, plane, opened)
    assert int(recovered["change_cursor"].split(".")[-1]) == int(opened.split(".")[-1]) + 1
    assert [row["id"] for row in recovered["sessions"]] == ["same"]
    summaries.stop_widget_attention_publisher()
    assert not path.exists()


@pytest.mark.parametrize("disappear", ["cancel", "finalized", "evicted"])
def test_compute_mirror_and_heartbeat_wake_only_own_home(inbox, plane, mobile_home, monkeypatch, disappear):
    from tui_gateway import change_watcher
    monkeypatch.setattr(change_watcher, "wake_change_watcher", lambda: None)
    monkeypatch.setattr(server, "write_json", lambda _: True)
    changes.subscribe(object(), True)
    changes.pump(lambda *_: None, now=0)
    first = parity(inbox, plane)["change_cursor"]
    other = parity(inbox, plane, profile="default")["change_cursor"]
    relay = server._relay_compute_host_rpc
    relay({
        "id": "compute-1", "method": "approval", "params": {"session_id": "ops", "command": "ls"}})
    opened = parity(inbox, plane, first)
    assert opened["sessions"][0]["attention"]["kind"] == "approval"
    assert parity(inbox, plane, other, profile="default")["sessions"] == []
    assert changes.pump(lambda *_: None, now=1) == 1
    if disappear == "cancel":
        relay({
            "method": "event", "params": {"type": "request.cancel", "session_id": "ops",
                                           "payload": {"id": "compute-1"}}})
    else:
        if disappear == "evicted":
            server._sessions.pop("ops")
        else:
            server._sessions["ops"]["_finalized"] = True
        assert summaries._PUBLISHER is not None
        summaries._PUBLISHER._publish_safe()
    frames = []
    changes.pump(lambda _clients, frame: frames.append(frame), now=2)
    assert [(frame["profile"], frame["changed"]) for frame in frames] == [("ops", ["same"])]
    closed = parity(inbox, plane, opened["change_cursor"])
    assert [(row["id"], row.get("attention")) for row in closed["sessions"]] == [("same", None)]
    summaries.publish_widget_attention_sidecar(mobile_home)
    assert changes.pump(lambda *_: None, now=3) == 0
    assert parity(inbox, plane)["change_cursor"] == closed["change_cursor"]


def test_ws_checkpoint_can_seed_http_discovery(inbox, plane, writer, mobile_home):
    path = mobile_home / "profiles" / "ops" / "state.db"
    changes.subscribe(object(), True)
    assert changes.refresh(path)
    writer.execute("UPDATE sessions SET title='First' WHERE id='same'")
    assert changes.refresh(path)
    frames = []
    changes.pump(lambda _clients, frame: frames.append(frame))
    cursor = frames[0]["cursor"]
    assert cursor.startswith("sc2.")
    writer.execute("UPDATE sessions SET title='Second' WHERE id='same'")
    delivered = parity(inbox, plane, cursor, archived="include", order="recent")
    assert [row["title"] for row in delivered["sessions"]] == ["Second"]
