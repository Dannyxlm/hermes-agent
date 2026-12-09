"""Unit tests for the owner-authenticated Ava iOS location pulse bridge."""
from __future__ import annotations

import io
import json
import pytest

from plugins.cloudseed_mobile import dannyos_bridge


class _FakeResponse:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, *args):
        return self._buf.read(*args)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, response_payload: dict):
        self.calls = []
        self.response_payload = response_payload

    def open(self, req, timeout=None):
        self.calls.append((req.full_url, req.get_method(), dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
        return _FakeResponse(self.response_payload)


def test_update_location_validates_and_forwards_to_loopback_dannyos():
    opener = _FakeOpener({
        "success": True,
        "data": {
            "updated_at": "2026-12-09T04:00:00Z",
            "captured_at": "2026-12-09T03:59:55Z",
            "source": "ava_ios",
            "address": {"city": "Montreal", "region": "QC", "country": "Canada"},
        },
    })
    out = dannyos_bridge.update_location(
        {
            "latitude": 45.5017,
            "longitude": -73.5673,
            "accuracy_m": 12.5,
            "city": "Montreal",
            "region": "QC",
            "country": "Canada",
        },
        opener=opener,
        base_url="http://127.0.0.1:3000",
        token="test-secret-token",
    )
    assert out == {
        "ok": True,
        "updated_at": "2026-12-09T04:00:00Z",
        "captured_at": "2026-12-09T03:59:55Z",
        "source": "ava_ios",
        "coarse_display": "Montreal, QC",
    }
    assert len(opener.calls) == 1
    url, method, headers, sent = opener.calls[0]
    assert url == "http://127.0.0.1:3000/api/location/current"
    assert method == "POST"
    assert headers.get("Authorization") == "Bearer test-secret-token"
    assert sent["latitude"] == 45.5017 and sent["longitude"] == -73.5673 and sent["source"] == "ava_ios"


def test_update_location_rejects_bad_coords_and_non_loopback():
    with pytest.raises(dannyos_bridge.DannyOSBridgeError) as exc:
        dannyos_bridge.update_location({"latitude": 95.0, "longitude": 0.0}, token="t")
    assert exc.value.status_code == 400

    with pytest.raises(dannyos_bridge.DannyOSBridgeError) as exc2:
        dannyos_bridge.update_location({"latitude": 45.0, "longitude": -73.0}, base_url="http://evil.example:3000", token="t")
    assert exc2.value.status_code == 502

    with pytest.raises(dannyos_bridge.DannyOSBridgeError) as exc3:
        dannyos_bridge.update_location({"latitude": True, "longitude": -73.0}, token="t")
    assert exc3.value.status_code == 400


def test_location_status_returns_coarse_only(tmp_path):
    assert dannyos_bridge.location_status(data_root=tmp_path) == {"ok": True, "has_location": False}
    (tmp_path / "current-location.json").write_text(
        json.dumps({
            "updated_at": "2026-12-09T04:00:00Z",
            "captured_at": "2026-12-09T03:59:00Z",
            "source": "ava_ios",
            "latitude": 45.5017,
            "longitude": -73.5673,
            "address": {"street": "420 Private St", "city": "Montreal", "region": "QC"},
        }),
        encoding="utf-8",
    )
    status = dannyos_bridge.location_status(data_root=tmp_path)
    assert status["ok"] is True and status["has_location"] is True
    assert status["coarse_display"] == "Montreal, QC"
    assert "latitude" not in status and "longitude" not in status and "420 Private St" not in json.dumps(status)
