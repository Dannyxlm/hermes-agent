"""Item 6: attributable stalls — per-route/method queue vs handler timing, 60s flush, and 750ms loop lag warnings."""
import json
import logging
import threading
from types import SimpleNamespace

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient


def test_route_metrics_flushes_every_minute():
    from hermes_cli import route_metrics

    assert route_metrics._SUMMARY_INTERVAL_S == 60.0


def test_http_route_records_separate_queue_and_handler_timings_content_free(monkeypatch, caplog):
    from hermes_cli import route_metrics
    from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware

    clock = [500.0]
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))

    metrics = RouteMetrics()
    app = FastAPI()

    @app.middleware("http")
    async def simulate_queue_delay(request, call_next):
        clock[0] += 0.300  # 300ms before handler enters (middleware + queue wait)
        return await call_next(request)

    # Outer middleware so its arrival timestamp precedes inner middleware + threadpool wait.
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)

    @app.get("/api/sessions")
    def list_sessions():
        clock[0] += 0.040  # 40ms inside handler
        return {"sessions": []}

    with TestClient(app) as client:
        resp = client.get("/api/sessions?secret_query=PRIVATE_SENTINEL", headers={"User-Agent": "HermesMobile/20261208"})
        assert resp.status_code == 200

    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()

    line = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"][-1]
    assert "PRIVATE_SENTINEL" not in line
    rows = json.loads(line.split("route_metrics ", 1)[1])
    row = next(r for r in rows if r["label"] == ["http", "/api/sessions", "phone", "20261208", "2xx"])
    assert row["count"] == 1
    assert row["queue_p50_ms"] == 500 and row["queue_p95_ms"] == 500 and row["queue_p99_ms"] == 500
    assert row["handler_p50_ms"] == 50 and row["handler_p95_ms"] == 50 and row["handler_p99_ms"] == 50
    assert row["p95_ms"] == 500


def test_ws_rpc_records_separate_queue_wait_and_handler_time_content_free(monkeypatch, caplog):
    from hermes_cli import route_metrics
    from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware
    from tui_gateway import server, ws

    clock = [200.0]
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))

    metrics = RouteMetrics()
    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)

    # First RPC holds the serial lane until the second frame has arrived in the WS queue.
    block_entered = threading.Event()
    release_block = threading.Event()
    orig_arrival = route_metrics.rpc_arrival_time
    arrival_count = [0]

    def _tracked_arrival():
        arrival_count[0] += 1
        t = orig_arrival()
        if arrival_count[0] == 2:
            # Second frame arrived while slow_blocker is mid-handler: advance clock and release.
            clock[0] += 0.600
            release_block.set()
        return t

    monkeypatch.setattr(ws, "rpc_arrival_time", _tracked_arrival)

    def slow_blocker(rid, params):
        block_entered.set()
        release_block.wait(timeout=2.0)
        return server._ok(rid, {"done": True})

    def fast_queued(rid, params):
        clock[0] += 0.015  # 15ms executing after dequeue
        return server._ok(rid, {"ok": True})

    monkeypatch.setitem(server._methods, "stall.block", slow_blocker)
    monkeypatch.setitem(server._methods, "stall.fast", fast_queued)
    for name in (
        "_ensure_skin_watcher", "_ensure_lease_watcher",
        "_start_backend_heartbeat_refresher", "_schedule_startup_orphan_sweep",
    ):
        monkeypatch.setattr(server, name, lambda: None)
    monkeypatch.setattr(ws, "_note_dashboard_client_activity", lambda **kw: None)

    @app.websocket("/api/ws")
    async def endpoint(socket: WebSocket):
        await ws.handle_ws(socket)

    with TestClient(app) as client:
        with client.websocket_connect("/api/ws", headers={"User-Agent": "HermesMobile/20261208"}) as socket:
            assert socket.receive_json()["method"] == "event"
            socket.send_json({"jsonrpc": "2.0", "id": "SECRET_ID_1", "method": "stall.block", "params": {"body": "SECRET_BODY"}})
            assert block_entered.wait(timeout=2.0)
            socket.send_json({"jsonrpc": "2.0", "id": "SECRET_ID_2", "method": "stall.fast", "params": {"body": "SECRET_BODY"}})
            r1 = socket.receive_json()
            r2 = socket.receive_json()
            assert r1["id"] == "SECRET_ID_1" and r2["id"] == "SECRET_ID_2"

    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    line = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"][-1]
    assert "SECRET_" not in line
    rows = {tuple(r["label"]): r for r in json.loads(line.split("route_metrics ", 1)[1])}
    block_row = rows[("rpc", "stall.block", "phone", "20261208", "success")]
    fast_row = rows[("rpc", "stall.fast", "phone", "20261208", "success")]
    assert block_row["handler_p95_ms"] == 1000
    assert fast_row["queue_p95_ms"] == 1000
    assert fast_row["handler_p95_ms"] == 25
    assert fast_row["queue_p50_ms"] == 1000 and fast_row["queue_p99_ms"] == 1000
    assert fast_row["handler_p50_ms"] == 25 and fast_row["handler_p99_ms"] == 25


