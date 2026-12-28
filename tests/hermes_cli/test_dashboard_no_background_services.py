"""Verify HERMES_DASHBOARD_NO_BACKGROUND_SERVICES=1 suppresses duplicate :9119 background threads."""

import asyncio
from pathlib import Path
from types import SimpleNamespace


def test_mobile_push_disabled_when_no_background_services_set(tmp_path, monkeypatch):
    from tui_gateway import methods_mobile_push, mobile_push, server

    monkeypatch.setenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "1")
    monkeypatch.setattr(server, "_hermes_home", tmp_path, raising=False)
    assert mobile_push.service_for_home(tmp_path) is None
    assert server._mobile_push_service() is None
    assert methods_mobile_push._mobile_push_service() is None if hasattr(methods_mobile_push, "os") else True

    class FakeStore:
        remote_start_scope = "continuations"

        def __init__(self, *a, **kw):
            pass

    monkeypatch.setattr(mobile_push, "PushStore", FakeStore)
    svc = mobile_push.PushService(tmp_path / "outbox.sqlite3", SimpleNamespace(close=lambda: None))
    svc.start()
    assert svc._thread is None


def test_hosted_room_service_start_skipped_when_no_background_services_set(monkeypatch):
    from tui_gateway.hosted_room_service import HostedRoomService

    monkeypatch.setenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "1")
    started = []
    svc = HostedRoomService.__new__(HostedRoomService)
    svc.runtime = SimpleNamespace(start=lambda: started.append("start"))
    svc.start()
    assert started == []


def test_standalone_lifespan_skips_hosted_room_startup_when_disabled(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from hermes_cli import web_server, web_server_app
    from tui_gateway import methods_groups
    import tui_gateway.server as gw_server

    monkeypatch.setenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    room_calls = []
    monkeypatch.setattr(methods_groups, "start_hosted_room_service", lambda: room_calls.append("start"))
    monkeypatch.setattr(methods_groups, "stop_hosted_room_service", lambda timeout=5.0: room_calls.append("stop"))
    monkeypatch.setattr(gw_server, "install_tui_message_injector", lambda: None)
    monkeypatch.setattr(gw_server, "clear_tui_message_injector", lambda: None)
    monkeypatch.setattr(web_server, "_eager_reconcile_own_session_db", lambda: None)
    monkeypatch.setattr(web_server, "_warm_gateway_module", lambda: None)
    monkeypatch.setattr(web_server, "is_desktop_owned_backend", lambda: False)

    hold = asyncio.Event()

    async def _noop_async(*_a, **_kw):
        await hold.wait()

    monkeypatch.setattr(web_server_app, "run_reaper", _noop_async)
    monkeypatch.setattr(web_server, "_dashboard_selftest_loop", _noop_async)
    monkeypatch.setattr(web_server, "_auto_archive_ticker_loop", _noop_async)
    monkeypatch.setattr("gateway.code_skew.record_boot_fingerprint", lambda: None)
    monkeypatch.setattr("hermes_cli.free_tier_bootstrap.start_background_bootstrap", lambda: None)
    monkeypatch.setattr("hermes_cli.local_runtime.bootstrap.ensure_local_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr("hermes_cli.local_runtime.bootstrap.shutdown_local_runtime", lambda: None)

    app = FastAPI()

    async def run():
        async with web_server_app.standalone_lifespan(app):
            pass

    asyncio.run(run())
    assert room_calls == []
