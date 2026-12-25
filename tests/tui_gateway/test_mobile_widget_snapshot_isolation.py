"""U8B: Atomic RO v1+v2 snapshots, read-only runtime sidecar, failover cursor continuity, and principal ETag isolation."""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

import pytest
from starlette.requests import Request

from persistence.sqlite.conversation import mobile as sqlite_mobile
from persistence_assembly import mobile_reads, open_persistence_reader
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer, rpc  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tests.tui_gateway.test_mobile_widget_inbox import register
from tui_gateway import inbox_summaries, mobile_widget_http, mobile_widget_inbox, server, server_requests
from tui_gateway.mobile_push_payloads import Scope


def _make_request(
    path: str = "/api/mobile/widgets/snapshot",
    *,
    query: str = "",
    token: str = "",
    if_none_match: str = "",
) -> Request:
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if if_none_match:
        headers.append((b"if-none-match", if_none_match.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query.encode(),
        "headers": headers,
        "scheme": "http",
        "server": ("127.0.0.1", 9120),
    }
    return Request(scope)


def _seed_ops_chats(home: Path, count: int = 105) -> Path:
    path = home / "profiles" / "ops" / "state.db"
    with SessionDB(db_path=path) as db:
        for n in range(count):
            sid = f"chat-{n:03}"
            db.create_session(sid, "desktop")
            db.append_message(sid, "assistant", f"reply {n}", timestamp=100.0 + n)
    return path


@pytest.fixture(autouse=True)
def _clean_sidecar_publisher():
    yield
    inbox_summaries.stop_widget_attention_publisher()
    sqlite_mobile.clear_widget_signature_cache()


def test_atomic_ro_v1_no_begin_immediate_and_immediate_revocation_v1_and_v2(
    push_service, mobile_home, peer, monkeypatch
):
    """v1 uses deferred RO transaction (not BEGIN IMMEDIATE); revocation returns 401 immediately on v1 & v2."""
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_ops_chats(mobile_home, count=5)

    v1_token = "aa" * 32
    v1_install = str(uuid.uuid4())
    v1_conn = str(uuid.uuid4())
    scope = Scope("native_session", "ops", "chat-000")
    push_service.store.register(
        "fixture-owner",
        scope,
        installation_id=v1_install,
        connection_id=v1_conn,
        token="ab" * 32,
        environment="sandbox",
        kind="widget",
        read_token=v1_token,
    )
    push_service.store.start_run(scope, run_id="run-1")

    v2_params, _ = register(peer, read_token="bb" * 32)
    v2_token = v2_params["read_token"]

    # Prove v1 widget_snapshot works concurrently while a writer holds BEGIN IMMEDIATE on _db.
    with push_service.store.transaction():
        v1_resp = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(token=v1_token), service=push_service, read_plane=False, hermes_home=mobile_home
            )
        )
    assert v1_resp.status_code == 200
    v1_etag = v1_resp.headers["etag"]
    assert v1_resp.headers["cache-control"] == "no-store"
    assert json.loads(v1_resp.body)["items"][0]["run_id"] == "run-1"

    # Warm v2 and capture its ETag.
    v2_resp = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=v2_token),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    assert v2_resp.status_code == 200
    v2_etag = v2_resp.headers["etag"]

    # Revoke both tokens immediately.
    push_service.store.unregister("fixture-owner", installation_id=v1_install, connection_id=v1_conn, kind="widget")
    rpc(
        "mobile.widget.unregister",
        installation_id=v2_params["installation_id"],
        connection_id=v2_params["connection_id"],
    )

    # Both v1 and v2 MUST return 401 immediately even with previously valid If-None-Match ETags!
    v1_after = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(token=v1_token, if_none_match=v1_etag),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    assert v1_after.status_code == 401

    v2_after = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=v2_token, if_none_match=v2_etag),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    assert v2_after.status_code == 401


