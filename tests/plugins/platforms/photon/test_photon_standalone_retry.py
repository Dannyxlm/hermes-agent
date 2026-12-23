"""Photon standalone & live ambiguous-dispatch safety tests (Track 4 Unit 3).

Covers Astra P0-1 and Fable P0-2/P1-6:
- Ambiguous /send-richlink failure (HTTP 500, ok:false, ReadTimeout, generic RuntimeError) with a
  WORKING /send plain endpoint MUST execute ONLY ONE HTTP call, NEVER fall through to plain /send,
  and surface an explicit uncertain result (delivery_state == UNCERTAIN, retryable != True).
- Affirmative pre-send rejection (HTTP 404/400 unsupported richlink) MAY fall back to /send.
- Missing/dead sidecar PID and pre-send ConnectError prove nothing_sent=True (NONE, sidecar_unavailable).
- Text accepted followed by attachment failure returns PARTIAL (never replayed).
- Split-chunk partial failure retains PARTIAL protection in gateway/outbound/send.py.
- Live DeliveryRouter carries delivery_uncertain so _deliver_result never falls through to standalone.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from gateway.config import Platform, PlatformConfig
from gateway.delivery import DeliveryRouter, DeliverySendError, DeliveryTarget, DeliveryTransport
from gateway.outbound.send import _send_chunks
from gateway.platforms._shared import NONE, PARTIAL, UNCERTAIN, delivery_state
from plugins.platforms.photon import adapter as photon_adapter
from plugins.platforms.photon.adapter import PhotonAdapter, PhotonSidecarError

_URL = "https://cloudseed.co/report"


class _StubResponse:
    def __init__(self, status_code: int, payload: dict[str, Any], text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or str(payload)

    def json(self) -> dict[str, Any]:
        return dict(self._payload)


def _install_fake_httpx(monkeypatch: pytest.MonkeyPatch, handler):
    posted: list[tuple[str, dict[str, Any]]] = []

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict[str, Any], headers=None):
            posted.append((url, json))
            return await handler(url, json)

    monkeypatch.setattr(photon_adapter.httpx, "AsyncClient", _FakeAsyncClient)
    return posted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,rich_behavior",
    [
        ("http_500", lambda: _StubResponse(500, {"ok": False, "error": "upstream error"})),
        ("ok_false_200", lambda: _StubResponse(200, {"ok": False, "error": "ack lost"})),
        ("read_timeout", lambda: (_ for _ in ()).throw(httpx.ReadTimeout("timed out after send"))),
    ],
)
async def test_standalone_ambiguous_richlink_failure_never_falls_back_to_working_plain_send(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    rich_behavior,
) -> None:
    """Astra P0-1 regression: ambiguous /send-richlink failure with a WORKING /send must make 1 POST only."""
    monkeypatch.setenv("PHOTON_SIDECAR_TOKEN", "tok-test")

    async def _handler(url: str, body: dict[str, Any]):
        if url.endswith("/send-richlink"):
            return rich_behavior()
        if url.endswith("/send"):
            return _StubResponse(200, {"ok": True, "messageId": "plain-duplicate"})
        raise AssertionError(f"Unexpected URL {url}")

    posted = _install_fake_httpx(monkeypatch, _handler)
    cfg = PlatformConfig(enabled=True, token="", extra={})

    res = await photon_adapter._standalone_send(cfg, "+15551234567", _URL)

    assert len(posted) == 1, f"{case_name}: plain /send fallback fired duplicate POST: {posted}"
    assert posted[0][0].endswith("/send-richlink")
    assert res.get("error")
    assert delivery_state(res) == UNCERTAIN
    assert res.get("retryable") is not True


@pytest.mark.asyncio
async def test_standalone_richlink_404_pre_send_rejection_allows_plain_fallback_and_connect_error_stays_uncertain_once_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """404 pre-send rejection allows fallback; if /send then hits ConnectError after sidecar was reached, do NOT mark NONE."""
    monkeypatch.setenv("PHOTON_SIDECAR_TOKEN", "tok-test")

    # Case 1: 404 on /send-richlink + working /send succeeds cleanly.
    async def _handler_ok(url: str, body: dict[str, Any]):
        if url.endswith("/send-richlink"):
            return _StubResponse(404, {"ok": False, "error": "not found"})
        return _StubResponse(200, {"ok": True, "messageId": "plain-ok"})

    posted_ok = _install_fake_httpx(monkeypatch, _handler_ok)
    cfg = PlatformConfig(enabled=True, token="", extra={})
    res_ok = await photon_adapter._standalone_send(cfg, "+15551234567", _URL)
    assert res_ok.get("success") is True
    assert res_ok.get("message_id") == "plain-ok"
    assert [u.rsplit("/", 1)[-1] for u, _ in posted_ok] == ["send-richlink", "send"]

    # Case 2: 404 reached sidecar, then /send raises ConnectError -> any_request_reached_sidecar is True -> NOT NONE!
    async def _handler_conn_err(url: str, body: dict[str, Any]):
        if url.endswith("/send-richlink"):
            return _StubResponse(404, {"ok": False, "error": "not found"})
        raise httpx.ConnectError("connection refused on /send")

    _install_fake_httpx(monkeypatch, _handler_conn_err)
    res_err = await photon_adapter._standalone_send(cfg, "+15551234567", _URL)
    assert res_err.get("error")
    assert delivery_state(res_err) == UNCERTAIN
    assert res_err.get("retryable") is not True


@pytest.mark.asyncio
async def test_standalone_missing_sidecar_and_first_post_connect_error_prove_nothing_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing/dead sidecar record and first-attempt ConnectError both yield NONE + sidecar_unavailable."""
    cfg = PlatformConfig(enabled=True, token="", extra={})

    # 1. Missing sidecar record
    monkeypatch.delenv("PHOTON_SIDECAR_TOKEN", raising=False)
    monkeypatch.setattr(photon_adapter, "_read_runtime_record", lambda: None)
    res_missing = await photon_adapter._standalone_send(cfg, "+15551234567", "hello")
    assert delivery_state(res_missing) == NONE
    assert res_missing.get("retryable") is True
    assert res_missing.get("error_class") == "sidecar_unavailable"

    # 2. Dead sidecar PID in record
    monkeypatch.setattr(photon_adapter, "_read_runtime_record", lambda: {"token": "t", "port": 8789, "pid": 999999})
    monkeypatch.setattr(photon_adapter, "_sidecar_pid_alive", lambda _pid: False)
    res_dead = await photon_adapter._standalone_send(cfg, "+15551234567", "hello")
    assert delivery_state(res_dead) == NONE
    assert res_dead.get("error_class") == "sidecar_unavailable"

    # 3. Pre-send ConnectError on very first POST
    monkeypatch.setenv("PHOTON_SIDECAR_TOKEN", "tok-test")

    async def _conn_refused(url: str, body: dict[str, Any]):
        raise httpx.ConnectError("sidecar restarting")

    _install_fake_httpx(monkeypatch, _conn_refused)
    res_conn = await photon_adapter._standalone_send(cfg, "+15551234567", "hello")
    assert delivery_state(res_conn) == NONE
    assert res_conn.get("retryable") is True
    assert res_conn.get("error_class") == "sidecar_unavailable"


