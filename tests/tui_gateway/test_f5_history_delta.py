"""Ava 3.23 F5 bounded history suffix tests against real SQLite stores, REST routes, and WS/JSON-RPC dispatch."""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import time
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hermes_cli import projects_db, sqlite_safe_read
from hermes_cli.web_routers import session_delta
from hermes_cli.web_routers import sessions as sessions_router
from hermes_cli.web_routers.session_delta import MAX_DELTA_BYTES, MAX_DELTA_ROWS
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import owner_forward, server
from tui_gateway.contracts.canonical_sessions import CanonicalResumeParams
from tui_gateway.transport import bind_transport, reset_transport

_CURSOR_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_IMG_URI = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class _PhonePeer:
    client = "phone"
    closed = False

    def __init__(self) -> None:
        self.frames: list[dict] = []

    def write(self, frame: dict) -> bool:
        self.frames.append(frame)
        return True

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def f5_env(tmp_path, monkeypatch):
    """Isolated temp profile + second named profile (`ops`) with real SQLite stores, FastAPI app, and RPC harness."""
    home = tmp_path / ".hermes"
    ops_home = home / "profiles" / "ops"
    home.mkdir(parents=True)
    ops_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_cli.profiles._get_wrapper_dir", lambda: tmp_path / "wrappers")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(sessions_router, "_LIST_TOTALS", {})

    # Seed default profile and ops profile with real sessions.
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="chat-1", source="desktop"))
        store.sessions.create(NewSession(session_id="chat-2", source="desktop"))
        store.sessions.create(NewSession(session_id="empty-chat", source="desktop"))
        store.messages.append("chat-1", NewMessage(role="user", content="first question"))
        store.messages.append(
            "chat-1",
            NewMessage(
                role="assistant",
                content=[{"type": "text", "text": "first answer"}, {"type": "image_url", "image_url": {"url": _IMG_URI}}],
                reasoning="thought-1",
                reasoning_content="thought-1",
                reasoning_details=[{"type": "reasoning.text", "text": "thought-1"}],
                finish_reason="stop",
                token_count=12,
            ),
        )
        store.messages.append("chat-2", NewMessage(role="user", content="other session"))
        store.messages.append("chat-2", NewMessage(role="assistant", content="other reply"))

    with open_persistence(profile_scope(home=ops_home)) as store:
        store.sessions.create(NewSession(session_id="chat-1", source="desktop"))
        store.messages.append("chat-1", NewMessage(role="user", content="ops question"))
        store.messages.append("chat-1", NewMessage(role="assistant", content="ops answer"))

    launch_store = open_persistence(profile_scope(home=home), eager=True)
    monkeypatch.setattr(server, "_get_db", lambda: launch_store)
    monkeypatch.setattr(server, "_db", launch_store)

    def _fast_hydration(sid, key, db, *, close_db=False, tip_only=False, model_history_only=False, persistence=None):
        if close_db and db is not None:
            db.close()
        server._release_persistence(persistence)
        server._sessions[sid]["resume_hydrating"] = False
        server._sessions[sid]["resume_history_ready"].set()

    monkeypatch.setattr(server, "_schedule_resume_hydration", _fast_hydration)
    monkeypatch.setattr(server, "_schedule_tip_resume_hydration", _fast_hydration)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)

    app = FastAPI()
    app.include_router(sessions_router.manage_router)
    peer = _PhonePeer()
    token = bind_transport(peer)
    try:
        with TestClient(app) as client:
            yield home, ops_home, client, peer
    finally:
        reset_transport(token)
        launch_store.close()


def _rpc(method: str, **params) -> dict:
    return server.handle_request({"id": "f5-req", "method": method, "params": params})


def _phone_url(sid: str, extra: str = "") -> str:
    base = f"/api/sessions/{sid}/messages?limit=100&order=latest&include_compacted=true&display_only=true&inline_images=false"
    return f"{base}&{extra}" if extra else base


def _resume_ops(**extra):
    response = _rpc(
        "session.resume", session_id="chat-1", profile="ops", defer_history=True,
        omit_messages=True, inline_images=False, close_on_disconnect=False, **extra,
    )
    assert "result" in response, response.get("error")
    return response["result"]