def test_read_plane_cannot_write_sidecar_and_erofs_is_enforced(
    push_service, mobile_home, peer, monkeypatch
):
    """Sidecar path is outside tmp/ and cache/; :9121 write attempts fail with EROFS while reads succeed RO."""
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_ops_chats(mobile_home, count=5)
    v2_params, _ = register(peer, read_token="cc" * 32)
    v2_token = v2_params["read_token"]

    sidecar_path = inbox_summaries.widget_attention_sidecar_path(mobile_home)
    assert sidecar_path == (mobile_home / "runtime" / "widget-attention.json").resolve()
    assert "tmp" not in sidecar_path.relative_to(mobile_home.resolve()).parts
    assert "cache" not in sidecar_path.relative_to(mobile_home.resolve()).parts

    # Publish from :9120 first.
    inbox_summaries.publish_widget_attention_sidecar(mobile_home)
    assert sidecar_path.is_file()

    # Simulate read-plane EROFS on any write to runtime/widget-attention.json.
    real_open = os.open

    def erofs_on_runtime(path, flags, *args, **kwargs):
        if Path(path).resolve().parent == sidecar_path.parent and (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            raise OSError(errno.EROFS, "Read-only file system", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", erofs_on_runtime)
    with pytest.raises(OSError) as exc_info:
        inbox_summaries.publish_widget_attention_sidecar(mobile_home)
    assert exc_info.value.errno == errno.EROFS

    # A failed primary publication invalidates the old file. Recover before
    # simulating the read-only process, which must never attempt a write.
    assert not sidecar_path.exists()
    monkeypatch.setattr(os, "open", real_open)
    inbox_summaries.publish_widget_attention_sidecar(mobile_home)
    monkeypatch.setattr(os, "open", erofs_on_runtime)

    # Read-plane mode never starts a publisher and serves v2 purely read-only.
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    inbox_summaries.start_widget_attention_publisher(mobile_home)
    assert inbox_summaries._PUBLISHER is None

    rp_resp = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=v2_token),
            read_plane=True,
            hermes_home=mobile_home,
        )
    )
    assert rp_resp.status_code == 200
    body = json.loads(rp_resp.body)
    assert body["profile"] == "ops"
    assert body["inbox_summary_scope"]["pending_epoch"] == server_requests.boot_id()


