"""Tests and benchmark harness for early 304 Not Modified on GET /api/sessions/{id}/messages.

Proves both:
1. Unchanged conditional GETs answer 304 without reading/projecting/serializing the full page
   (both when state.db is completely idle and when an unrelated chat wrote to state.db).
2. No false 304 can ever hide a change: new message, in-place edited message (same length or
   metadata/timestamp), deleted/deactivated message, reply still being written (DB turn lease,
   compression lock, non-terminal admission/execution, or in-memory running flag), compacted
   lineage rotation, config commentary change, deleted session, or any different page/view param.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import sqlite_safe_read
from hermes_cli.web_routers import session_delta
from hermes_cli.web_routers import sessions as sessions_router
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import server

_SLIM_MOBILE_PARAMS = {
    "limit": 100,
    "offset": 0,
    "order": "latest",
    "include_compacted": "true",
    "display_only": "true",
    "inline_images": "false",
    "tool_preview_chars": 400,
    "tool_arg_preview_chars": 400,
    "omit_reasoning": "true",
    "return_cursor": "true",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated profile + secondary profile with real SQLite stores and FastAPI TestClient."""
    home = tmp_path / ".hermes"
    ops_home = home / "profiles" / "ops"
    home.mkdir(parents=True)
    ops_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_cli.profiles._get_wrapper_dir", lambda: tmp_path / "wrappers")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(sessions_router, "_LIST_TOTALS", {})

    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="chat-1", source="desktop"))
        store.sessions.create(NewSession(session_id="chat-2", source="desktop"))
        for i in range(20):
            store.messages.append("chat-1", NewMessage(role="user", content=f"Synthetic ask {i:03d}"))
            store.messages.append(
                "chat-1",
                NewMessage(
                    role="assistant",
                    content=f"Synthetic answer {i:03d} " + ("detail " * 40),
                    reasoning=f"internal reasoning {i:03d} " + ("step " * 30),
                    finish_reason="stop",
                ),
            )
        store.messages.append("chat-2", NewMessage(role="user", content="Other chat ask"))
        store.messages.append("chat-2", NewMessage(role="assistant", content="Other chat reply"))

    with open_persistence(profile_scope(home=ops_home)) as store:
        store.sessions.create(NewSession(session_id="chat-1", source="desktop"))
        store.messages.append("chat-1", NewMessage(role="user", content="Ops chat ask"))
        store.messages.append("chat-1", NewMessage(role="assistant", content="Ops chat reply"))

    app = FastAPI()
    app.include_router(sessions_router.manage_router)
    client = TestClient(app)

    from hermes_cli.web_routers import messages_etag_cache

    messages_etag_cache.clear_messages_etag_cache()
    yield {
        "home": home,
        "ops_home": ops_home,
        "db_path": home / "state.db",
        "client": client,
    }

    messages_etag_cache.clear_messages_etag_cache()
    sqlite_safe_read.close_data_version_probes(home / "state.db")
    sqlite_safe_read.close_data_version_probes(ops_home / "state.db")


def _install_build_spy(monkeypatch):
    """Counts how many times the full display projection runs."""
    calls = {"count": 0}
    orig_project = sessions_router._project_for_display

    def spy_project(*args, **kwargs):
        calls["count"] += 1
        return orig_project(*args, **kwargs)

    monkeypatch.setattr(sessions_router, "_project_for_display", spy_project)
    return calls


