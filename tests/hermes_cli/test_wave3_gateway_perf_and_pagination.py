"""Tests for Wave 3 & 4 gateway event-loop offloading, SWR/invalidation caches, watcher throttling, and chat pagination."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest


def test_gated_auth_middleware_verifies_tokens_off_event_loop(monkeypatch):
    from hermes_cli.dashboard_auth import middleware, Session
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    verify_threads: list[int] = []
    loop_thread = threading.get_ident()

    def fake_verify(*args, **kwargs):
        verify_threads.append(threading.get_ident())
        return Session(user_id="danny", email="", display_name="Danny", org_id="",
                       provider="basic", expires_at=9999999999, access_token="at", refresh_token="rt")

    monkeypatch.setattr(middleware, "_verify_access_token", fake_verify)
    monkeypatch.setattr(middleware.webapp_sign_in, "access_token_works_alone", lambda req, tok: True)
    monkeypatch.setattr(middleware, "_own_origin_writes", lambda req: False)

    async def scenario():
        app = FastAPI()
        app.state.auth_required = True
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/sessions",
            "headers": [(b"authorization", b"Bearer tok-123")],
            "query_string": b"",
            "app": app,
        }
        req = Request(scope)

        async def call_next(r):
            return JSONResponse({"user": r.state.session.user_id})

        resp = await middleware.gated_auth_middleware(req, call_next)
        assert resp.status_code == 200

    asyncio.run(scenario())
    assert len(verify_threads) == 1
    assert verify_threads[0] != loop_thread


def test_profile_sessions_cache_ignores_uncommitted_wal_churn_and_refreshes_on_commit(tmp_path, monkeypatch, request):
    from hermes_cli.web_routers import profile_sessions_cache as psc
    from hermes_cli.web_routers import profiles

    monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    monkeypatch.setattr(psc, "_FRESH_TTL_SECONDS", 5.0)
    monkeypatch.setattr(psc, "_STALE_TTL_SECONDS", 30.0)
    profiles._sidebar_profile_cache_clear()

    home = tmp_path / "p1"
    home.mkdir()
    # An invalid file has no trustworthy version. Spill an uncommitted
    # transaction to a real WAL, then commit a different write in place.
    writer = sqlite3.connect(home / "state.db")
    request.addfinalizer(writer.close)
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    writer.execute("CREATE TABLE sample (id INTEGER)")
    writer.commit()
    assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    writer.execute("PRAGMA cache_size=3")

    monkeypatch.setattr(profiles, "_profile_targets", lambda _label: [("p1", home)])
    monkeypatch.setattr(profiles, "_scoped_profile_targets", lambda _label, _p: [("p1", home)])
    monkeypatch.setattr(psc, "subagent_listing_scope", lambda *a, **k: (False, None))

    calls = 0

    @psc.profile_sessions_response_cache("sidebar")
    def fake_sidebar(recents_profile: str = "all", recents_exclude: str | None = None, *, snapshot=None):
        nonlocal calls
        assert snapshot.targets == (("p1", home),)
        calls += 1
        return {"recents": {"sessions": [{"id": f"s-{calls}", "started_at": 0}]}, "cron": {"sessions": []}, "messaging": {"sessions": []}}

    first = json.loads(fake_sidebar().body)
    assert first["recents"]["sessions"][0]["id"] == "s-1"

    wal = home / "state.db-wal"
    assert wal.stat().st_size == 0
    writer.execute("INSERT INTO sample VALUES (zeroblob(131072))")
    spilled = wal.stat().st_size
    assert spilled > 0
    second = json.loads(fake_sidebar().body)
    assert second["recents"]["sessions"][0]["id"] == "s-1"
    assert calls == 1
    writer.rollback()

    # Explicit invalidation MUST bust the cache immediately.
    psc.invalidate_profile_cache(home)
    third = json.loads(fake_sidebar().body)
    assert third["recents"]["sessions"][0]["id"] == "s-2"
    assert calls == 2

    # A real corruption latch must invalidate even when inode and revisions stay unchanged.
    from persistence.sqlite._state.health import mark_storage_corrupt, reset_storage_state
    mark_storage_corrupt(home / "state.db", "fixture")
    try:
        assert json.loads(fake_sidebar().body)["recents"]["sessions"][0]["id"] == "s-3"
    finally:
        reset_storage_state(home / "state.db")
    # Resetting only the test latch restores the still-valid healthy cache key.
    assert json.loads(fake_sidebar().body)["recents"]["sessions"][0]["id"] == "s-2"

    writer.execute("INSERT INTO sample VALUES (1)")
    writer.commit()
    assert wal.stat().st_size == spilled
    # Pure data_version commit only drifts soft_validator: serves stale immediately and converges via bg SWR.
    assert json.loads(fake_sidebar().body)["recents"]["sessions"][0]["id"] == "s-2"
    from tests.waiting import wait_until
    wait_until(
        lambda: json.loads(fake_sidebar().body)["recents"]["sessions"][0]["id"] == "s-4",
        timeout=5.0,
        what="SWR background refresh after WAL commit",
    )


def test_profile_fanout_keeps_two_readers_busy_and_preserves_order():
    from hermes_cli.web_routers.profiles import _fanout_profile_calls

    barrier = threading.Barrier(2, timeout=3.0)
    seen_threads: list[int] = []

    def work(item):
        seen_threads.append(threading.get_ident())
        barrier.wait()
        return item * 2

    out = _fanout_profile_calls([1, 2, 3, 4], work)
    assert out == [2, 4, 6, 8]
    assert len(set(seen_threads)) == 2


def test_mobile_history_page_uses_no_sqlite_udf(tmp_path, monkeypatch):
    from tests.persistence_sqlite.core._fork_store import SessionDB
    from tui_gateway import mobile_history_cache, server

    cache = mobile_history_cache.HistoryPageCache()
    monkeypatch.setattr(mobile_history_cache, "history_pages", cache)

    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.create_session("root", "desktop")
        db.append_message("root", "user", "hello", timestamp=10)
        db.append_message("root", "assistant", "world", timestamp=20)
        db.append_message("root", "assistant", "", tool_calls=[{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}], timestamp=30)

    with server._mobile_read_db(tmp_path) as rdb:
        from contextlib import contextmanager
        from tests.fixtures.storage_holder import raw_holder

        holder = raw_holder(rdb)
        read_context = holder._read_ctx
        registered = []

        class CheckedConnection:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def create_function(self, name, *args, **kwargs):
                registered.append(name)
                return self.conn.create_function(name, *args, **kwargs)

        @contextmanager
        def checked_read():
            with read_context() as conn:
                yield CheckedConnection(conn)

        monkeypatch.setattr(holder, "_read_ctx", checked_read)
        page = server._mobile_history_page(rdb, "root", ["root"], {"limit": 10})
        assert registered == []
        assert len(page["messages"]) == 3


def test_messages_endpoint_compatibility_safe_defaults(tmp_path, monkeypatch):
    from persistence.conversation.messages import NewMessage
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    from hermes_cli.web_routers.sessions import manage_router

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))

    data_uri = "data:image/png;base64," + "x" * 64
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "chat-120", "desktop")
        msgs = [NewMessage.from_live({"role": "user", "content": f"m-{i}"}) for i in range(119)]
        msgs.append(NewMessage.from_live({"role": "user", "content": [
            {"type": "text", "text": "pic"},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ]}))
        store.messages.append_batch("chat-120", msgs)

    app = FastAPI()
    app.include_router(manage_router)
    with TestClient(app) as client:
        # Default (Desktop/Webapp): limit=500, inline_images=True
        default_res = client.get("/api/sessions/chat-120/messages").json()
        assert default_res["pagination"]["limit"] == 500
        assert len(default_res["messages"]) == 120
        assert data_uri in str(default_res["messages"][-1]["content"])

        # Opt-in display_only=True or source=mobile: limit=100, inline_images=False
        mobile_res = client.get("/api/sessions/chat-120/messages?display_only=true").json()
        assert mobile_res["pagination"]["limit"] == 100
        assert len(mobile_res["messages"]) == 100
        assert "[image]" in str(mobile_res["messages"][-1]["content"])
        assert data_uri not in str(mobile_res["messages"][-1]["content"])

        src_res = client.get("/api/sessions/chat-120/messages?source=mobile").json()
        assert src_res["pagination"]["limit"] == 100
        assert len(src_res["messages"]) == 100
        assert "[image]" in str(src_res["messages"][-1]["content"])


def test_session_resume_compatibility_safe_pagination():
    from tui_gateway import server
    import threading

    # Desktop/TUI omit limit & source -> full history & inline_images=True
    desktop_ctx = server._Resume("r1", {"session_id": "s1"}, "s1")
    assert desktop_ctx.message_limit is None
    assert desktop_ctx.inline_images is True

    # Mobile source opts into bounded tail cap (100) & inline_images=False
    mobile_ctx = server._Resume("r2", {"session_id": "s1", "source": "mobile"}, "s1")
    assert mobile_ctx.message_limit == 100
    assert mobile_ctx.inline_images is False

    # Explicit message_limit caps returned tail and sets has_more
    capped_ctx = server._Resume("r3", {"session_id": "s1", "message_limit": 5}, "s1")
    record = {"session_key": "s1", "created_at": 1000.0, "history_lock": threading.Lock(), "history": [{"role": "user", "content": f"m-{i}"} for i in range(12)]}
    msgs = [{"role": "user", "text": f"m-{i}"} for i in range(12)]
    resp = server._resume_response(capped_ctx, "rt-1", record, info={}, messages=msgs)
    assert resp["result"]["message_count"] == 12
    assert len(resp["result"]["messages"]) == 5
    assert resp["result"]["messages"][0]["text"] == "m-7"
    assert resp["result"]["has_more"] is True

    # _live_session_payload also honors message_limit while keeping full-history default when omitted
    full_live = server._live_session_payload("rt-1", record, omit_messages=False)
    assert len(full_live["messages"]) == 12
    assert "has_more" not in full_live
    capped_live = server._live_session_payload("rt-1", record, omit_messages=False, message_limit=4)
    assert capped_live["message_count"] == 12
    assert len(capped_live["messages"]) == 4
    assert capped_live["has_more"] is True


def test_deferred_omit_messages_resume_does_not_require_count_source():
    from tui_gateway import server
    import threading

    mobile_ctx = server._Resume(
        "r-def",
        {"session_id": "s1", "source": "mobile", "omit_messages": True, "defer_history": True},
        "s1",
    )
    record = {"session_key": "s1", "created_at": 1000.0, "history_lock": threading.Lock(), "history": []}
    resp = server._resume_response(
        mobile_ctx, "rt-def", record, info={}, messages=[], message_count=42, status="resuming", hydrating=True,
    )
    assert resp["result"]["message_count"] == 42
    assert resp["result"]["messages"] == []
    assert resp["result"]["hydrating"] is True
    assert "has_more" not in resp["result"]


def test_methods_prompt_binds_invalidate_gateway_caches_directly():
    from tui_gateway import methods_prompt

    assert callable(methods_prompt._invalidate_gateway_caches)