def test_event_loop_lag_monitor_warns_distinctly_rate_limits_and_reschedules_first(caplog):
    from hermes_cli import route_metrics

    assert route_metrics.EVENT_LOOP_LAG_WARN_S == 0.75
    assert route_metrics.EVENT_LOOP_STALL_WARN_S == 5.0
    assert route_metrics.EVENT_LOOP_LAG_LOG_WINDOW_S == 10.0
    metrics = route_metrics.RouteMetrics()
    scheduled = []
    now = [100.0]

    class FakeLoop:
        def time(self):
            return now[0]

        def call_later(self, delay, callback, *args):
            handle = SimpleNamespace(cancelled=False)
            handle.cancel = lambda: setattr(handle, "cancelled", True)
            scheduled.append((delay, callback, args, handle))
            return handle

    loop = FakeLoop()
    log = logging.getLogger("test.event_loop_lag")
    cancel = route_metrics.install_event_loop_lag_monitor(loop, logger=log, metrics=metrics)
    assert len(scheduled) == 1

    with caplog.at_level("WARNING", logger="test.event_loop_lag"):
        # Normal tick (100ms drift < 750ms): no warning, no lag metric
        _delay, cb, args, _ = scheduled.pop(0)
        now[0] = args[0] + 0.10
        cb(*args)
        assert not caplog.records
        assert len(scheduled) == 1

        # 900ms drift (>= 750ms, < 5s): distinct 'event loop lag' message (does NOT match iso-certify 'event loop stalled')
        _delay, cb, args, _ = scheduled.pop(0)
        now[0] = args[0] + 0.90
        cb(*args)
        assert len(caplog.records) == 1
        assert "event loop lag" in caplog.records[0].message
        assert "event loop stalled" not in caplog.records[0].message

        # Two more lag events within 10s window are rate-limited (no extra WARNING), but counted for next log
        for drift in (1.10, 1.40):
            _delay, cb, args, _ = scheduled.pop(0)
            now[0] = args[0] + drift
            cb(*args)
        assert len(caplog.records) == 1

        # Advance > 10s via normal ticks, then trigger one more 0.85s lag event -> logs once with count (3 events)
        for _ in range(21):
            _delay, cb, args, _ = scheduled.pop(0)
            now[0] = args[0]
            cb(*args)
        assert len(caplog.records) == 1
        _delay, cb, args, _ = scheduled.pop(0)
        now[0] = args[0] + 0.85
        cb(*args)
        assert len(caplog.records) == 2
        assert "3 events" in caplog.records[1].message
        assert "event loop stalled" not in caplog.records[1].message

        # >= 5.0s stall keeps legacy 'event loop stalled' wording for iso-certify.py
        _delay, cb, args, _ = scheduled.pop(0)
        now[0] = args[0] + 5.5
        cb(*args)
        assert len(caplog.records) == 3
        assert "event loop stalled" in caplog.records[2].message

    cancel()

    # Reschedule must happen BEFORE logging so a logging failure never ends the chain.
    scheduled.clear()
    now[0] = 300.0

    class FailingLogger:
        def warning(self, *args, **kwargs):
            raise RuntimeError("log handler failed")

    cancel2 = route_metrics.install_event_loop_lag_monitor(loop, logger=FailingLogger(), metrics=metrics)
    _delay, cb, args, _ = scheduled.pop(0)
    now[0] = args[0] + 1.0
    try:
        cb(*args)
    except RuntimeError:
        pass
    assert len(scheduled) == 1, "monitor must reschedule before logging"
    cancel2()

    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    line = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"][-1]
    rows = json.loads(line.split("route_metrics ", 1)[1])
    assert rows[0]["label"] == ["loop", "event_loop_lag", "server", "internal", "warn"]
    assert rows[0]["count"] == 6


