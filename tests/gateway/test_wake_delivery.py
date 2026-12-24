"""Tests for gateway/wake.py — background wake delivery.

Two strategies:
* push-capable adapters keep the synthetic MessageEvent / handle_message path;
* the stateless API server (supports_async_delivery=False) self-POSTs
  /v1/chat/completions with the RAW session id in X-Hermes-Session-Id, so the
  wake turn resumes the REAL session instead of a parallel invisible one
  keyed by build_session_key().
"""

import asyncio

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.wake import deliver_wake, adapter_supports_push


class PushAdapter:
    """Default adapter shape — no supports_async_delivery attribute."""

    def __init__(self):
        self.handled = []

    async def handle_message(self, event):
        self.handled.append(event)


class ApiServerLikeAdapter:
    supports_async_delivery = False

    def __init__(self, host="0.0.0.0", port=0, key="test-key", model="hermes"):
        self._host = host
        self._port = port
        self._api_key = key
        self._model_name = model

    async def handle_message(self, event):  # pragma: no cover — must NOT be hit
        raise AssertionError("non-push adapter must not receive handle_message wakes")


def _source():
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="chat-1",
        chat_type="group",
    )


def test_adapter_supports_push_default_true():
    assert adapter_supports_push(PushAdapter()) is True
    assert adapter_supports_push(ApiServerLikeAdapter()) is False


async def _serve(handler):
    """Spin an in-process aiohttp server on an ephemeral loopback port."""
    from aiohttp import web

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


def test_deliver_wake_non_push_self_posts_raw_session_id(monkeypatch):
    """The self-post carries the RAW session id header + bearer auth and a
    single user message with stream=false — the exact entry point real
    gateway turns use."""
    from aiohttp import web

    seen = {}

    async def handler(request):
        seen["session_id"] = request.headers.get("X-Hermes-Session-Id")
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = await request.json()
        return web.json_response({"choices": [{"message": {"content": "ok"}}]})

    async def run():
        runner, port = await _serve(handler)
        try:
            adapter = ApiServerLikeAdapter(host="0.0.0.0", port=port, key="sekrit")
            await deliver_wake(adapter, text="task done — wake", session_id="raw-sid-42")
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert seen["session_id"] == "raw-sid-42"
    assert seen["auth"] == "Bearer sekrit"
    assert seen["body"]["stream"] is False
    assert seen["body"]["messages"] == [
        {"role": "user", "content": "task done — wake"}
    ]


def test_deliver_wake_retries_429_then_succeeds(monkeypatch):
    """HTTP 429 (max_concurrent_runs cap) is transient — retried with backoff."""
    from aiohttp import web

    import gateway.wake as wake_mod

    monkeypatch.setattr(wake_mod, "_RETRY_DELAYS_SECONDS", (0.01, 0.01, 0.01))
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return web.json_response({"error": "busy"}, status=429)
        return web.json_response({"choices": []})

    async def run():
        runner, port = await _serve(handler)
        try:
            adapter = ApiServerLikeAdapter(port=port)
            await deliver_wake(adapter, text="x", session_id="sid")
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert calls["n"] == 2


def test_persist_delegation_delivery_appends_delivery_row(tmp_path):
    """#85957: the delegation completion lands in the session transcript as a
    display_kind=async_delegation_complete delivery row (real store), and
    NO self-post / agent turn is involved."""
    from pathlib import Path

    from gateway.wake import persist_delegation_delivery
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import transcript_rows
    from tests.fixtures.storage_seed import seed_messages, seed_session

    store = open_persistence(profile_scope(home=Path(tmp_path)))
    sid = "raw-hq-sid"
    seed_session(store, sid, "api_server")
    seed_messages(store, sid, {"role": "user", "content": "please confirm before writing"},
                  {"role": "assistant", "content": "awaiting confirmation",
                   "finish_reason": "stop"})

    class DbAdapter(ApiServerLikeAdapter):
        def _ensure_store(self):
            return store

        def _store_beside(self, _db):
            return store

    evt = {
        "type": "async_delegation",
        "delegation_id": "deleg_x",
        "results": [{"status": "completed"}, {"status": "failed"}],
        "total_duration_seconds": 12.5,
    }
    try:
        asyncio.run(persist_delegation_delivery(
            DbAdapter(), text="[ASYNC DELEGATION BATCH COMPLETE — deleg_x]",
            session_id=sid, evt=evt,
        ))
        rows = transcript_rows(store, sid)
    finally:
        store.close()

    assert len(rows) == 3
    delivery = rows[-1]
    assert delivery["role"] == "user"
    assert delivery["display_kind"] == "async_delegation_complete"
    meta = delivery["display_metadata"]
    assert meta["delegation_id"] == "deleg_x"
    assert meta["task_count"] == 2
    assert meta["failed_count"] == 1
    assert meta["duration_seconds"] == 12.5