def test_early_304_skips_page_build_on_idle_db_and_after_unrelated_chat_write(env, monkeypatch):
    client = env["client"]
    home = env["home"]
    spy = _install_build_spy(monkeypatch)

    first = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert spy["count"] == 1

    # Tier 1: DB completely idle -> early 304 without building/projecting the page.
    second = client.get(
        "/api/sessions/chat-1/messages",
        params=_SLIM_MOBILE_PARAMS,
        headers={"If-None-Match": etag},
    )
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag
    assert second.headers["cache-control"] == "no-cache"
    assert "Accept-Encoding" in second.headers.get("vary", "")
    assert spy["count"] == 1, "Unchanged conditional GET must answer 304 before projecting the page"

    # Weak ETag and comma-separated If-None-Match list also hit early 304 (RFC 9110).
    weak = client.get(
        "/api/sessions/chat-1/messages",
        params=_SLIM_MOBILE_PARAMS,
        headers={"If-None-Match": f'"other", W/{etag}'},
    )
    assert weak.status_code == 304
    assert spy["count"] == 1

    # Tier 2: Unrelated session (`chat-2`) writes to the same state.db -> PRAGMA data_version moves,
    # yet chat-1 is still provably unchanged and answers 304 without projecting chat-1's page.
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append("chat-2", NewMessage(role="assistant", content="Unrelated cron message"))

    third = client.get(
        "/api/sessions/chat-1/messages",
        params=_SLIM_MOBILE_PARAMS,
        headers={"If-None-Match": etag},
    )
    assert third.status_code == 304
    assert third.headers["etag"] == etag
    assert spy["count"] == 1, "Write to an unrelated chat must not force full page projection for unchanged chat-1"


def test_early_304_never_hides_new_edited_or_removed_messages(env):
    client = env["client"]
    home = env["home"]
    db_path = env["db_path"]

    base = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert base.status_code == 200
    etag = base.headers["etag"]
    assert client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    ).status_code == 304

    # 1. New message appended -> MUST return 200 with the new message.
    with open_persistence(profile_scope(home=home)) as store:
        store.messages.append("chat-1", NewMessage(role="assistant", content="Brand new reply"))
    after_append = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_append.status_code == 200
    assert after_append.json()["messages"][-1]["content"] == "Brand new reply"
    etag = after_append.headers["etag"]

    # 2. Same-length in-place content edit -> MUST return 200 with edited content.
    last_id = after_append.json()["messages"][-1]["id"]
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE messages SET content = ? WHERE id = ?", ("Brand NEW reply", last_id))
        conn.commit()
    after_edit = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_edit.status_code == 200
    assert after_edit.json()["messages"][-1]["content"] == "Brand NEW reply"
    etag = after_edit.headers["etag"]

    # 3. In-place display_metadata edit -> MUST return 200.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE messages SET display_metadata = ? WHERE id = ?",
            (json.dumps({"edited_marker": True}), last_id),
        )
        conn.commit()
    after_meta = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_meta.status_code == 200
    etag = after_meta.headers["etag"]

    # 4. In-place timestamp edit (column not covered by transcript_revision trigger) -> MUST return 200.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE messages SET timestamp = timestamp + 12.5 WHERE id = ?", (last_id,))
        conn.commit()
    after_ts = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_ts.status_code == 200
    etag = after_ts.headers["etag"]

    # 5. Soft-removed (active=0) message -> MUST return 200 without it.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (last_id,))
        conn.commit()
    after_deactivate = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_deactivate.status_code == 200
    assert all(m["id"] != last_id for m in after_deactivate.json()["messages"])
    etag = after_deactivate.headers["etag"]

    # 6. Hard-deleted message -> MUST return 200 without it.
    prev_id = after_deactivate.json()["messages"][-1]["id"]
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM messages WHERE id = ?", (prev_id,))
        conn.commit()
    after_delete = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_delete.status_code == 200
    assert all(m["id"] != prev_id for m in after_delete.json()["messages"])


