"""Inline mobile refusals must reach the same aggregate as pooled replies."""
import json

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient

from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware
from tui_gateway import server, ws


def test_inline_mobile_scope_refusal_is_counted(monkeypatch, caplog):
    metrics = RouteMetrics()
    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)
    method = "mobile.widget.register"
    monkeypatch.setitem(server._methods, method, lambda rid, params: server._err(rid, 4400, "invalid scope"))
    assert method not in server._LONG_HANDLERS
    for name in ("_ensure_skin_watcher", "_ensure_lease_watcher", "_start_backend_heartbeat_refresher",
                 "_schedule_startup_orphan_sweep"):
        monkeypatch.setattr(server, name, lambda: None)
    monkeypatch.setattr(ws, "_note_dashboard_client_activity", lambda **kw: None)

    @app.websocket("/api/ws")
    async def endpoint(socket: WebSocket):
        await ws.handle_ws(socket)

    with TestClient(app) as client:
        with client.websocket_connect("/api/ws", headers={"User-Agent": "HermesMobile/123"}) as socket:
            assert socket.receive_json()["method"] == "event"
            socket.send_json({"jsonrpc": "2.0", "id": "PRIVATE_ID_SENTINEL", "method": method,
                              "params": {"profile": "default", "stored_session_id": "fixture",
                                         "installation_id": "fixture-installation", "connection_id": "fixture-connection",
                                         "environment": "production", "read_token": "12" * 32}})
            reply = socket.receive_text()
            assert json.loads(reply)["error"]["code"] == 4400
    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    logs = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"]
    assert logs, "the inline 4400 refusal disappeared from release-check metrics"
    rows = json.loads(logs[-1].split("route_metrics ", 1)[1])
    assert len(rows) == 1
    assert rows[0]["label"] == ["rpc", method, "phone", "123", "error"]
    assert rows[0]["count"] == 1
    assert rows[0]["bytes_total"] == len(reply.encode("utf-8"))
    assert "PRIVATE_ID_SENTINEL" not in logs[-1]


def _observe_prompt(fn, caplog):
    import asyncio
    from hermes_cli.route_metrics import rpc_dispatch_metrics
    metrics = RouteMetrics()

    async def sink(message):
        assert message["type"] == "websocket.send"

    async def app(scope, receive, send):
        with rpc_dispatch_metrics("prompt.submit", server._methods):
            reply = await fn()
            await send({"type": "websocket.send", "text": json.dumps(reply)})

    scope = {"type": "websocket", "headers": [(b"user-agent", b"HermesMobile/123")]}
    asyncio.run(RouteMetricsMiddleware(app, metrics)(scope, None, sink))
    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    report = caplog.records[-1].message
    assert "PRIVATE_SENTINEL" not in report
    row, = json.loads(report.split("route_metrics ", 1)[1])
    assert row["label"] == ["rpc", "prompt.submit", "phone", "123", "success"]
    assert row["count"] == 1
    return row["submit_stages"]


def test_legacy_submit_observes_persist_without_changing_receipt(monkeypatch, tmp_path, caplog):
    from types import SimpleNamespace
    from hermes_cli import route_metrics
    from persistence_assembly import open_persistence, profile_scope
    from tests.tui_gateway.test_submit_time_user_row import _desktop_session

    db = open_persistence(profile_scope(home=tmp_path))
    sid, key = _desktop_session(monkeypatch, db)
    clock = [0.0]
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    original = server._persist_session_row_for_submit

    def persist(*args, **kwargs):
        clock[0] += 1.5
        return original(*args, **kwargs)

    monkeypatch.setattr(server, "_persist_session_row_for_submit", persist)
    monkeypatch.setattr(server, "_start_agent_build", lambda *args: None)
    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *args: False)
    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *args, **kwargs: None)

    async def submit():
        reply = server.handle_request({"id": "PRIVATE_SENTINEL", "method": "prompt.submit", "params": {
            "session_id": sid, "text": "PRIVATE_SENTINEL"}})
        assert reply["result"]["user_row_id"] > 0
        assert db.sessions.get(key).message_count == 1
        return reply

    try:
        stages = _observe_prompt(submit, caplog)
        assert stages["persist"] == {"count": 1, "over_500_ms": 1, "p50_ms": 2500, "p95_ms": 2500}
        assert {"admission_wait", "admission", "inline_start", "invalidate", "slot", "busy_check", "rebind"} <= stages.keys()
        assert {"rebind_lock", "busy_lock"} <= stages.keys()
        assert "isolated_dispatch" not in stages
    finally:
        server._sessions.pop(sid, None)
        db.close()