def test_same_folder_cold_and_repeat_resume_keep_profile_project(f5_env, tmp_path):
    launch, ops, _, _peer = f5_env
    directory = tmp_path / "work"
    directory.mkdir()
    try:
        for home, title in ((launch, "First"), (ops, "Other")):
            root, profile = projects_db.shared_projects_root(home)
            with projects_db.connect_closing(root / "projects.db") as db:
                projects_db.create_project(db, name=title, folders=[str(directory)], profile=profile)
        with closing(sqlite3.connect(ops / "state.db")) as conn, conn:
            conn.execute("UPDATE sessions SET cwd = ? WHERE id = 'chat-1'", (str(directory),))
        cold, warm = _resume_ops(), _resume_ops()
        assert cold["session_id"] == warm["session_id"]
        assert cold["info"]["cwd"] == warm["info"]["cwd"] == str(directory)
        assert [r["info"]["project"]["name"] for r in (cold, warm)] == ["Other", "Other"]
        runtime = server._sessions[cold["session_id"]]
        assert server._cwd_info(runtime, str(directory))["project"]["name"] == "Other"
        assert server._session_info(None, runtime)["project"]["name"] == "Other"
        assert server._project_info_for_cwd(str(directory))["name"] == "First"
    finally:
        sqlite_safe_read.close_data_version_probes_under(tmp_path)


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("barrier", ["clear", "unknown", "after_info"])
def test_f5_verify_receipt_only_once_and_no_post_resume_writer(f5_env, monkeypatch, warm, barrier):
    _launch, ops, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "profile=ops&return_cursor=true")).json()
    if warm:
        _resume_ops()

    def insert_barrier():
        with closing(sqlite3.connect(ops / "state.db")) as conn, conn:
            conn.execute(
                "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
                "lineage_json, payload_json, payload_digest, intent, status, owner_epoch, generation) "
                "VALUES ('adm-a', 'req-a', 'p', 'chat-1', '[]', '{}', 'd', 'queue', 'unknown', 1, 1)"
            )

    if barrier == "unknown":
        insert_barrier()
    attempted, writers = [], []
    original = sqlite3.connect
    apply = session_delta.apply_rpc_resume_delta

    def discover(home):
        attempted.append(home)
        raise OSError("offline owner")

    def record(path, *args, **kwargs):
        if str(path) == str(ops / "state.db"):
            writers.append(1)
        return original(path, *args, **kwargs)

    def measure(*args, **kwargs):
        if barrier == "after_info":
            insert_barrier()
        with monkeypatch.context() as probe:
            probe.setattr(sqlite3, "connect", record)
            return apply(*args, **kwargs)

    monkeypatch.setattr(owner_forward, "discover_owner", discover)
    monkeypatch.setattr(session_delta, "apply_rpc_resume_delta", measure)
    result = _resume_ops(have_row_id=base["tip_row_id"], have_cursor=base["history_cursor"])
    assert result["delta_status"] == ("append" if barrier == "clear" else "reset")
    assert result["info"]["blocking_unknown"] == []
    if barrier != "clear":
        assert "delta_rows" not in result
    assert attempted == ([ops.resolve()] if barrier == "unknown" else [])
    assert writers == []


@pytest.mark.parametrize("flag", ["_unsettled_local_queue", "_compute_host_completing", "_forwarded_admissions"])
def test_f5_runtime_ambiguity_with_info_omitted_still_resets(f5_env, flag):
    _launch, _ops, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "profile=ops&return_cursor=true")).json()
    runtime = server._sessions[_resume_ops()["session_id"]]
    if flag == "_forwarded_admissions":
        receipt = {"admission_id": "a", "ref": {"session_id": "chat-1", "profile_id": "ops"},
                   "status": "unknown", "execution_generation": 1, "controls": ["resolve_unknown"]}
        runtime[flag] = {"a": {"observed_only": True, "home": _ops.resolve(), "target": "chat-1", "receipt": receipt}}
    elif flag == "_unsettled_local_queue":
        runtime[flag] = {"input": {"_queue_receipt": {"session_id": "chat-1", "input_id": "input"}}}
    else:
        runtime[flag] = "turn"
    result = _resume_ops(omit_info=True, have_row_id=base["tip_row_id"], have_cursor=base["history_cursor"])
    assert result["delta_status"] == "reset"
    assert "delta_rows" not in result and "history_cursor" not in result


