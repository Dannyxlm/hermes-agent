"""Ava 3.23 O2 / L10: Server-Timing, RPC server_ms, slow phone RPC log, orphan reap, resume mode, and push alert audit."""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.tui_gateway.test_mobile_push import Sender
from tui_gateway import server
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import AlertPreview
from tui_gateway.mobile_push_provider import DeliveryResult
from tui_gateway.transport import bind_transport, reset_transport


_SERVER_TIMING_RE = re.compile(r"^hermes;dur=\d+\.\d{2}$")


def test_server_timing_emitted_only_for_in_scope_authenticated_routes(monkeypatch):
    from hermes_cli import route_metrics
    from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware

    clock = [100.0]
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))

    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=RouteMetrics())

    @app.get("/api/sessions/{session_id}/messages")
    def messages(session_id: str):
        clock[0] += 0.0425
        return {"messages": []}

    @app.get("/api/profiles/sessions")
    def profile_sessions():
        clock[0] += 0.015
        return {"sessions": []}

    @app.post("/api/auth/ws-ticket")
    def ws_ticket():
        clock[0] += 0.005
        return {"ticket": "t"}

    @app.get("/api/plugins/cloudseed_mobile/session-activity")
    def activity():
        clock[0] += 0.020
        return {"ok": True}

    @app.get("/api/sessions/{session_id}/unauthorized")
    def unauth(session_id: str):
        raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/static/app.js")
    def static_asset():
        return {"ok": True}

    with TestClient(app) as client:
        r_msg = client.get("/api/sessions/SECRET_SID/messages?secret=SECRET_QUERY")
        assert r_msg.status_code == 200
        st = r_msg.headers.get("server-timing")
        assert st is not None and _SERVER_TIMING_RE.fullmatch(st), st
        assert st == "hermes;dur=42.50"
        assert "SECRET_" not in st

        for method, path in (
            ("GET", "/api/profiles/sessions"),
            ("POST", "/api/auth/ws-ticket"),
            ("GET", "/api/plugins/cloudseed_mobile/session-activity"),
        ):
            resp = client.request(method, path)
            assert resp.status_code == 200
            header = resp.headers.get("server-timing")
            assert header is not None and _SERVER_TIMING_RE.fullmatch(header), (path, header)

        # 401 and out-of-scope/unmatched routes do not receive Server-Timing.
        assert "server-timing" not in client.get("/api/sessions/x/unauthorized").headers
        assert "server-timing" not in client.get("/static/app.js").headers
        assert "server-timing" not in client.get("/api/nonexistent").headers