@pytest.mark.asyncio
async def test_standalone_text_landed_then_attachment_failure_is_partial_and_never_replayed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Astra P0-1: text accepted then attachment ConnectError MUST return PARTIAL (not NONE/retryable)."""
    monkeypatch.setenv("PHOTON_SIDECAR_TOKEN", "tok-test")
    att_file = tmp_path / "chart.png"
    att_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(photon_adapter.BasePlatformAdapter, "validate_media_delivery_path", staticmethod(lambda p: str(att_file)))

    async def _handler(url: str, body: dict[str, Any]):
        if url.endswith("/send"):
            return _StubResponse(200, {"ok": True, "messageId": "msg-text-1"})
        if url.endswith("/send-attachment"):
            raise httpx.ConnectError("sidecar dropped before attachment")
        raise AssertionError(url)

    _install_fake_httpx(monkeypatch, _handler)
    cfg = PlatformConfig(enabled=True, token="", extra={})
    res = await photon_adapter._standalone_send(
        cfg, "+15551234567", "Report attached", media_files=[(str(att_file), False)]
    )
    assert res.get("error")
    assert delivery_state(res) == PARTIAL
    assert res.get("retryable") is not True
    assert res.get("delivered_message_ids") == ["msg-text-1"]


@pytest.mark.asyncio
async def test_split_payload_partial_failure_retains_partial_protection() -> None:
    """Chunk 1 lands, chunk 2 fails pre-send -> _send_chunks preserves PARTIAL and strips retryable."""
    attempts = 0

    async def _send_one(chunk: str, is_last: bool) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"success": True, "message_id": "chunk-1"}
        return {"error": "connect refused", "retryable": True, "delivery": "none"}

    res = await _send_chunks(["part 1", "part 2"], _send_one)
    assert delivery_state(res) == PARTIAL
    assert res.get("retryable") is not True
    assert res.get("delivered_message_ids") == ["chunk-1"]


@pytest.mark.asyncio
async def test_live_adapter_ambiguous_richlink_failure_refuses_plain_fallback_and_router_marks_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live PhotonAdapter + DeliveryRouter: HTTP 500 on /send-richlink makes 1 call and raises uncertain DeliverySendError."""
    monkeypatch.setenv("PHOTON_PROJECT_ID", "proj")
    monkeypatch.setenv("PHOTON_PROJECT_SECRET", "sec")
    cfg = PlatformConfig(enabled=True, token="", extra={})
    adapter = PhotonAdapter(cfg)
    calls: list[str] = []

    async def _fake_sidecar_call(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(path)
        if path == "/send-richlink":
            raise PhotonSidecarError(path=path, status_code=500, error="upstream 500", error_class="sidecar_error")
        return {"ok": True, "messageId": "plain-dup"}

    adapter._sidecar_call = _fake_sidecar_call  # type: ignore[assignment]
    res = await adapter.send("+15551234567", _URL)
    assert calls == ["/send-richlink"]
    assert res.success is False
    assert res.retryable is False
    assert isinstance(res.raw_response, dict) and res.raw_response.get("delivery") == "uncertain"

    # Verify DeliveryRouter propagates delivery_uncertain on DeliverySendError
    calls.clear()
    from gateway.config import GatewayConfig
    gcfg = GatewayConfig(platforms={Platform("photon"): cfg})
    router = DeliveryRouter(gcfg, {Platform("photon"): adapter})
    transport = DeliveryTransport(adapter, cfg, Platform("photon"))
    with pytest.raises(DeliverySendError) as exc_info:
        await router._deliver_to_platform(
            DeliveryTarget(platform=Platform("photon"), chat_id="+15551234567", is_explicit=True),
            _URL,
            {},
            transport=transport,
        )
    assert exc_info.value.delivery_uncertain is True
    assert calls == ["/send-richlink"]