def test_rest_baseline_rpc_append_and_rest_append_cross_compatible_same_tip_and_small_append(f5_env, caplog):
    home, _ops_home, client, _peer = f5_env
    with caplog.at_level(logging.DEBUG):
        base = client.get(_phone_url("chat-1", "return_cursor=true"))
        assert base.status_code == 200
        body = base.json()
        assert "delta_status" not in body
        assert len(body["messages"]) == 2
        tip1 = body["tip_row_id"]
        reply1 = body["reply_row_id"]
        cursor1 = body["history_cursor"]
        assert isinstance(tip1, int) and tip1 > 0
        assert reply1 == tip1
        assert isinstance(cursor1, str) and _CURSOR_RE.fullmatch(cursor1)
        # Mobile display projection stripped storage fields, deduped reasoning, coerced inline image.
        assert "finish_reason" not in body["messages"][-1]
        assert "reasoning_content" not in body["messages"][-1]
        assert "[image]" in body["messages"][-1]["content"]

        # 1. Same-tip empty append via REST and RPC.
        rest_same = client.get(_phone_url("chat-1", f"after_row_id={tip1}&have_cursor={cursor1}"))
        assert rest_same.status_code == 200
        rs = rest_same.json()
        assert rs["delta_status"] == "append"
        assert rs["messages"] == []
        assert rs["tip_row_id"] == tip1
        assert rs["reply_row_id"] == reply1
        assert rs["history_cursor"] == cursor1

        rpc_same = _rpc(
            "session.resume",
            session_id="chat-1",
            defer_history=True,
            omit_messages=True,
            have_row_id=tip1,
            have_cursor=cursor1,
        )
        assert "result" in rpc_same, rpc_same
        res_same = rpc_same["result"]
        assert res_same["delta_status"] == "append"
        assert res_same["delta_rows"] == []
        assert res_same["tip_row_id"] == tip1
        assert res_same["reply_row_id"] == reply1
        assert res_same["history_cursor"] == cursor1

        # 2. Small append: add 2 new rows and prove REST append == RPC append == fresh baseline tail.
        with open_persistence(profile_scope(home=home)) as store:
            u2 = store.messages.append("chat-1", NewMessage(role="user", content="second question"))
            a2 = store.messages.append(
                "chat-1",
                NewMessage(
                    role="assistant",
                    content=[{"type": "text", "text": "second answer"}, {"type": "image_url", "image_url": {"url": _IMG_URI}}],
                    reasoning="thought-2",
                    reasoning_content="thought-2",
                    finish_reason="stop",
                    token_count=25,
                ),
            )
        assert u2 < a2

        rpc_app = _rpc(
            "session.resume",
            session_id="chat-1",
            defer_history=True,
            omit_messages=True,
            have_row_id=tip1,
            have_cursor=cursor1,
        )["result"]
        rest_app = client.get(_phone_url("chat-1", f"after_row_id={tip1}&have_cursor={cursor1}")).json()
        fresh_base = client.get(_phone_url("chat-1", "return_cursor=true")).json()

        assert rpc_app["delta_status"] == "append"
        assert rest_app["delta_status"] == "append"
        assert rpc_app["tip_row_id"] == rest_app["tip_row_id"] == fresh_base["tip_row_id"] == int(a2)
        assert rpc_app["reply_row_id"] == rest_app["reply_row_id"] == fresh_base["reply_row_id"] == int(a2)
        assert rpc_app["history_cursor"] == rest_app["history_cursor"] == fresh_base["history_cursor"]
        assert rpc_app["history_cursor"] != cursor1
        assert len(rpc_app["delta_rows"]) == 2
        assert rpc_app["delta_rows"] == rest_app["messages"] == fresh_base["messages"][-2:]

        # Cursors are never logged by any Hermes server logger (ignore httpx client request log).
        server_logs = "\n".join(
            r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))
        )
        assert cursor1 not in server_logs
        assert rpc_app["history_cursor"] not in server_logs


def test_full_baseline_and_reset_keep_legacy_pagination(f5_env):
    _home, _ops_home, client, _peer = f5_env
    url = "/api/sessions/chat-1/messages?limit=1&order=latest&include_compacted=true&display_only=true&inline_images=false"
    legacy = client.get(url).json()
    assert legacy["pagination"]["has_more"]
    assert legacy["pagination"]["next_cursor"]
    baseline = client.get(url + "&return_cursor=true").json()
    assert baseline["history_cursor"]
    reset = client.get(url + f"&after_row_id={baseline['tip_row_id']}&have_cursor={'0' * 64}").json()
    assert reset["delta_status"] == "reset"
    for page in (baseline, reset):
        assert {key: page[key] for key in legacy} == legacy
    older_reply = client.get(url + f"&before_cursor={legacy['pagination']['next_cursor']}")
    assert older_reply.status_code == 200, older_reply.text
    assert [row["content"] for row in older_reply.json()["messages"]] == ["first question"]


def test_signed_64_bit_row_ids_and_unrelated_writes_preserve_append(f5_env):
    home, _ops_home, client, _peer = f5_env
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'messages'", (2**63 - 10,))
    with open_persistence(profile_scope(home=home)) as store:
        start_id = store.messages.append("chat-1", NewMessage(role="assistant", content="large anchor"))
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    assert base["tip_row_id"] == start_id
    with open_persistence(profile_scope(home=home)) as store:
        unseen_id = store.messages.append("chat-2", NewMessage(role="assistant", content="unrelated"))
        first_new = store.messages.append("chat-1", NewMessage(role="user", content="next question"))
        new_tip = store.messages.append("chat-1", NewMessage(role="assistant", content="next answer"))
    assert start_id < unseen_id < first_new < new_tip
    params = {"have_row_id": base["tip_row_id"], "have_cursor": base["history_cursor"]}
    query = f"after_row_id={params['have_row_id']}&have_cursor={params['have_cursor']}"
    rest = client.get(_phone_url("chat-1", query)).json()
    rpc = _rpc("session.resume", session_id="chat-1", defer_history=True, omit_messages=True, **params)["result"]
    assert rest["delta_status"] == rpc["delta_status"] == "append"
    assert rest["messages"] == rpc["delta_rows"]
    assert [row["id"] for row in rest["messages"]] == [first_new, new_tip]