def test_slow_phone_rpc_log_and_server_ms_over_real_ws_dispatch(tmp_path, monkeypatch, caplog):
    from hermes_cli import route_metrics
    from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware
    from tui_gateway import ws

    clock = [1000.0]
    fake_time = SimpleNamespace(perf_counter=lambda: clock[0])
    monkeypatch.setattr(route_metrics, "time", fake_time)

    # Set up an isolated temp profile DB with one stored session.
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="20261208_120000_abcdef", source="desktop"))
        store.messages.append("20261208_120000_abcdef", NewMessage(role="user", content="hello"))
        store.messages.append("20261208_120000_abcdef", NewMessage(role="assistant", content="world"))
    launch_store = open_persistence(profile_scope(home=home), eager=True)
    monkeypatch.setattr(server, "_get_db", lambda: launch_store)

    def _fast_hydration(sid, key, db, *, close_db=False, tip_only=False, model_history_only=False, persistence=None):
        if close_db and db is not None:
            db.close()
        server._sessions[sid]["resume_hydrating"] = False
        server._sessions[sid]["resume_history_ready"].set()

    monkeypatch.setattr(server, "_schedule_resume_hydration", _fast_hydration)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    for name in (
        "_ensure_skin_watcher", "_ensure_lease_watcher",
        "_start_backend_heartbeat_refresher", "_schedule_startup_orphan_sweep",
        "_start_cache_expiry_compactor",
    ):
        monkeypatch.setattr(server, name, lambda: None)
    monkeypatch.setattr(ws, "_note_dashboard_client_activity", lambda **kw: None)

    # Slow down real session.resume (which runs in _LONG_HANDLERS pool!) by 650ms,
    # and slow down session.events.since (inline) by 520ms.
    orig_resume = server._methods["session.resume"]
    orig_events_since = server._methods["session.events.since"]

    def timed_resume(rid, params):
        clock[0] += 0.650
        return orig_resume(rid, params)

    def timed_events_since(rid, params):
        clock[0] += 0.520
        return orig_events_since(rid, params)

    monkeypatch.setitem(server._methods, "session.resume", timed_resume)
    monkeypatch.setitem(server._methods, "session.events.since", timed_events_since)

    metrics = RouteMetrics()
    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)

    @app.websocket("/api/ws")
    async def endpoint(socket: WebSocket):
        await ws.handle_ws(socket)

    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.web_server.route_metrics"):
            with TestClient(app) as client:
                # 1. Trusted phone surface: slow pool-dispatched session.resume + slow inline events.since + unknown method
                with client.websocket_connect("/api/ws", headers={"User-Agent": "HermesMobile/2026120801"}) as sock:
                    assert sock.receive_json()["method"] == "event"
                    sock.send_json({
                        "jsonrpc": "2.0", "id": "SECRET_REQ_1", "method": "session.resume",
                        "params": {"session_id": "20261208_120000_abcdef", "defer_history": True, "omit_messages": True},
                    })
                    res_resume = sock.receive_json()
                    assert "result" in res_resume, res_resume
                    assert isinstance(res_resume.get("server_ms"), (int, float))
                    assert math.isfinite(res_resume["server_ms"]) and res_resume["server_ms"] >= 650.0
                    runtime_sid = res_resume["result"]["session_id"]

                    sock.send_json({
                        "jsonrpc": "2.0", "id": "SECRET_REQ_2", "method": "session.events.since",
                        "params": {"session_id": runtime_sid, "last_seen": 0},
                    })
                    res_events = sock.receive_json()
                    assert "result" in res_events, res_events
                    assert isinstance(res_events.get("server_ms"), (int, float))
                    assert math.isfinite(res_events["server_ms"]) and res_events["server_ms"] >= 520.0

                    # Unrelated RPC does not get server_ms and fast call (<= 500ms) is not slow-logged.
                    sock.send_json({"jsonrpc": "2.0", "id": "SECRET_PING", "method": "ping", "params": {}})
                    res_ping = sock.receive_json()
                    assert res_ping["result"] == {"pong": True}
                    assert "server_ms" not in res_ping

                    # Unknown method returns -32601 cleanly and never leaks arbitrary method name into logs/metrics.
                    def _slow_unknown_arrival():
                        t = clock[0]
                        clock[0] += 0.700
                        return t

                    monkeypatch.setattr(ws, "rpc_arrival_time", _slow_unknown_arrival)
                    sock.send_json({
                        "jsonrpc": "2.0", "id": "SECRET_UNK", "method": "evil.SECRET_METHOD_NAME",
                        "params": {"secret": "SECRET_PARAM"},
                    })
                    res_unk = sock.receive_json()
                    assert res_unk["error"]["code"] == -32601
                    assert "server_ms" not in res_unk

                # 2. Desktop / non-phone surface: slow session.resume MUST NOT emit slow phone rpc log.
                phone_slow_before = len([r for r in caplog.records if "slow phone rpc" in r.message])
                with client.websocket_connect(
                    "/api/ws",
                    headers={"User-Agent": "Mozilla/5.0 Hermes/1.2.3 Electron/44.0.0", "X-Client": "phone"},
                ) as sock:
                    assert sock.receive_json()["method"] == "event"
                    sock.send_json({
                        "jsonrpc": "2.0", "id": "DESKTOP_1", "method": "session.resume",
                        "params": {"session_id": "20261208_120000_abcdef", "defer_history": True, "omit_messages": True},
                    })
                    res_desktop = sock.receive_json()
                    assert "result" in res_desktop

                phone_slow_after = [r.message for r in caplog.records if "slow phone rpc" in r.message]
                assert len(phone_slow_after) == phone_slow_before
                assert any("method=session.resume " in msg and "queue_ms=" in msg and "handler_ms=" in msg for msg in phone_slow_after)
                assert any("method=session.events.since " in msg and "queue_ms=" in msg and "handler_ms=" in msg for msg in phone_slow_after)
                assert any("method=unknown_method " in msg for msg in phone_slow_after)
                joined = "\n".join(phone_slow_after)
                for forbidden in ("SECRET_", "20261208_120000_abcdef", "127.0.0.1", "/api/ws", "evil."):
                    assert forbidden not in joined
    finally:
        launch_store.close()