def test_persist_delegation_delivery_raises_without_db():
    """DB unavailable must RAISE so the durable claim is released for retry."""
    from gateway.wake import persist_delegation_delivery

    class NoDbAdapter(ApiServerLikeAdapter):
        def _ensure_store(self):
            return None

    with pytest.raises(RuntimeError, match="SessionDB unavailable"):
        asyncio.run(persist_delegation_delivery(
            NoDbAdapter(), text="x", session_id="sid",
        ))




def test_deliver_wake_classifies_permanent_409_permission_denied_vs_transient():
    from aiohttp import web
    from gateway.wake import WakeNotAccepted

    async def handler_perm(request):
        return web.json_response(
            {"error": {"message": "permission_denied", "type": "invalid_request_error", "code": "permission_denied"}},
            status=409,
        )

    async def handler_busy(request):
        return web.json_response(
            {"error": {"message": "busy", "type": "invalid_request_error", "code": "session_active_turn"}},
            status=409,
        )

    async def run():
        r1, p1 = await _serve(handler_perm)
        r2, p2 = await _serve(handler_busy)
        try:
            with pytest.raises(WakeNotAccepted) as exc_perm:
                await deliver_wake(ApiServerLikeAdapter(port=p1), text="watch", session_id="tui-sid")
            assert exc_perm.value.reason == "permission_denied"
            assert exc_perm.value.permanent is True

            with pytest.raises(WakeNotAccepted) as exc_busy:
                await deliver_wake(ApiServerLikeAdapter(port=p2), text="watch", session_id="api-sid")
            assert exc_busy.value.reason == "session_active_turn"
            assert exc_busy.value.permanent is False
        finally:
            await r1.cleanup()
            await r2.cleanup()

    asyncio.run(run())


def test_watch_self_post_409_permission_denied_drops_without_requeue(tmp_path):
    import queue as queue_mod
    from aiohttp import web
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.wake import WakeNotAccepted

    calls = {"n": 0}

    async def handler_perm(request):
        calls["n"] += 1
        return web.json_response(
            {"error": {"message": "permission_denied", "type": "invalid_request_error", "code": "permission_denied"}},
            status=409,
        )

    async def run():
        runner_srv, port = await _serve(handler_perm)
        try:
            gw = GatewayRunner(GatewayConfig())
            adapter = ApiServerLikeAdapter(host="127.0.0.1", port=port, key="sekrit")
            gw.adapters = {Platform.API_SERVER: adapter}
            evt = {
                "type": "watch_match",
                "event_id": "evt-409-1",
                "session_id": "proc_1",
                "origin_session_id": "20261127_135003_ee97fa",
                "platform": "api_server",
                "chat_id": "20261127_135003_ee97fa",
                "chat_type": "dm",
                "command": "tail -f log",
                "pattern": "ERR",
                "output": "ERR",
            }
            q = queue_mod.Queue()
            res = await gw._inject_watch_notification("[watch match]", evt)
            assert res is None
            assert calls["n"] == 1
            if res is False:
                gw._requeue_refused_watch_event(q, evt)
            assert q.empty(), "permanent HTTP 409 permission_denied must drop without requeuing"

            with pytest.raises(WakeNotAccepted) as raised:
                await gw._inject_watch_notification("[watch match]", dict(evt), raise_not_accepted=True)
            assert raised.value.permanent is True
            assert raised.value.reason == "permission_denied"
        finally:
            await runner_srv.cleanup()

    asyncio.run(run())


