"""The Webapp's gateway socket answers for the profile its ticket names, on a multiplexed gateway.

A browser tab's ``/api/ws`` reaches the gateway through the dashboard mount (``chat_ws.gateway_ws``),
not the native ticket path (``gateway/run_api.py``) that wraps the socket in ``owner_scope``. The
authority answers ``-32601`` for ``billing.state``, so the frame falls back to the legacy handler,
which reads the Nous Portal override through the socket's scope: unbound, a multiplexed gateway
refused the read (``UnscopedSecretError`` -> "no profile secret scope on a multiplexed call") and the
token went to the default Portal. ``dispatch_legacy`` binds a non-launch ticket's profile; a
launch-profile socket relies on ``gateway_ws``'s own scope.

Real ``gateway_ws``, ``handle_ws``, session authorities, legacy fallback and billing handler; only
the upgrade gate (which stamps the ticket's identity and home on the socket) and HTTP are substituted.
"""

import asyncio
import base64
import io
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _jwt(label):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join((part({"alg": "none"}), part({
        "sub": label, "scope": "inference:invoke", "exp": int(time.time()) + 3600,
    }), "fixture"))


def _home(home, label):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model:\n  provider: nous\n  default: fixture-model\n")
    (home / ".env").write_text(f"HERMES_PORTAL_BASE_URL=https://{label}-portal.invalid\n")
    (home / "auth.json").write_text(json.dumps({"version": 1, "providers": {"nous": {
        "access_token": _jwt(label), "refresh_token": f"{label}-refresh",
        "expires_at": "2999-01-01T00:00:00+00:00", "scope": "inference:invoke", "client_id": "fixture-client",
        "portal_base_url": "https://portal.nousresearch.com",
        "inference_base_url": "https://inference-api.nousresearch.com/v1",
    }}}))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """A multiplexed runner serving the launch home and profile ``b``, each with its own authority."""
    from agent import secret_scope
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from hermes_cli import auth, nous_account, nous_billing
    from tui_gateway import launch_profile_policy, server

    launch, b = tmp_path / "launch", tmp_path / "launch" / "profiles" / "b"
    _home(launch, "launch")
    _home(b, "b")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("HERMES_SHARED_AUTH_DIR", str(tmp_path / "shared-auth"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for key in ("HERMES_PORTAL_BASE_URL", "NOUS_PORTAL_BASE_URL", "NOUS_INFERENCE_BASE_URL",
                "HERMES_DEV_BILLING_FIXTURE", "HERMES_DEV_SUBSCRIPTION_FIXTURE", "HERMES_DEV_CREDITS_FIXTURE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(launch_profile_policy, "_snapshot", None)
    monkeypatch.setattr(server, "_hermes_home", str(launch))
    monkeypatch.setattr(server, "_served_profile_homes", set())
    monkeypatch.setattr(auth, "_RESOLVE_TOKEN_CACHE", {})
    monkeypatch.setattr(nous_billing, "_token_cache", {})
    nous_account.reset_nous_portal_account_info_cache()
    previous = secret_scope.is_multiplex_active()
    launch_profile_policy.activate_multi_profile_hosting()

    by_home = {}
    runner = SimpleNamespace(_draining=False, config=SimpleNamespace(multiplex_profiles=True))
    runner.session_authorities = SimpleNamespace(for_home=lambda home: by_home.get(Path(home).resolve()))
    for home in (launch, b):
        db = storage_handle(home)
        runner.session_store = SessionStore(config=GatewayConfig(), sessions_dir=home / "sessions")
        by_home[home.resolve()] = SessionAuthority(runner, profile_id=str(home), instance_id="first",
                                                   persistence=db, epoch=db.runtime.begin_epoch(instance_id="first"))
    runner.session_authority = by_home[launch.resolve()]

    portal_hits = []

    def http_edge(request):
        portal_hits.append(request.url.host)
        return httpx.Response(200, json={"paid_service_access": True})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(http_edge)}))

    def urlopen(request, *args, **kwargs):
        portal_hits.append(httpx.URL(request.full_url).host)
        response = io.BytesIO(json.dumps({"ok": True, "balanceUsd": "0", "role": "MEMBER"}).encode())
        response.status = 200
        return response
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr("hermes_cli.nous_billing.open_credentialed_url", urlopen)
    monkeypatch.setattr("hermes_cli.nous_account.open_credentialed_url", urlopen)

    from hermes_cli import mcp_startup
    from hermes_cli.web_routers import chat_ws

    async def allowed(*_a, **_k):
        return True
    monkeypatch.setattr(chat_ws, "_close_unless_sidecar_allowed", allowed)
    monkeypatch.setattr(mcp_startup, "_mcp_discovery_deferred", None)
    try:
        yield SimpleNamespace(launch=launch, b=b, authority=runner.session_authority, portal_hits=portal_hits)
    finally:
        secret_scope.set_multiplex_active(previous)