def test_orphan_reap_logs_unattributed_non_running_reaps_without_session_ids(monkeypatch, caplog):
    done = threading.Event()
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_pending_ws_reaps", {})
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)

    orig_teardown = server._teardown_popped_session

    def _track_teardown(session, *, end_reason="ws_orphan_reap"):
        try:
            return orig_teardown(session, end_reason=end_reason)
        finally:
            done.set()

    monkeypatch.setattr(server, "_teardown_popped_session", _track_teardown)

    secret_sid = "SECRET_RUNTIME_SID_999"
    secret_key = "20261208_130000_secretkey"
    server._sessions[secret_sid] = {
        "session_key": secret_key,
        "transport": server._detached_ws_transport,
        "running": False,
        "history_lock": threading.Lock(),
        "viewers": {},
        "agent": None,
        # Spoofed arbitrary client label must not pass through.
        "_ws_orphan_client": "attacker_label",
    }

    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        server._schedule_ws_orphan_reap(secret_sid, delay_s=0.01)
        assert done.wait(timeout=5.0), "orphan reap did not fire"

    reap_lines = [r.message for r in caplog.records if r.message.startswith("ws_orphan_reap ")]
    assert len(reap_lines) == 1
    line = reap_lines[0]
    assert "client=unknown" in line
    assert "interrupted=false" in line
    assert "grace_s=" in line and "parked_ms=" in line
    for forbidden in (secret_sid, secret_key, "attacker_label"):
        assert forbidden not in line


def test_orphan_reap_attributes_trusted_phone_disconnect_without_session_id(monkeypatch, caplog):
    done = threading.Event()
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_pending_ws_reaps", {})
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server, "_teardown_popped_session", lambda s, **kw: (done.set(), 1)[1])

    class PhonePeer:
        client = "phone"
        closed = False

        def write(self, frame):
            return True

        def close(self):
            self.closed = True

    peer = PhonePeer()
    secret_sid = "SECRET_PHONE_SID"
    server._sessions[secret_sid] = {
        "session_key": "20261208_140000_phonekey",
        "transport": peer,
        "running": False,
        "close_on_disconnect": False,
        "history_lock": threading.Lock(),
        "viewers": {peer: time.time()},
        "agent": None,
    }

    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        reaped, detached = server._close_sessions_for_transport(peer)
        assert (reaped, detached) == (0, 1)
        assert done.wait(timeout=5.0), "phone orphan reap did not fire"

    reap_lines = [r.message for r in caplog.records if r.message.startswith("ws_orphan_reap ")]
    assert len(reap_lines) == 1
    assert "client=phone" in reap_lines[0]
    assert "interrupted=false" in reap_lines[0]
    assert secret_sid not in reap_lines[0]
    assert "20261208_140000_phonekey" not in reap_lines[0]