def test_completion_delivery_drops_permanent_permission_denied_without_retry(caplog):
    """Permanent 409 permission_denied in _deliver_completion_notification_scoped logs, drops claims, and returns None."""
    import logging
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.wake import WakeNotAccepted

    async def run():
        gw = GatewayRunner(GatewayConfig())
        settled = []

        async def preflight(_evt):
            return gw._CompletionClaim(proceed=True, delegation_id="del-409", claim_id="claim-1")

        async def inject_perm(_text, _evt, **_kw):
            err = WakeNotAccepted("HTTP 409 permission_denied", reason="permission_denied")
            err.permanent = True
            raise err

        async def inject_transient(_text, _evt, **_kw):
            raise WakeNotAccepted("HTTP 503 busy", reason="runtime_draining")

        gw._preflight_completion_delivery = preflight
        gw._settle_durable_claim = lambda kind, did, cid: settled.append((kind, did, cid))

        evt = {"type": "watch_match", "session_id": "proc_409", "parent_session_id": "sess_409"}
        gw._inject_watch_notification = inject_perm
        with caplog.at_level(logging.WARNING):
            res_perm = await gw._deliver_completion_notification_scoped("[result]", dict(evt))
        assert res_perm is None
        assert settled == [("drop", "del-409", "claim-1")]
        assert "Dropping completion notification for session proc_409: permanent refusal (permission_denied)" in caplog.text

        settled.clear()
        gw._inject_watch_notification = inject_transient
        res_transient = await gw._deliver_completion_notification_scoped("[result]", dict(evt))
        assert res_transient is False
        assert settled == [("defer", "del-409", "claim-1")]

    asyncio.run(run())


def test_completion_delivery_permanent_refusal_settles_receipt_and_survives_value_error(monkeypatch, caplog):
    """Permanent 409 permission_denied marks process receipt terminal and still drops claims if settle_notification raises ValueError."""
    import logging
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.wake import WakeNotAccepted
    from gateway import process_completion_delivery

    async def run():
        gw = GatewayRunner(GatewayConfig())
        settled_claims = []
        receipt_calls = []

        async def preflight(_evt):
            return gw._CompletionClaim(proceed=True, delegation_id="del-409-r", claim_id="claim-r")

        async def inject_perm(_text, _evt, **_kw):
            err = WakeNotAccepted("HTTP 409 permission_denied", reason="permission_denied")
            err.permanent = True
            raise err

        gw._preflight_completion_delivery = preflight
        gw._settle_durable_claim = lambda kind, did, cid: settled_claims.append((kind, did, cid))
        gw._inject_watch_notification = inject_perm

        evt = {"type": "watch_match", "session_id": "proc_409_r", "parent_session_id": "sess_409_r"}

        def ok_settle(ev, status, *, reason=None, **_kw):
            receipt_calls.append((ev.get("session_id"), status, reason))
            return True

        monkeypatch.setattr(process_completion_delivery, "settle_notification", ok_settle)
        res = await gw._deliver_completion_notification_scoped("[result]", dict(evt))
        assert res is None
        assert receipt_calls == [("proc_409_r", "terminal", "permission_denied")]
        assert settled_claims == [("drop", "del-409-r", "claim-r")]

        settled_claims.clear()
        caplog.clear()

        def bad_settle(_ev, _status, **_kw):
            raise ValueError("corrupt process result path")

        monkeypatch.setattr(process_completion_delivery, "settle_notification", bad_settle)
        with caplog.at_level(logging.WARNING):
            res_err = await gw._deliver_completion_notification_scoped("[result]", dict(evt))
        assert res_err is None
        assert settled_claims == [("drop", "del-409-r", "claim-r")]
        assert "Could not settle process notification receipt for proc_409_r" in caplog.text

    asyncio.run(run())