def test_unhydrated_payload_and_proof_depth_fall_back_to_normal_page(f5_env, monkeypatch):
    from persistence.sqlite.conversation._store import history_delta

    home, _ops_home, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    # Replay-only bytes disappear from the normal display payload but still cost decode time.
    with open_persistence(profile_scope(home=home)) as store:
        newest = store.messages.append("chat-1", NewMessage(
            role="assistant", content="small shown reply", api_content="x" * (2 * 1024 * 1024 + 1),
        ))
    params = {"have_row_id": base["tip_row_id"], "have_cursor": base["history_cursor"]}
    query = f"after_row_id={params['have_row_id']}&have_cursor={params['have_cursor']}"
    rest = client.get(_phone_url("chat-1", query)).json()
    rpc = _rpc("session.resume", session_id="chat-1", defer_history=True, omit_messages=True, **params)["result"]
    assert rest["delta_status"] == rpc["delta_status"] == "reset"
    assert [r["content"] for r in rest["messages"]][-1] == "small shown reply"
    assert "api_content" not in rest["messages"][-1] and "delta_rows" not in rpc
    assert rest["tip_row_id"] == newest
    monkeypatch.setattr(history_delta, "_MAX_PROOF_ROWS", 2)
    fallback = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    assert fallback == client.get(_phone_url("chat-1")).json()


def test_quiet_agent_build_status_allows_only_the_opted_in_resume(f5_env):
    _home, _ops_home, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    common = {"session_id": "chat-1", "profile": "default", "defer_history": True, "omit_messages": True}
    opened = _rpc("session.resume", **common)["result"]
    session = server._sessions[opened["session_id"]]
    session["agent_ready"].clear()
    session["agent_build_started"] = True
    assert _rpc("session.resume", **common)["result"]["status"] == "starting"
    params = dict(common, have_row_id=base["tip_row_id"], have_cursor=base["history_cursor"])
    delta = _rpc("session.resume", **params)["result"]
    assert (delta["status"], delta["delta_status"], delta["delta_rows"]) == ("resuming", "append", [])
    session["active_session_lease"] = {"holder": "remote-gateway"}
    try:
        reset = _rpc("session.resume", **params)["result"]
        assert reset["status"] == "starting" and reset["delta_status"] == "reset"
    finally:
        session["active_session_lease"] = None


def test_rpc_empty_baseline_and_cursorless_322_cache_always_reset(f5_env):
    _home, _ops_home, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip1 = base["tip_row_id"]

    # Empty baseline (have_row_id=0) on populated chat -> reset, metadata only, no delta_rows/cursor.
    rpc_zero = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True, have_row_id=0,
    )["result"]
    assert rpc_zero["delta_status"] == "reset"
    assert rpc_zero["tip_row_id"] == tip1
    assert rpc_zero["reply_row_id"] == tip1
    assert "delta_rows" not in rpc_zero
    assert "history_cursor" not in rpc_zero

    # Empty baseline on truly empty session -> reset, omits tip_row_id/reply_row_id/history_cursor/delta_rows.
    rpc_empty = _rpc(
        "session.resume", session_id="empty-chat", defer_history=True, omit_messages=True, have_row_id=0,
    )["result"]
    assert rpc_empty["delta_status"] == "reset"
    assert "tip_row_id" not in rpc_empty
    assert "reply_row_id" not in rpc_empty
    assert "delta_rows" not in rpc_empty
    assert "history_cursor" not in rpc_empty

    # Cursor-less 3.22 cache: have_row_id > 0 without have_cursor -> reset.
    rpc_nocursor = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True, have_row_id=tip1,
    )["result"]
    assert rpc_nocursor["delta_status"] == "reset"
    assert rpc_nocursor["tip_row_id"] == tip1
    assert "delta_rows" not in rpc_nocursor
    assert "history_cursor" not in rpc_nocursor

    rest_nocursor = client.get(_phone_url("chat-1", f"after_row_id={tip1}")).json()
    assert rest_nocursor["delta_status"] == "reset"
    assert len(rest_nocursor["messages"]) == 2
    assert _CURSOR_RE.fullmatch(rest_nocursor["history_cursor"])