def test_session_resume_logs_cold_and_live_durations_without_session_ids(tmp_path, monkeypatch, caplog):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    secret_stored = "20261208_150000_resumekey"
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id=secret_stored, source="desktop"))
        store.messages.append(secret_stored, NewMessage(role="user", content="hi"))
    launch_store = open_persistence(profile_scope(home=home), eager=True)
    monkeypatch.setattr(server, "_get_db", lambda: launch_store)

    def _fast_hydration(sid, key, db, *, close_db=False, tip_only=False, model_history_only=False, persistence=None):
        if close_db and db is not None:
            db.close()
        server._sessions[sid]["resume_hydrating"] = False
        server._sessions[sid]["resume_history_ready"].set()

    monkeypatch.setattr(server, "_schedule_resume_hydration", _fast_hydration)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)

    class TrustedPhone:
        client = "phone"
        closed = False

        def write(self, frame):
            return True

        def close(self):
            pass

    token = bind_transport(TrustedPhone())
    try:
        with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
            cold = server.handle_request({
                "id": "r-cold", "method": "session.resume",
                "params": {"session_id": secret_stored, "defer_history": True, "omit_messages": True},
            })
            assert "result" in cold and isinstance(cold.get("server_ms"), (int, float))
            runtime_sid = cold["result"]["session_id"]

            live = server.handle_request({
                "id": "r-live", "method": "session.resume",
                "params": {"session_id": secret_stored, "defer_history": True, "omit_messages": True},
            })
            assert "result" in live and live["result"]["session_id"] == runtime_sid
            assert isinstance(live.get("server_ms"), (int, float))

        resume_lines = [r.message for r in caplog.records if r.message.startswith("session_resume ")]
        assert len(resume_lines) == 2
        assert "mode=cold" in resume_lines[0] and "client=phone" in resume_lines[0] and "duration_ms=" in resume_lines[0]
        assert "mode=live" in resume_lines[1] and "client=phone" in resume_lines[1] and "duration_ms=" in resume_lines[1]
        for line in resume_lines:
            assert secret_stored not in line
            assert runtime_sid not in line
    finally:
        reset_transport(token)
        launch_store.close()


@pytest.mark.parametrize(
    "outcome,reason,expected_status",
    [
        ("accepted", "", "success"),
        ("retry", "transport", "transient_failure"),
        ("invalid", "token_invalid", "invalid_token"),
        ("failed", "provider_rejected", "rejected"),
        ("failed", "invalid_channel", "local_failure"),
    ],
)
def test_mobile_push_alert_audit_log_is_strictly_content_free(tmp_path, caplog, outcome, reason, expected_status):
    now = [1_800_000_000.0]
    sender = Sender()
    sender.result = DeliveryResult(outcome, reason)
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope("native", "ops", "SECRET_SESSION_ROOT")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    token_hex = "ab" * 32
    try:
        service.register("SECRET_PRINCIPAL", scope, **ids, token=token_hex, environment="production", preview_enabled=True)
        run = service.start_run(scope)
        now[0] += 5
        preview = AlertPreview(title="SECRET_TITLE", reply="SECRET_REPLY_BODY", reply_row_id=4219)
        service.record(scope, run["run_id"], "SECRET_EVENT_ID", "complete", preview=preview)
        with caplog.at_level(logging.INFO, logger="tui_gateway.mobile_push"):
            assert service.drain_once() == 1
        lines = [r.message for r in caplog.records if r.message.startswith("mobile_push_alert ")]
        assert len(lines) == 1
        expected_scope_hash = hashlib.sha256(scope.key.encode("utf-8")).hexdigest()[:16]
        assert lines[0] == (
            f"mobile_push_alert scope={expected_scope_hash} reply_row_id=4219 "
            f"content_available=true provider_status={expected_status}"
        )
        for forbidden in (
            "SECRET_", token_hex, ids["installation_id"], ids["connection_id"],
            run["run_id"], scope.key,
        ):
            assert forbidden not in lines[0]
    finally:
        service.close()


def test_mobile_push_alert_audit_handles_missing_reply_row_and_skips_live_activity(tmp_path, caplog):
    now = [1_800_000_000.0]
    sender = Sender()
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope("native", "ops", "session-root")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register("principal", scope, **ids, token="cd" * 32, environment="production")
        run = service.start_run(scope)
        service.register(
            "principal", scope, **ids, token="ef" * 32, environment="production",
            kind="activity", activity_id="act-1", run_id=run["run_id"],
        )
        now[0] += 5
        service.record(scope, run["run_id"], "ask-1", "waitingForApproval")
        with caplog.at_level(logging.INFO, logger="tui_gateway.mobile_push"):
            service.drain_once()
        lines = [r.message for r in caplog.records if r.message.startswith("mobile_push_alert ")]
        # Only the alert logs mobile_push_alert, never the Live Activity update.
        assert len(lines) == 1
        assert "reply_row_id=none content_available=false provider_status=success" in lines[0]
    finally:
        service.close()
