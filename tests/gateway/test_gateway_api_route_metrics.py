"""Primary gateway listener mounts web_server without ASGI lifespan; route_metrics must still report."""

from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest
from fastapi import FastAPI

from gateway.run_api import GatewayDashboardMount
from hermes_cli import route_metrics as rm


@pytest.mark.asyncio
async def test_gateway_dashboard_mount_starts_and_stops_route_metrics_reporter(monkeypatch, caplog):
    metrics = rm.RouteMetrics()
    app = FastAPI()
    app.add_middleware(rm.RouteMetricsMiddleware, metrics=metrics)

    @app.get("/api/ping")
    async def ping():
        return {"ok": True}

    fake_web = types.ModuleType("hermes_cli.web_server")
    fake_web.app = app
    fake_web._configure_auth_gate = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", fake_web)
    monkeypatch.setattr(rm, "_SUMMARY_INTERVAL_S", 0.02)

    runner = types.SimpleNamespace()
    state = types.SimpleNamespace(
        bound_host="127.0.0.1",
        bound_port=9120,
        auth_required=False,
        loopback_companion=None,
        trusted_public_hosts=(),
        gateway_runner=runner,
        session_authority=None,
        webapp=None,
    )
    mount = GatewayDashboardMount(runner, state)
    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        await mount.ensure()
        middlewares = rm._iter_route_metrics_middlewares(app)
        assert len(middlewares) == 1
        assert middlewares[0]._reporter is not None
        assert not middlewares[0]._reporter.done()

        metrics.record(("http", "/api/ping", "unknown", "unknown", "2xx"), 4.0, 12)
        await asyncio.sleep(0.08)
        await mount.close()

    assert middlewares[0]._reporter is None
    logs = [r.message for r in caplog.records if r.name == "hermes_cli.web_server.route_metrics"]
    assert logs, "expected periodic route_metrics summary from GatewayDashboardMount"
    rows = json.loads(logs[-1].split("route_metrics ", 1)[1])
    assert any(row["label"] == ["http", "/api/ping", "unknown", "unknown", "2xx"] for row in rows)