def test_rewind_deactivation_hard_delete_and_inplace_rewrite_reset_both_rest_and_rpc(f5_env):
    home, _ops_home, client, _peer = f5_env

    # A. In-place rewrite (content UPDATE fires messages_transcript_revision_update trigger).
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = base["tip_row_id"], base["history_cursor"]
    first_id = base["messages"][0]["id"]
    with open_persistence(profile_scope(home=home)) as store:
        assert store.messages.set_user_message_content("chat-1", first_id, "edited first question")
    rest_rewritten = client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()
    rpc_rewritten = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip, have_cursor=cursor,
    )["result"]
    assert rest_rewritten["delta_status"] == "reset"
    assert rest_rewritten["messages"][0]["content"] == "edited first question"
    # Content rewrite clears display_order until re-indexed, so read-only reset fails closed without a cursor.
    assert "history_cursor" not in rest_rewritten
    assert rpc_rewritten["delta_status"] == "reset"
    assert "delta_rows" not in rpc_rewritten and "history_cursor" not in rpc_rewritten

    # Re-indexing restores display_order; now verify reaction UPDATE (messages_display_revision_update trigger).
    with open_persistence(profile_scope(home=home)) as store:
        assert store.messages.ensure_display_index("chat-1")
    reindexed = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = reindexed["tip_row_id"], reindexed["history_cursor"]
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.set_reaction("chat-1", tip, "👍", author="user")
    assert client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()["delta_status"] == "reset"
    assert _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip, have_cursor=cursor,
    )["result"]["delta_status"] == "reset"

    # C. Rewind / deactivation (active=0 on an appended row).
    fresh = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = fresh["tip_row_id"], fresh["history_cursor"]
    with open_persistence(profile_scope(home=home)) as store:
        extra = store.messages.append("chat-1", NewMessage(role="user", content="to rewind"))
        assert store.messages.deactivate_message("chat-1", extra)
    assert client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()["delta_status"] == "reset"
    assert _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip, have_cursor=cursor,
    )["result"]["delta_status"] == "reset"

    # D. Hard DELETE below anchor (NOT covered by UPDATE triggers; caught by prefix count/min/sum).
    fresh2 = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip2, cursor2 = fresh2["tip_row_id"], fresh2["history_cursor"]
    delete_id = fresh2["messages"][0]["id"]
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("DELETE FROM messages WHERE id = ?", (delete_id,))
        conn.commit()
    assert client.get(_phone_url("chat-1", f"after_row_id={tip2}&have_cursor={cursor2}")).json()["delta_status"] == "reset"
    assert _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip2, have_cursor=cursor2,
    )["result"]["delta_status"] == "reset"


def test_inplace_compaction_and_lineage_rotation_reset_without_cursor(f5_env):
    home, _ops_home, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = base["tip_row_id"], base["history_cursor"]

    # A. In-place compaction marks old rows compacted=1 and adds _compressed_summary=1.
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("UPDATE messages SET active = 0, compacted = 1 WHERE session_id = 'chat-1'")
        conn.commit()
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append(
            "chat-1", NewMessage(role="user", content="[CONTEXT COMPACTION]\nsummary", compressed_summary=True),
        )
        store.messages.append("chat-1", NewMessage(role="assistant", content="after compaction"))

    rest_comp = client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()
    assert rest_comp["delta_status"] == "reset"
    assert "history_cursor" not in rest_comp
    assert any(m.get("content") == "after compaction" for m in rest_comp["messages"])

    rpc_comp = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip, have_cursor=cursor,
    )["result"]
    assert rpc_comp["delta_status"] == "reset"
    assert "delta_rows" not in rpc_comp and "history_cursor" not in rpc_comp

    # B. Compression lineage rotation: parent ended 'compression' -> child continuation.
    base2 = client.get(_phone_url("chat-2", "return_cursor=true")).json()
    tip2, cursor2 = base2["tip_row_id"], base2["history_cursor"]
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="chat-2-child", source="desktop", parent_session_id="chat-2"))
        store.messages.append("chat-2-child", NewMessage(role="assistant", content="rotated child reply"))
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("UPDATE sessions SET end_reason = 'compression', ended_at = ? WHERE id = 'chat-2'", (time.time(),))
        conn.commit()

    rest_rot = client.get(_phone_url("chat-2", f"after_row_id={tip2}&have_cursor={cursor2}")).json()
    assert rest_rot["session_id"] == "chat-2-child"
    assert rest_rot["delta_status"] == "reset"
    assert "history_cursor" not in rest_rot
    assert [m["content"] for m in rest_rot["messages"]] == ["other session", "other reply", "rotated child reply"]

    rpc_rot = _rpc(
        "session.resume", session_id="chat-2", defer_history=True, omit_messages=True,
        have_row_id=tip2, have_cursor=cursor2,
    )["result"]
    assert rpc_rot["delta_status"] == "reset"
    assert "delta_rows" not in rpc_rot and "history_cursor" not in rpc_rot