def test_stale_or_missing_sidecar_returns_503_and_preserves_approvals_and_v2_cursor_failover(
    push_service, mobile_home, peer, monkeypatch
):
    """Stale (>15s) or missing sidecar returns 503 on :9121; failover to :9120 preserves approvals & v2 cursor."""
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    ops_home = mobile_home / "profiles" / "ops"
    _seed_ops_chats(mobile_home, count=105)
    v2_params, _ = register(peer, read_token="dd" * 32)
    v2_token = v2_params["read_token"]

    # Register a live session on :9120 with a pending approval request.
    server._sessions["live-approval-sid"] = {
        "session_key": "chat-104",
        "profile_home": str(ops_home),
    }
    gen_before = server_requests.attention_generation()
    inbox_summaries.start_widget_attention_publisher(mobile_home, interval=60.0)
    settle = server_requests.send_async(
        "approval",
        "live-approval-sid",
        {"request_id": "req-u8b-1", "command": "rm -rf /tmp/demo", "description": "demo approval"},
        on_result=lambda _res: None,
        timeout=60.0,
    )
    try:
        # Pending-state change immediately bumped attention_generation and published sidecar.
        assert server_requests.attention_generation() > gen_before
        sidecar_data = inbox_summaries.read_widget_attention_sidecar(mobile_home)
        assert sidecar_data["boot_id"] == server_requests.boot_id()
        assert sidecar_data["attention_generation"] == server_requests.attention_generation()
        assert sidecar_data["by_home"][str(ops_home.resolve())]["chat-104"]["kind"] == "approval"

        # Page 1 served from :9121 (read-plane) sees the pending approval and returns next_cursor.
        p1_resp = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query="inbox=1", token=v2_token),
                read_plane=True,
                hermes_home=mobile_home,
            )
        )
        assert p1_resp.status_code == 200
        p1 = json.loads(p1_resp.body)
        assert len(p1["items"]) == 100
        assert p1["next_cursor"] is not None
        chat_104 = next(item for item in p1["items"] if item["session_id"] == "chat-104")
        assert chat_104["attention"]["kind"] == "approval"

        # Make sidecar stale (>15s) -> :9121 MUST return 503 for both Page 1 and Page 2!
        inbox_summaries.publish_widget_attention_sidecar(mobile_home, now=time.time() - 20.0)
        stale_p1 = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query="inbox=1", token=v2_token),
                read_plane=True,
                hermes_home=mobile_home,
            )
        )
        assert stale_p1.status_code == 503
        stale_p2 = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query=f"inbox=1&cursor={p1['next_cursor']}", token=v2_token),
                read_plane=True,
                hermes_home=mobile_home,
            )
        )
        assert stale_p2.status_code == 503

        # Missing sidecar -> :9121 MUST return 503!
        inbox_summaries.widget_attention_sidecar_path(mobile_home).unlink()
        missing_p2 = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query=f"inbox=1&cursor={p1['next_cursor']}", token=v2_token),
                read_plane=True,
                hermes_home=mobile_home,
            )
        )
        assert missing_p2.status_code == 503

        # Failover Page 2 to :9120 with cold in-process _CUTS (simulating separate process!)
        # -> MUST return 200 (never spurious 409!) with all remaining items!
        mobile_widget_inbox._CUTS.clear()
        mobile_widget_inbox._EXPIRED_CUTS.clear()
        p2_resp = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query=f"inbox=1&cursor={p1['next_cursor']}", token=v2_token),
                service=push_service,
                read_plane=False,
                hermes_home=mobile_home,
            )
        )
        assert p2_resp.status_code == 200
        p2 = json.loads(p2_resp.body)
        assert p2["revision"] == p1["revision"]
        assert p2["next_cursor"] is None
        all_ids = [item["session_id"] for item in p1["items"] + p2["items"]]
        assert len(all_ids) == len(set(all_ids)) == 106  # 105 chats + default root

        # Reverse failover: Page 1 on :9120, cold _CUTS, Page 2 on :9121 with fresh sidecar -> 200!
        inbox_summaries.publish_widget_attention_sidecar(mobile_home)
        p1_9120 = json.loads(
            asyncio.run(
                mobile_widget_http.widget_snapshot_response(
                    _make_request(query="inbox=1", token=v2_token),
                    service=push_service,
                    read_plane=False,
                    hermes_home=mobile_home,
                )
            ).body
        )
        mobile_widget_inbox._CUTS.clear()
        mobile_widget_inbox._EXPIRED_CUTS.clear()
        p2_9121 = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query=f"inbox=1&cursor={p1_9120['next_cursor']}", token=v2_token),
                read_plane=True,
                hermes_home=mobile_home,
            )
        )
        assert p2_9121.status_code == 200
        assert json.loads(p2_9121.body)["revision"] == p1_9120["revision"]
    finally:
        settle("cancelled")
        server._sessions.pop("live-approval-sid", None)