def test_preempt_separates_commit_lock_wait_from_publication_join(monkeypatch, caplog):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from hermes_cli import route_metrics

    clock = [0.0]
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))

    @contextmanager
    def held_commit():
        clock[0] += 1.5
        yield

    def publish():
        clock[0] += 0.02
        session["session_key"] = "published"

    job = SimpleNamespace(
        fence=SimpleNamespace(cancel_before_commit=lambda **kw: False),
        done=SimpleNamespace(wait=publish),
    )
    session = {"history_lock": held_commit(), "_between_turns_compaction": job, "session_key": "PRIVATE_SENTINEL"}

    async def submit():
        with route_metrics.rpc_handler_timing():
            assert server._preempt_between_turns_compaction(session)
            assert session["session_key"] == "published"
        return server._ok(1, {})

    stages = _observe_prompt(submit, caplog)
    assert stages["compaction_lock"] == {"count": 1, "over_500_ms": 1, "p50_ms": 2500, "p95_ms": 2500}
    assert stages["compaction_join"]["count"] == 1
    assert stages["compaction_join"]["over_500_ms"] == 0


def test_authority_submit_observes_lock_and_write_once(monkeypatch, tmp_path, caplog):
    from hermes_cli.route_metrics import rpc_handler_timing
    from tests.gateway.test_session_authority_cancel_settlement import _authority, _submit

    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)

    async def submit():
        with rpc_handler_timing():
            receipt = await _submit(authority, "PRIVATE_SENTINEL")
        return {"id": "PRIVATE_SENTINEL", "result": {"id": receipt.admission_id}}

    with db:
        stages = _observe_prompt(submit, caplog)
        assert set(stages) == {"authority_lock", "authority_write"}
        assert all(value["count"] == 1 for value in stages.values())


def test_isolated_submit_omits_inline_stages_and_keeps_reply(monkeypatch, tmp_path, caplog):
    from persistence_assembly import open_persistence, profile_scope
    from tests.tui_gateway.test_submit_time_user_row import _desktop_session

    db = open_persistence(profile_scope(home=tmp_path))
    sid, _ = _desktop_session(monkeypatch, db)
    expected = server._ok("PRIVATE_SENTINEL", {"status": "streaming"})
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda *args: True)
    monkeypatch.setattr(server, "_dispatch_submit_isolated", lambda *args, **kwargs: expected)

    async def submit():
        reply = server.handle_request({"id": "PRIVATE_SENTINEL", "method": "prompt.submit", "params": {
            "session_id": sid, "text": "PRIVATE_SENTINEL"}})
        assert reply == expected
        return reply

    try:
        stages = _observe_prompt(submit, caplog)
        assert {"isolated_dispatch", "invalidate"} <= stages.keys()
        assert not {"persist", "inline_start"} & stages.keys()
    finally:
        server._sessions.pop(sid, None)
        db.close()



def test_canonical_methods_are_attributed_in_ws_metrics_not_unknown_method(monkeypatch, caplog):
    """Canonical RPCs absent from server._methods (e.g. client.hello / inbox.list) must be
    attributed under their own method name in RouteMetrics instead of 'unknown_method'."""
    from types import SimpleNamespace
    from tui_gateway.contracts.registry import CANONICAL_METHODS

    method = "client.hello"
    assert method in CANONICAL_METHODS and method not in server._methods

    metrics = RouteMetrics()
    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)
    for name in ("_ensure_skin_watcher", "_ensure_lease_watcher", "_start_backend_heartbeat_refresher",
                 "_schedule_startup_orphan_sweep"):
        monkeypatch.setattr(server, name, lambda: None)
    monkeypatch.setattr(ws, "_note_dashboard_client_activity", lambda **kw: None)

    async def fake_dispatch_request(authority_connection, req, req_method, transport, *, read=False):
        return {"jsonrpc": "2.0", "id": req.get("id"), "result": {"ok": True}}

    monkeypatch.setattr(ws, "_dispatch_request", fake_dispatch_request)
    monkeypatch.setattr(ws, "_authority_connection_for_ws", lambda *_a, **_kw: SimpleNamespace(
        actor=SimpleNamespace(profile_id="default", capabilities=frozenset({"session:read"})),
        authority=SimpleNamespace(profile_id="default", sessions={}),
    ), raising=False)

    @app.websocket("/api/ws")
    async def endpoint(socket: WebSocket):
        await ws.handle_ws(socket)

    with TestClient(app) as client:
        with client.websocket_connect("/api/ws", headers={"User-Agent": "HermesMobile/123"}) as socket:
            assert socket.receive_json()["method"] == "event"
            socket.send_json({"jsonrpc": "2.0", "id": "canon-1", "method": method, "params": {}})
            reply = json.loads(socket.receive_text())
            assert reply == {"jsonrpc": "2.0", "id": "canon-1", "result": {"ok": True}}

    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    logs = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"]
    assert logs
    rows = json.loads(logs[-1].split("route_metrics ", 1)[1])
    labels = [row["label"] for row in rows]
    assert ["rpc", method, "phone", "123", "success"] in labels
    assert not any(label[1] == "unknown_method" for label in labels), labels