class _Socket:
    """An accepted ``/api/ws`` connection carrying what the upgrade gate stamps on a Webapp ticket."""

    def __init__(self, authority, frames, ticket_home=None):
        self.app = SimpleNamespace(state=SimpleNamespace(session_authority=authority))
        self.scope, self.client, self.closed, self.sent = {}, None, None, []
        self._hermes_auth_identity = {"user_id": "owner", "provider": "session-token"}
        self._hermes_ticket_profile_home = None if ticket_home is None else str(ticket_home)
        self._frames = [json.dumps(frame) for frame in frames]
        self._answered = asyncio.Event()

    async def accept(self, subprotocol=None):
        pass

    async def close(self, code=None):
        self.closed = code

    async def send_text(self, text):
        frame = json.loads(text)
        self.sent.append(frame)
        if frame.get("id") is not None:
            self._answered.set()

    async def receive_text(self):
        if self._frames:
            return self._frames.pop(0)
        await asyncio.wait_for(self._answered.wait(), 20)
        raise WebSocketDisconnect(1000)

    def reply(self, req_id):
        return next(frame for frame in self.sent if frame.get("id") == req_id)


def _billing_state_over_socket(gateway, ticket_home):
    from hermes_cli.web_routers import chat_ws
    ws = _Socket(gateway.authority, [{"jsonrpc": "2.0", "id": "bill", "method": "billing.state", "params": {}}],
                 ticket_home)
    gateway.portal_hits.clear()
    asyncio.run(chat_ws.gateway_ws(ws))
    assert ws.closed is None, ws.closed
    return ws.reply("bill"), list(gateway.portal_hits)


def test_billing_state_on_a_webapp_socket_reaches_its_tickets_profile_portal(gateway, caplog):
    with caplog.at_level(logging.WARNING):
        seen = [_billing_state_over_socket(gateway, home) for home in (gateway.b, gateway.launch, gateway.b)]

    for (reply, hits), label in zip(seen, ("b", "launch", "b")):
        assert reply["result"]["logged_in"] is True, reply
        assert hits and set(hits) == {f"{label}-portal.invalid"}, (label, hits)
    assert "no profile secret scope" not in caplog.text


def test_a_profile_ticket_with_no_authority_bound_is_refused_not_served_as_the_launch_profile(gateway):
    from hermes_cli.web_routers import chat_ws
    ws = _Socket(None, [{"jsonrpc": "2.0", "id": "bill", "method": "billing.state", "params": {}}], gateway.b)

    asyncio.run(chat_ws.gateway_ws(ws))

    assert ws.closed == 1013
    assert ws.sent == [] and gateway.portal_hits == []