def test_etag_and_swr_isolation_between_two_principals(push_service, mobile_home, peer, monkeypatch):
    """Two principals never share ETags or 304 responses; same principal gets 304 when unchanged."""
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_ops_chats(mobile_home, count=5)

    # Register Principal A and Principal B on the exact same profile ("ops").
    token_a = "11" * 32
    token_b = "22" * 32
    ops_home = str((mobile_home / "profiles" / "ops").resolve())
    push_service.store.register_widget_inbox(
        "principal-a",
        installation_id=str(uuid.uuid4()),
        connection_id=str(uuid.uuid4()),
        profile="ops",
        home=ops_home,
        token=token_a,
    )
    push_service.store.register_widget_inbox(
        "principal-b",
        installation_id=str(uuid.uuid4()),
        connection_id=str(uuid.uuid4()),
        profile="ops",
        home=ops_home,
        token=token_b,
    )

    resp_a = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=token_a),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    resp_b = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=token_b),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    assert resp_a.status_code == 200 and resp_b.status_code == 200
    etag_a = resp_a.headers["etag"]
    etag_b = resp_b.headers["etag"]
    assert etag_a != etag_b

    # Principal A revalidating with its own ETag, wildcard *, or multi-ETag list -> 304 Not Modified.
    for inm in (etag_a, "*", f'"other-etag", {etag_a}'):
        reval_a = asyncio.run(
            mobile_widget_http.widget_snapshot_response(
                _make_request(query="inbox=1", token=token_a, if_none_match=inm),
                service=push_service,
                read_plane=False,
                hermes_home=mobile_home,
            )
        )
        assert reval_a.status_code == 304, inm
        assert reval_a.headers["etag"] == etag_a
        assert reval_a.headers["cache-control"] == "no-store"

    # Principal B sending Principal A's ETag -> MUST NOT get 304; gets 200 with Principal B's own body & ETag.
    cross_b = asyncio.run(
        mobile_widget_http.widget_snapshot_response(
            _make_request(query="inbox=1", token=token_b, if_none_match=etag_a),
            service=push_service,
            read_plane=False,
            hermes_home=mobile_home,
        )
    )
    assert cross_b.status_code == 200
    assert cross_b.headers["etag"] == etag_b
    assert json.loads(cross_b.body)["grant_id"] == json.loads(resp_b.body)["grant_id"]


def test_incremental_widget_signature_uses_data_version_and_only_scans_dirty_sessions(mobile_home, monkeypatch):
    """Tracked data_version avoids full 5,321x2 scans on unchanged stores and single-session appends."""
    path = _seed_ops_chats(mobile_home, count=20)
    sqlite_mobile.clear_widget_signature_cache(path)

    fetched_batches: list[list[str]] = []
    real_fetch = sqlite_mobile._fetch_message_stats_for_sessions

    def spy_fetch(holder, session_ids):
        fetched_batches.append(list(session_ids))
        return real_fetch(holder, session_ids)

    monkeypatch.setattr(sqlite_mobile, "_fetch_message_stats_for_sessions", spy_fetch)

    # Cold read fetches all sessions once.
    with open_persistence_reader(path) as db:
        sig1 = mobile_reads(db).widget_signature()
    assert len(fetched_batches) == 1
    assert len(fetched_batches[0]) >= 20

    # Unchanged DB hits data_version cache -> 0 message-stats fetches.
    with open_persistence_reader(path) as db:
        sig2 = mobile_reads(db).widget_signature()
    assert sig2 == sig1
    assert len(fetched_batches) == 1

    # Metadata-only session update (title) -> 0 message-stats fetches.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE sessions SET title='Renamed' WHERE id='chat-005'")
        conn.commit()
    with open_persistence_reader(path) as db:
        sig3 = mobile_reads(db).widget_signature()
    assert sig3 != sig1
    assert len(fetched_batches) == 1

    # Single-session message append -> fetches message stats ONLY for that 1 session!
    with SessionDB(db_path=path) as writer:
        writer.append_message("chat-007", "assistant", "fresh incremental reply", timestamp=9999.0)
    with open_persistence_reader(path) as db:
        sig4 = mobile_reads(db).widget_signature()
    assert sig4 != sig3
    assert len(fetched_batches) == 2
    assert fetched_batches[1] == ["chat-007"]

    # In-place message update (same COUNT/MAX(id)/timestamp, e.g., compaction or finish_reason flip
    # with bumped transcript_revision) -> refreshes ONLY that session's reply stats!
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE messages SET finish_reason='tool_calls' WHERE session_id='chat-007' AND timestamp=9999.0"
        )
        conn.execute(
            "UPDATE sessions SET transcript_revision=COALESCE(transcript_revision, 0) + 1 WHERE id='chat-007'"
        )
        conn.commit()
    with open_persistence_reader(path) as db:
        sig5 = mobile_reads(db).widget_signature()
    assert sig5 != sig4
    assert len(fetched_batches) == 3
    assert fetched_batches[2] == ["chat-007"]
    row_007_before = next(r for r in sig4 if r[0] == "chat-007")
    row_007_after = next(r for r in sig5 if r[0] == "chat-007")
    assert row_007_after[-2] != row_007_before[-2]