def test_running_stream_mixed_cut_and_nonowning_deployment_leases_reset(f5_env):
    home, _ops_home, client, _peer = f5_env
    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = base["tip_row_id"], base["history_cursor"]

    # Attach live runtime first so we can exercise owning live/stream states.
    attached = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip, have_cursor=cursor,
    )["result"]
    assert attached["delta_status"] == "append"
    runtime_sid = attached["session_id"]
    session = server._sessions[runtime_sid]

    # A. Owning live running=True -> reset.
    session["running"] = True
    try:
        res = _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]
        assert res["delta_status"] == "reset"
        assert "delta_rows" not in res and "history_cursor" not in res
    finally:
        session["running"] = False

    # B. Owning open non-terminal published stream -> reset (even when omit_info=True).
    session["_published_stream"] = {
        "start_seq": 1, "segments": [], "assistant": "streaming...", "status": "streaming", "start": {}, "parts": [],
    }
    try:
        res = _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True, omit_info=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]
        assert res["delta_status"] == "reset"
        assert "delta_rows" not in res and "history_cursor" not in res
    finally:
        session.pop("_published_stream", None)

    # C. Mixed cut: terminal persisted_turn.final_assistant_row_id > durable tip_row_id -> reset.
    session["_published_stream"] = {
        "start_seq": 2, "segments": [], "assistant": "done", "status": "complete", "start": {}, "parts": [],
        "terminal": {"status": "complete", "persisted_turn": {"final_assistant_row_id": tip + 10}},
    }
    try:
        res = _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]
        assert res["delta_status"] == "reset"
        assert "delta_rows" not in res and "history_cursor" not in res
    finally:
        session.pop("_published_stream", None)

    # D. Non-owning deployment: active cross-process turn lease in SQLite (while local running=False) -> reset.
    now_ts = time.time()
    future_exp = now_ts + 300.0
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO session_turn_leases (conversation_id, holder, acquired_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            ("chat-1", "other-owner-proc", now_ts, future_exp),
        )
        conn.commit()
    try:
        rest_leased = client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()
        assert rest_leased["delta_status"] == "reset"
        assert "history_cursor" not in rest_leased
        rpc_leased = _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]
        assert rpc_leased["delta_status"] == "reset"
        assert "delta_rows" not in rpc_leased and "history_cursor" not in rpc_leased
    finally:
        with sqlite3.connect(home / "state.db") as conn:
            conn.execute("DELETE FROM session_turn_leases WHERE conversation_id = 'chat-1'")
            conn.commit()

    # E. Non-owning deployment: active compression_locks or non-terminal worker_executions -> reset.
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO compression_locks (session_id, holder, acquired_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            ("chat-1", "other-compressor", now_ts, future_exp),
        )
        conn.commit()
    try:
        assert client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()["delta_status"] == "reset"
        assert _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]["delta_status"] == "reset"
    finally:
        with sqlite3.connect(home / "state.db") as conn:
            conn.execute("DELETE FROM compression_locks WHERE session_id = 'chat-1'")
            conn.commit()

    with sqlite3.connect(home / "state.db") as conn:
        conn.execute(
            "INSERT INTO worker_executions (execution_id, session_id, kind, owner_epoch, generation, status, adoption_digest)"
            " VALUES ('exec-1', 'chat-1', 'cron', 1, 1, 'running', 'digest-1')",
        )
        conn.commit()
    try:
        assert client.get(_phone_url("chat-1", f"after_row_id={tip}&have_cursor={cursor}")).json()["delta_status"] == "reset"
        assert _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]["delta_status"] == "reset"
    finally:
        with sqlite3.connect(home / "state.db") as conn:
            conn.execute("DELETE FROM worker_executions WHERE execution_id = 'exec-1'")
            conn.commit()

    # F. Non-owning deployment: active_session_lease / pending forwarded work on local viewer -> reset.
    session["active_session_lease"] = {"holder": "remote-gateway"}
    try:
        assert _rpc(
            "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
            have_row_id=tip, have_cursor=cursor,
        )["result"]["delta_status"] == "reset"
    finally:
        session["active_session_lease"] = None


def test_mismatched_scope_never_seen_tip_and_scope_refusals_not_suppressed(f5_env):
    _home, _ops_home, client, _peer = f5_env
    default_base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    ops_base = client.get(_phone_url("chat-1", "profile=ops&return_cursor=true")).json()
    chat2_base = client.get(_phone_url("chat-2", "return_cursor=true")).json()

    # Cursor from profile 'ops' cannot validate default profile's same-named 'chat-1'.
    assert default_base["history_cursor"] != ops_base["history_cursor"]
    rest_xprof = client.get(
        _phone_url("chat-1", f"after_row_id={ops_base['tip_row_id']}&have_cursor={ops_base['history_cursor']}")
    ).json()
    assert rest_xprof["delta_status"] == "reset"
    rpc_xprof = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=ops_base["tip_row_id"], have_cursor=ops_base["history_cursor"],
    )["result"]
    assert rpc_xprof["delta_status"] == "reset"

    # Cursor from chat-2 cannot validate chat-1 (and foreign anchor ID resets).
    assert client.get(
        _phone_url("chat-1", f"after_row_id={chat2_base['tip_row_id']}&have_cursor={chat2_base['history_cursor']}")
    ).json()["delta_status"] == "reset"
    assert _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=chat2_base["tip_row_id"], have_cursor=chat2_base["history_cursor"],
    )["result"]["delta_status"] == "reset"

    # Never-seen tip (anchor > tip_row_id) -> reset.
    future_id = default_base["tip_row_id"] + 999
    assert client.get(
        _phone_url("chat-1", f"after_row_id={future_id}&have_cursor={default_base['history_cursor']}")
    ).json()["delta_status"] == "reset"
    assert _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=future_id, have_cursor=default_base["history_cursor"],
    )["result"]["delta_status"] == "reset"

    # Scope refusals MUST NOT be suppressed into silent resets.
    assert client.get(_phone_url("does-not-exist", "return_cursor=true")).status_code == 404
    assert client.get(_phone_url("chat-1", "profile=nonexistent_profile&return_cursor=true")).status_code in (400, 404)
    missing_rpc = _rpc(
        "session.resume", session_id="does-not-exist", defer_history=True, omit_messages=True, have_row_id=0,
    )
    assert missing_rpc["error"]["code"] == 4007
    bad_profile_rpc = _rpc(
        "session.resume", session_id="chat-1", profile="nonexistent_profile",
        defer_history=True, omit_messages=True, have_row_id=0,
    )
    assert bad_profile_rpc["error"]["code"] == 4064
    empty_sid_rpc = _rpc(
        "session.resume", session_id="", defer_history=True, omit_messages=True, have_row_id=0,
    )
    assert empty_sid_rpc["error"]["code"] == 4006