@pytest.mark.parametrize("armed", [True, False])
def test_profile_ready_and_heartbeat_do_not_queue_behind_unrelated_workers(gateway, monkeypatch, armed):
    """A tab can attach to its profile while all default workers are busy on other requests."""
    from hermes_cli import mcp_startup
    from hermes_cli.web_routers import chat_ws

    (gateway.launch / "config.yaml").write_text("display:\n  skin: slate\n")
    (gateway.b / "config.yaml").write_text("display:\n  skin: ares\n")
    monkeypatch.setattr(mcp_startup, "_mcp_discovery_started", set())
    if armed:
        mcp_startup.defer_background_mcp_discovery(logger=logging.getLogger(), thread_name="boot", delay=None)

    async def connect():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        parked, release = asyncio.Event(), threading.Event()

        def park():
            loop.call_soon_threadsafe(parked.set)
            release.wait(15)

        starts = []

        def config_probe():
            starts.append(threading.get_ident())
            if not armed:
                # Another agent build is already reading its config under the discovery lock.
                park()
            return False

        def unrelated_work():
            if armed:
                park()
            else:
                mcp_startup.start_background_mcp_discovery(logger=logging.getLogger(), thread_name="agent")

        monkeypatch.setattr(mcp_startup, "_has_configured_mcp_servers", config_probe)
        busy = loop.run_in_executor(None, unrelated_work)
        await asyncio.wait_for(parked.wait(), 5)
        ws = _Socket(gateway.authority, [{"jsonrpc": "2.0", "id": "ping", "method": "gateway.ping"}], gateway.b)
        task = asyncio.create_task(chat_ws.gateway_ws(ws))
        try:
            await asyncio.wait_for(ws._answered.wait(), 5)
            assert not busy.done()
            assert len(starts) == 1 and starts[0] != threading.get_ident()
            assert ws.sent[0]["params"]["type"] == "gateway.ready"
            ready = ws.sent[0]["params"]["payload"]
            assert ready["session_authority"] and ready["resumed_handshake"] and ready["heartbeat"]
            assert ready["skin_profile"] == "b" and ready["skin"]["name"] == "ares"
            assert ready["profile_skins"]["default"]["name"] == "slate"
            assert ws.reply("ping")["result"] == {"ok": True}
        finally:
            release.set()
            await busy
            await asyncio.wait_for(task, 10)

    asyncio.run(connect())


@pytest.mark.asyncio
async def test_simultaneous_first_clients_leave_room_for_other_handshakes(gateway, monkeypatch):
    """A deferred start waiting for the discovery lock must occupy just one setup worker."""
    from hermes_cli import mcp_startup
    from hermes_cli.web_routers import chat_ws
    from tests.waiting import async_wait_until

    scans = []

    def configure():
        scans.append(threading.get_ident())
        return False

    lock = threading.Lock()
    monkeypatch.setattr(mcp_startup, "_mcp_discovery_lock", lock)
    monkeypatch.setattr(mcp_startup, "_mcp_discovery_started", set())
    monkeypatch.setattr(mcp_startup, "_has_configured_mcp_servers", configure)
    mcp_startup.defer_background_mcp_discovery(logger=logging.getLogger(), thread_name="boot", delay=None)
    ping = [{"jsonrpc": "2.0", "id": "ping", "method": "gateway.ping"}]
    sockets = [_Socket(gateway.authority, ping, home) for home in (gateway.launch, gateway.b) * 2]
    tasks = [asyncio.create_task(chat_ws.gateway_ws(sock)) for sock in sockets]
    try:
        # Every client sees the same armed timer before any worker can claim it.
        with lock:
            await async_wait_until(lambda: sum(sock._answered.is_set() for sock in sockets) >= len(sockets) - 1,
                                   timeout=5, what="peer handshakes during discovery")
            assert not scans
    finally:
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert len(scans) == 1 and scans[0] != threading.get_ident()
    for sock in sockets:
        assert sock.sent[0]["params"]["type"] == "gateway.ready"
        assert sock.reply("ping")["result"] == {"ok": True}