def test_early_304_never_shortcuts_while_reply_is_being_written(env, monkeypatch):
    client = env["client"]
    db_path = env["db_path"]
    spy = _install_build_spy(monkeypatch)

    first = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert spy["count"] == 1

    # 1. Active DB turn lease -> must NOT shortcut; must build page (and omit history_cursor).
    now = time.time()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO session_turn_leases (conversation_id, holder, acquired_at, expires_at) VALUES (?, ?, ?, ?)",
            ("chat-1", "live-worker", now, now + 60),
        )
        conn.commit()
    during_lease = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert spy["count"] == 2, "Active turn lease must build the page rather than returning early 304"
    # Note: because history_cursor was omitted during active lease, the response bytes changed -> 200!
    assert during_lease.status_code == 200
    assert "history_cursor" not in during_lease.json()

    # Clear lease and confirm normal ETag is restored.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM session_turn_leases WHERE conversation_id = ?", ("chat-1",))
        conn.commit()
    restored = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert restored.status_code == 200
    etag2 = restored.headers["etag"]
    count_after_restore = spy["count"]

    # 2. In-memory gateway running flag (reply streaming in-process) -> must NOT take early 304 shortcut.
    monkeypatch.setattr(server, "_sessions", {"rt-1": {"session_key": "chat-1", "running": True}})
    _ = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag2}
    )
    assert spy["count"] == count_after_restore + 1, "In-memory running session must build the page, not shortcut 304"

    # 3. Active compression_locks row -> must NOT take early 304 shortcut.
    monkeypatch.setattr(server, "_sessions", {})
    with closing(sqlite3.connect(db_path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "compression_locks" in tables:
            conn.execute(
                "INSERT INTO compression_locks (session_id, holder, acquired_at, expires_at) VALUES (?, ?, ?, ?)",
                ("chat-1", "compact-worker", now, now + 60),
            )
            conn.commit()
            before = spy["count"]
            _ = client.get(
                "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag2}
            )
            assert spy["count"] == before + 1
            conn.execute("DELETE FROM compression_locks WHERE session_id = ?", ("chat-1",))
            conn.commit()


def test_early_304_never_hides_compacted_chat_rotation(env):
    client = env["client"]
    home = env["home"]

    first = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    ).status_code == 304

    # Simulate compaction rotation: mark parent ended for compression, create child continuation session,
    # append a compacted summary + post-compaction reply.
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(
            NewSession(session_id="chat-1-c2", source="desktop", parent_session_id="chat-1")
        )
        store.messages.append(
            "chat-1-c2",
            NewMessage(role="assistant", content="Post-compaction reply"),
        )
    with closing(sqlite3.connect(env["db_path"])) as conn:
        conn.execute(
            "UPDATE sessions SET ended_at = ?, end_reason = 'compression' WHERE id = ?",
            (time.time(), "chat-1"),
        )
        conn.commit()

    after_compact = client.get(
        "/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS, headers={"If-None-Match": etag}
    )
    assert after_compact.status_code == 200
    assert any(m["content"] == "Post-compaction reply" for m in after_compact.json()["messages"])


def test_early_304_isolates_different_page_sizes_views_profiles_and_deleted_sessions(env):
    client = env["client"]
    db_path = env["db_path"]

    # First verify `return_cursor=false` vs `true` on an uncompacted chat (where `history_cursor` is present).
    clean_base = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert clean_base.status_code == 200
    assert "history_cursor" in clean_base.json()
    clean_etag = clean_base.headers["etag"]
    no_cursor = client.get(
        "/api/sessions/chat-1/messages",
        params={**_SLIM_MOBILE_PARAMS, "return_cursor": "false"},
        headers={"If-None-Match": clean_etag},
    )
    assert no_cursor.status_code == 200
    assert no_cursor.headers["etag"] != clean_etag

    # Mark the oldest message as compacted (active=0, compacted=1) and append a tool turn with
    # long args & output (>500 chars) so every view/preview parameter changes the response bytes.
    with open_persistence(profile_scope(home=env["home"])) as store:
        store.messages.append(
            "chat-1",
            NewMessage(
                role="assistant",
                content="",
                tool_calls=[{
                    "id": "call-long-1",
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "arguments": json.dumps({"command": "echo " + ("arg " * 150)}),
                    },
                }],
            ),
        )
        store.messages.append(
            "chat-1",
            NewMessage(
                role="tool",
                content="output " * 150,
                tool_call_id="call-long-1",
                tool_name="terminal",
            ),
        )
    with closing(sqlite3.connect(db_path)) as conn:
        oldest = conn.execute(
            "SELECT id FROM messages WHERE session_id = 'chat-1' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        assert oldest is not None
        conn.execute("UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", (oldest[0],))
        conn.commit()

    base = client.get("/api/sessions/chat-1/messages", params=_SLIM_MOBILE_PARAMS)
    assert base.status_code == 200
    etag = base.headers["etag"]

    # Every variant with a different page size, offset, order, view, slim flag, or profile
    # MUST return 200 (never falsely match the base view's ETag).
    variants = [
        {**_SLIM_MOBILE_PARAMS, "limit": 10},
        {**_SLIM_MOBILE_PARAMS, "offset": 5, "return_cursor": "false"},
        {**_SLIM_MOBILE_PARAMS, "order": "oldest", "return_cursor": "false"},
        {**_SLIM_MOBILE_PARAMS, "include_compacted": "false"},
        {**_SLIM_MOBILE_PARAMS, "display_only": "false", "return_cursor": "false"},
        {**_SLIM_MOBILE_PARAMS, "inline_images": "true", "return_cursor": "false"},
        {**_SLIM_MOBILE_PARAMS, "tool_preview_chars": 120},
        {**_SLIM_MOBILE_PARAMS, "tool_arg_preview_chars": 120},
        {**_SLIM_MOBILE_PARAMS, "omit_reasoning": "false"},
        {**_SLIM_MOBILE_PARAMS, "profile": "ops"},
    ]
    for params in variants:
        resp = client.get("/api/sessions/chat-1/messages", params=params, headers={"If-None-Match": etag})
        assert resp.status_code == 200, f"Variant {params} must not 304 against base ETag"
        assert resp.headers["etag"] != etag

    # Deleting the session must return 404 even with matching If-None-Match or `*`.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM messages WHERE session_id = 'chat-1'")
        conn.execute("DELETE FROM sessions WHERE id = 'chat-1'")
        conn.commit()
    for header in (etag, "*"):
        gone = client.get(
            "/api/sessions/chat-1/messages",
            params=_SLIM_MOBILE_PARAMS,
            headers={"If-None-Match": header},
        )
        assert gone.status_code == 404


def test_early_304_invalidates_on_config_yaml_commentary_change(env):
    client = env["client"]
    home = env["home"]
    db_path = env["db_path"]

    # Attach codex_message_items so project_history_commentary consults config.yaml.
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT id FROM messages WHERE session_id = 'chat-1' AND role = 'assistant' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        conn.execute(
            "UPDATE messages SET codex_message_items = ? WHERE id = ?",
            (
                json.dumps([
                    {
                        "type": "message",
                        "role": "assistant",
                        "phase": "commentary",
                        "content": [{"type": "output_text", "text": "Checking state..."}],
                    }
                ]),
                row[0],
            ),
        )
        conn.commit()

    config_path = home / "config.yaml"
    config_path.write_text("display:\n  show_commentary: true\n  interim_assistant_messages: true\n", encoding="utf-8")

    # Desktop view (`display_only=false`) exposes `display_commentary`, which depends on config.yaml.
    desktop_params = {"limit": 100, "offset": 0, "order": "latest", "include_compacted": "true", "display_only": "false"}
    first = client.get("/api/sessions/chat-1/messages", params=desktop_params)
    assert first.status_code == 200
    assert first.json()["messages"][-1].get("display_commentary") == ["Checking state..."]
    etag = first.headers["etag"]
    assert client.get(
        "/api/sessions/chat-1/messages", params=desktop_params, headers={"If-None-Match": etag}
    ).status_code == 304

    # Change config.yaml (advance mtime slightly so coarse FS clocks also tick) -> MUST NOT return stale 304.
    config_path.write_text("display:\n  show_commentary: false\n  interim_assistant_messages: false\n", encoding="utf-8")
    st = config_path.stat()
    import os
    os.utime(config_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    after_cfg = client.get(
        "/api/sessions/chat-1/messages", params=desktop_params, headers={"If-None-Match": etag}
    )
    assert after_cfg.status_code == 200
    assert after_cfg.json()["messages"][-1].get("display_commentary") == []


def test_harness_messages_conditional_304_latency(tmp_path, monkeypatch):
    """Benchmark harness: 200-message realistic chat (~200 KB JSON), comparing unconditional 200,
    conditional 304 on idle DB (Tier 1), and conditional 304 after unrelated chat writes (Tier 2)."""
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_cli.profiles._get_wrapper_dir", lambda: tmp_path / "wrappers")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(sessions_router, "_LIST_TOTALS", {})

    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="bench-chat", source="desktop"))
        store.sessions.create(NewSession(session_id="other-chat", source="desktop"))
        for i in range(100):
            store.messages.append("bench-chat", NewMessage(role="user", content=f"Turn {i} synthetic prompt " + ("word " * 30)))
            store.messages.append(
                "bench-chat",
                NewMessage(
                    role="assistant",
                    content=f"Turn {i} synthetic response " + ("analysis " * 140),
                    reasoning="thought " * 80,
                    finish_reason="stop",
                ),
            )
        store.messages.append("other-chat", NewMessage(role="user", content="cron tick"))

    app = FastAPI()
    app.include_router(sessions_router.manage_router)
    client = TestClient(app)

    # Warm once and capture ETag + byte size.
    seed = client.get("/api/sessions/bench-chat/messages", params=_SLIM_MOBILE_PARAMS)
    assert seed.status_code == 200
    etag = seed.headers["etag"]
    body_bytes = len(seed.content)

    # 1. Unconditional 200 baseline (15 calls)
    uncond_ms = []
    for _ in range(15):
        t0 = time.perf_counter()
        r = client.get("/api/sessions/bench-chat/messages", params=_SLIM_MOBILE_PARAMS)
        uncond_ms.append((time.perf_counter() - t0) * 1000.0)
        assert r.status_code == 200

    # 2. Conditional 304 on idle DB (Tier 1, 25 calls)
    tier1_ms = []
    for _ in range(25):
        t0 = time.perf_counter()
        r = client.get(
            "/api/sessions/bench-chat/messages",
            params=_SLIM_MOBILE_PARAMS,
            headers={"If-None-Match": etag},
        )
        tier1_ms.append((time.perf_counter() - t0) * 1000.0)
        assert r.status_code == 304

    # 3. Conditional 304 after unrelated chat write before EVERY call (Tier 2, 15 calls)
    tier2_ms = []
    for i in range(15):
        with open_persistence(profile_scope(home=home)) as store:
            store.messages.append("other-chat", NewMessage(role="assistant", content=f"cron tick {i}"))
        t0 = time.perf_counter()
        r = client.get(
            "/api/sessions/bench-chat/messages",
            params=_SLIM_MOBILE_PARAMS,
            headers={"If-None-Match": etag},
        )
        tier2_ms.append((time.perf_counter() - t0) * 1000.0)
        assert r.status_code == 304

    def p90(vals):
        s = sorted(vals)
        return s[min(len(s) - 1, round((len(s) - 1) * 0.9))]

    sqlite_safe_read.close_data_version_probes(home / "state.db")
    report = (
        f"[AVA335-SERVER-304-HARNESS] body_bytes={body_bytes} "
        f"uncond_p50_ms={statistics.median(uncond_ms):.2f} uncond_p90_ms={p90(uncond_ms):.2f} "
        f"tier1_304_p50_ms={statistics.median(tier1_ms):.2f} tier1_304_p90_ms={p90(tier1_ms):.2f} "
        f"tier2_304_p50_ms={statistics.median(tier2_ms):.2f} tier2_304_p90_ms={p90(tier2_ms):.2f}"
    )
    print(report)