def test_strict_parser_bounds_and_invalid_cursor_rejected(f5_env):
    _home, _ops_home, client, _peer = f5_env
    valid_cursor = "a" * 64

    # RPC strict parser bounds -> 4000.
    bad_rpc_cases = [
        {"have_row_id": -1},
        {"have_row_id": True},
        {"have_row_id": "1"},
        {"have_row_id": 2**63},
        {"have_row_id": 1, "have_cursor": "short"},
        {"have_row_id": 1, "have_cursor": "A" * 64},
        {"have_row_id": 1, "have_cursor": "g" * 64},
        {"have_cursor": valid_cursor},
        {"have_row_id": 0, "have_cursor": valid_cursor},
    ]
    for extra in bad_rpc_cases:
        resp = _rpc("session.resume", session_id="chat-1", defer_history=True, omit_messages=True, **extra)
        assert "error" in resp and resp["error"]["code"] == 4000, (extra, resp)

    # REST strict parser bounds -> 400 (or 422 on non-int query coercion).
    bad_rest_urls = [
        _phone_url("chat-1", "after_row_id=0"),
        _phone_url("chat-1", "after_row_id=-5"),
        _phone_url("chat-1", f"after_row_id={2**63}"),
        _phone_url("chat-1", f"after_row_id=1&have_cursor={'A' * 64}"),
        _phone_url("chat-1", "after_row_id=1&have_cursor=not-hex"),
        _phone_url("chat-1", f"have_cursor={valid_cursor}"),
        "/api/sessions/chat-1/messages?limit=100&order=latest&display_only=false&inline_images=false&after_row_id=1",
        "/api/sessions/chat-1/messages?limit=100&order=latest&display_only=true&inline_images=true&after_row_id=1",
        "/api/sessions/chat-1/messages?limit=100&order=oldest&display_only=true&inline_images=false&after_row_id=1",
        "/api/sessions/chat-1/messages?limit=100&order=latest&offset=1&display_only=true&inline_images=false&after_row_id=1",
        "/api/sessions/chat-1/messages?limit=100&order=oldest&display_only=true&inline_images=false&return_cursor=true",
        "/api/sessions/chat-1/messages?limit=100&order=latest&display_only=false&inline_images=false&return_cursor=true",
    ]
    for url in bad_rest_urls:
        resp = client.get(url)
        assert resp.status_code == 400, (url, resp.status_code, resp.text)