def test_p2_2_route_instrumentation_fails_open_warns_once_and_never_retries(monkeypatch, caplog):
    from hermes_cli import route_metrics
    from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware

    calls = [0]

    def _broken_instrument(_routes):
        calls[0] += 1
        raise RuntimeError("fastapi internals changed")

    monkeypatch.setattr(route_metrics, "_instrument_route_list", _broken_instrument)

    metrics = RouteMetrics()
    app = FastAPI()
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)

    @app.get("/api/ping")
    def ping():
        return {"ok": True}

    with caplog.at_level("WARNING", logger="hermes_cli.web_server.route_metrics"):
        with TestClient(app) as client:
            assert client.get("/api/ping", headers={"User-Agent": "HermesMobile/20261208"}).status_code == 200
            assert client.get("/api/ping", headers={"User-Agent": "HermesMobile/20261208"}).status_code == 200

    assert calls[0] == 1, "must not retry instrumentation after failing once"
    warnings = [r for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics" and r.levelno == logging.WARNING]
    assert len(warnings) == 1

    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    info_lines = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics" and r.levelno == logging.INFO]
    rows = json.loads(info_lines[-1].split("route_metrics ", 1)[1])
    row = next(r for r in rows if r["label"] == ["http", "/api/ping", "phone", "20261208", "2xx"])
    assert row["count"] == 2
    assert "queue_p50_ms" not in row and "handler_p50_ms" not in row


def test_event_loop_watchdog_250ms_captures_blocked_stack_and_stops_cleanly(caplog):
    import asyncio
    import time
    from hermes_cli import route_metrics

    assert route_metrics.EVENT_LOOP_LAG_WATCHDOG_WARN_S == 0.25
    metrics = route_metrics.RouteMetrics(role="gateway")
    log = logging.getLogger("test.event_loop_watchdog_stack")

    def _deliberate_blocking_frame():
        time.sleep(0.42)

    async def _run():
        cancel = route_metrics.install_event_loop_lag_monitor(
            asyncio.get_running_loop(),
            interval_s=0.05,
            warn_threshold_s=0.25,
            stack_cooldown_s=60.0,
            logger=log,
            metrics=metrics,
            capture_stack=True,
            role="gateway",
        )
        try:
            await asyncio.sleep(0.06)
            _deliberate_blocking_frame()
            await asyncio.sleep(0.08)
        finally:
            cancel()

    with caplog.at_level("WARNING", logger="test.event_loop_watchdog_stack"):
        asyncio.run(_run())

    messages = [r.message for r in caplog.records]
    assert any("event loop watchdog (gateway) blocked" in m and "_deliberate_blocking_frame" in m for m in messages), messages
    assert any("event loop lag" in m for m in messages), messages


def test_read_plane_logging_emits_route_metrics_to_stream_without_home_writes(tmp_path, monkeypatch):
    import io
    from hermes_cli import route_metrics, web_server_read_plane

    readonly_home = tmp_path / "ro-home"
    readonly_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(readonly_home))
    stream = io.StringIO()
    metrics_log, rp_log = web_server_read_plane._configure_read_plane_logging(stream=stream)
    try:
        assert metrics_log.level == logging.INFO
        assert rp_log.level == logging.INFO
        m = route_metrics.RouteMetrics(role="read_plane")
        m.record(("http", "/api/sessions/{session_id}/messages", "phone", "20261222", "2xx"), 18.0, 2048)
        m.emit_summary()
        rp_log.warning("event loop watchdog (read_plane) blocked 0.35s stack=test.py:1(fn)")
        output = stream.getvalue()
        assert "route_metrics" in output
        assert '"role":"read_plane"' in output
        assert "event loop watchdog (read_plane)" in output
        # Zero files created under HERMES_HOME (ProtectHome=read-only safe).
        assert list(readonly_home.iterdir()) == []
    finally:
        for log in (metrics_log, rp_log):
            log.handlers[:] = [h for h in log.handlers if not getattr(h, "_hermes_read_plane_journal", False)]
            log.propagate = True


def test_gateway_http_and_read_plane_lifespans_install_250ms_watchdog(monkeypatch):
    import asyncio
    from hermes_cli import route_metrics, web_server_app, web_server_read_plane

    installed = []
    cancelled = []

    def _fake_install(loop, **kwargs):
        installed.append(kwargs)
        return lambda: cancelled.append(kwargs.get("role"))

    monkeypatch.setattr(route_metrics, "install_event_loop_lag_monitor", _fake_install)
    monkeypatch.setattr(web_server_read_plane, "install_event_loop_lag_monitor", _fake_install)
    monkeypatch.setattr("hermes_cli.cloud_agents.machines.start_discovery", lambda _name: None)

    async def _noop_loop(*_a, **_kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(web_server_app, "run_reaper", _noop_loop)
    monkeypatch.setattr("hermes_cli.web_server._dashboard_selftest_loop", _noop_loop)

    async def _run():
        gw_app = FastAPI()
        gw_app.state.gateway_runner = object()
        async with web_server_app.http_lifespan(gw_app):
            pass

        rp_app = FastAPI()
        rp_app.state.route_metrics = route_metrics.RouteMetrics(role="read_plane")
        async with web_server_read_plane._read_plane_lifespan(rp_app):
            pass

    asyncio.run(_run())

    roles = {entry.get("role"): entry for entry in installed}
    assert set(roles) == {"gateway", "read_plane"}
    for role in ("gateway", "read_plane"):
        assert roles[role]["warn_threshold_s"] == 0.25
        assert roles[role]["capture_stack"] is True
    assert set(cancelled) == {"gateway", "read_plane"}