def test_row_count_and_byte_budget_overflow_reset_never_truncate(f5_env):
    home, _ops_home, client, _peer = f5_env

    # A. Row-count overflow (> MAX_DELTA_ROWS) resets instead of returning a truncated append.
    base1 = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip1, cursor1 = base1["tip_row_id"], base1["history_cursor"]
    with open_persistence(profile_scope(home=home)) as store:
        for i in range(MAX_DELTA_ROWS + 5):
            store.messages.append("chat-1", NewMessage(role="assistant", content=f"row-{i}"))
    rest_row_ovf = client.get(_phone_url("chat-1", f"after_row_id={tip1}&have_cursor={cursor1}")).json()
    assert rest_row_ovf["delta_status"] == "reset"
    assert len(rest_row_ovf["messages"]) == 100
    assert rest_row_ovf["messages"][-1]["content"] == f"row-{MAX_DELTA_ROWS + 4}"
    rpc_row_ovf = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        have_row_id=tip1, have_cursor=cursor1,
    )["result"]
    assert rpc_row_ovf["delta_status"] == "reset"
    assert "delta_rows" not in rpc_row_ovf and "history_cursor" not in rpc_row_ovf

    # B. Byte-budget overflow (> MAX_DELTA_BYTES) resets on both REST and RPC, never truncates.
    base2 = client.get(_phone_url("chat-2", "return_cursor=true")).json()
    tip2, cursor2 = base2["tip_row_id"], base2["history_cursor"]
    big_chunk = "x" * (MAX_DELTA_BYTES // 2 + 4096)
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append("chat-2", NewMessage(role="assistant", content=big_chunk))
        store.messages.append("chat-2", NewMessage(role="assistant", content=big_chunk))
    rest_byte_ovf = client.get(_phone_url("chat-2", f"after_row_id={tip2}&have_cursor={cursor2}")).json()
    assert rest_byte_ovf["delta_status"] == "reset"
    assert len(rest_byte_ovf["messages"]) == 4  # full reset page, not truncated 2-row suffix
    rpc_byte_ovf = _rpc(
        "session.resume", session_id="chat-2", defer_history=True, omit_messages=True,
        have_row_id=tip2, have_cursor=cursor2,
    )["result"]
    assert rpc_byte_ovf["delta_status"] == "reset"
    assert "delta_rows" not in rpc_byte_ovf and "history_cursor" not in rpc_byte_ovf


def test_legacy_322_desktop_canonical_and_chunked_response_compatibility(f5_env, monkeypatch):
    home, _ops_home, client, _peer = f5_env

    # 1. Legacy REST (no F5 params) carries zero F5 metadata keys.
    legacy_rest = client.get(_phone_url("chat-1")).json()
    assert set(legacy_rest.keys()) == {"session_id", "profile", "messages", "pagination"}

    # 2. Legacy RPC session.resume (no have_row_id) carries zero F5 metadata keys.
    legacy_rpc = _rpc("session.resume", session_id="chat-1", defer_history=True, omit_messages=True)["result"]
    for key in ("delta_status", "delta_rows", "tip_row_id", "reply_row_id", "history_cursor"):
        assert key not in legacy_rpc

    # 3. Unknown param key on session.resume -> 4000; unknown method -> -32601.
    unk_param = _rpc("session.resume", session_id="chat-1", unknown_future_field=True)
    assert unk_param["error"]["code"] == 4000
    unk_method = _rpc("session.resume.v99", session_id="chat-1")
    assert unk_method["error"]["code"] == -32601

    # 4. Canonical Desktop/Web resume params remain closed and reject F5 mobile fields.
    with pytest.raises(ValidationError):
        CanonicalResumeParams.model_validate({"session_id": "chat-1", "have_row_id": 1})
    with pytest.raises(ValidationError):
        CanonicalResumeParams.model_validate({"session_id": "chat-1", "have_cursor": "a" * 64})

    # 5. chunked_response=True preserves F5 delta fields inside the transferred JSON payload.
    from tui_gateway import response_transfers as rt

    base = client.get(_phone_url("chat-1", "return_cursor=true")).json()
    tip, cursor = base["tip_row_id"], base["history_cursor"]
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append("chat-1", NewMessage(role="assistant", content="chunked-delta-reply"))
    monkeypatch.setattr(rt, "INLINE_BYTES", 64)
    chunked = _rpc(
        "session.resume", session_id="chat-1", defer_history=True, omit_messages=True,
        chunked_response=True, have_row_id=tip, have_cursor=cursor,
    )["result"]
    transfer = chunked["response_transfer"]
    buf = bytearray()
    offset = 0
    while True:
        part = _rpc(
            "session.response.read",
            session_id=transfer["session_id"],
            transfer_id=transfer["transfer_id"],
            offset=offset,
        )["result"]
        buf.extend(base64.b64decode(part["data"]))
        if part["eof"]:
            break
        offset = part["next_offset"]
    decoded = json.loads(buf.decode("utf-8"))
    assert decoded["delta_status"] == "append"
    assert [row["content"] for row in decoded["delta_rows"]] == ["chunked-delta-reply"]
    assert _CURSOR_RE.fullmatch(decoded["history_cursor"])


@pytest.mark.parametrize("status", ["queued", "transferred", "unknown", "terminal"])
def test_f5_omitted_info_and_rest_recheck_local_receipts(f5_env, status):
    _home, ops, client, _peer = f5_env
    baseline = client.get(_phone_url("chat-1", "profile=ops&return_cursor=true")).json()
    tip, cursor = baseline["tip_row_id"], baseline["history_cursor"]
    _resume_ops()
    receipt = {"input_id": "pending", "session_id": "chat-1", "runtime_id": "offline",
               "status": status, "outcome": "completed" if status == "terminal" else None}
    with open_persistence(profile_scope(home=ops)) as store:
        store.runtime.accept_local_receipt(receipt)
        store.runtime.accept_local_receipt({**receipt, "session_id": "other", "status": "queued"})
    reply = _resume_ops(omit_info=True, have_row_id=tip, have_cursor=cursor)
    rest = client.get(_phone_url("chat-1", f"profile=ops&after_row_id={tip}&have_cursor={cursor}")).json()
    expected = "append" if status == "terminal" else "reset"
    assert [r["delta_status"] for r in (reply, rest)] == [expected, expected]
    if expected == "reset":
        assert "delta_rows" not in reply and "history_cursor" not in reply
        assert rest["messages"] == baseline["messages"]
    with open_persistence(profile_scope(home=ops)) as store:
        assert store.runtime.reconcile_local_receipts("chat-1", lambda _: "live") == [receipt]
