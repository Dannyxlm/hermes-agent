"""Tests for owner-authenticated mobile location pulse bridge, routes, and capability."""

from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from plugins.cloudseed_mobile import dannyos_bridge
from plugins.cloudseed_mobile.dannyos_bridge import (
    DannyOSBridgeError,
    location_status,
    update_location,
)


class _FakeResp:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, *args, **kwargs):
        return self._buf.read(*args, **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _RecordingOpener:
    def __init__(self, response: dict | None = None, error: Exception | None = None):
        self.response = response or {}
        self.error = error
        self.requests: list = []

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        if self.error is not None:
            raise self.error
        return _FakeResp(self.response)


def test_update_location_forwards_negative_altitude_and_returns_coarse_summary():
    opener = _RecordingOpener(
        {
            "success": True,
            "data": {
                "updated_at": "2026-12-09T04:00:00Z",
                "captured_at": "2026-12-09T03:59:50Z",
                "source": "ava_ios",
                "coordinates": {"latitude": 43.6532, "longitude": -79.3832},
                "address": {"city": "Toronto", "region": "ON", "street": "123 Secret St", "postal_code": "M5V"},
            },
        }
    )
    out = update_location(
        {
            "latitude": 43.65321111,
            "longitude": -79.38318888,
            "accuracy_m": 25.0,
            "altitude_m": -12.5,
            "speed_mps": -1.0,
            "heading_deg": -1.0,
            "city": "Toronto",
            "region": "ON",
            "source": "ava_ios",
        },
        opener=opener,
        base_url="http://127.0.0.1:3000",
        token="secret-loc-token",
    )
    assert out == {
        "ok": True,
        "updated_at": "2026-12-09T04:00:00Z",
        "captured_at": "2026-12-09T03:59:50Z",
        "source": "ava_ios",
        "coarse_display": "Toronto, ON",
    }
    assert "latitude" not in out and "123 Secret St" not in json.dumps(out)
    req, _ = opener.requests[0]
    assert req.get_header("Authorization") == "Bearer secret-loc-token"
    sent = json.loads(req.data.decode("utf-8"))
    assert sent["altitude_m"] == -12.5
    assert "speed_mps" not in sent
    assert "heading_deg" not in sent


def test_update_location_rejects_bad_coords_overflow_and_non_loopback():
    opener = _RecordingOpener()
    with pytest.raises(DannyOSBridgeError) as e1:
        update_location({"latitude": 99.0, "longitude": 0.0}, opener=opener, base_url="http://127.0.0.1:3000", token="t")
    assert e1.value.status_code == 400

    with pytest.raises(DannyOSBridgeError) as e2:
        update_location({"latitude": 10**400, "longitude": 0.0}, opener=opener, base_url="http://127.0.0.1:3000", token="t")
    assert e2.value.status_code == 400

    with pytest.raises(DannyOSBridgeError) as e3:
        update_location({"latitude": True, "longitude": 0.0}, opener=opener, base_url="http://127.0.0.1:3000", token="t")
    assert e3.value.status_code == 400

    with pytest.raises(DannyOSBridgeError) as e4:
        update_location({"latitude": 43.6, "longitude": -79.3}, opener=opener, base_url="https://evil.example", token="t")
    assert e4.value.status_code == 502
    assert opener.requests == []


def test_token_resolution_from_env_file_precedence_symlink_and_unconfigured(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DANNYOS_CURRENT_LOCATION_TOKEN", raising=False)
    monkeypatch.delenv("CURRENT_LOCATION_WRITE_TOKEN", raising=False)

    env_file = tmp_path / "dannyos.env"
    env_file.write_text(
        "DANNYOS_CURRENT_LOCATION_TOKEN=old-tok\n"
        "CURRENT_LOCATION_WRITE_TOKEN=legacy-tok\n"
        "DANNYOS_CURRENT_LOCATION_TOKEN=\"new-tok\"\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DANNYOS_SERVICE_ENV_PATH", str(env_file))
    # Last match wins (like systemd EnvironmentFile=) and primary key beats legacy env var
    monkeypatch.setenv("CURRENT_LOCATION_WRITE_TOKEN", "legacy-env-tok")
    assert dannyos_bridge._resolve_location_write_token() == "new-tok"

    # Symlink env file is refused -> 503 location_unconfigured
    monkeypatch.delenv("CURRENT_LOCATION_WRITE_TOKEN", raising=False)
    sym = tmp_path / "sym.env"
    sym.symlink_to(env_file)
    monkeypatch.setenv("DANNYOS_SERVICE_ENV_PATH", str(sym))
    with pytest.raises(DannyOSBridgeError) as exc:
        update_location({"latitude": 43.6, "longitude": -79.3}, opener=_RecordingOpener(), base_url="http://127.0.0.1:3000")
    assert exc.value.status_code == 503
    assert exc.value.code == "location_unconfigured"

    # Non-UTF-8 env file degrades cleanly to 503 instead of 400/500
    bad = tmp_path / "bad.env"
    bad.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setenv("DANNYOS_SERVICE_ENV_PATH", str(bad))
    assert dannyos_bridge._resolve_location_write_token() == ""


def test_redirect_is_blocked_without_leaking_token():
    received_redirect_target = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path == "/api/location/current":
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
                self.end_headers()
            else:
                received_redirect_target.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with pytest.raises(DannyOSBridgeError) as exc:
            update_location(
                {"latitude": 43.65, "longitude": -79.38},
                base_url=f"http://127.0.0.1:{srv.server_port}",
                token="super-secret",
            )
        assert exc.value.status_code == 502
        assert received_redirect_target == []
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "upstream_code,expected_status,expected_code",
    [
        (400, 400, "invalid_location"),
        (401, 502, "upstream_auth"),
        (403, 502, "upstream_auth"),
        (429, 502, "upstream_error"),
        (503, 503, "location_unconfigured"),
        (500, 502, "upstream_error"),
    ],
)
def test_upstream_error_mapping(upstream_code, expected_status, expected_code):
    err = HTTPError("http://127.0.0.1:3000/api/location/current", upstream_code, "err", {}, io.BytesIO(b'{"error":"bad"}'))
    with pytest.raises(DannyOSBridgeError) as exc:
        update_location({"latitude": 43.65, "longitude": -79.38}, opener=_RecordingOpener(error=err), base_url="http://127.0.0.1:3000", token="t")
    assert exc.value.status_code == expected_status
    assert exc.value.code == expected_code


def test_location_status_privacy_sanitization_and_empty_dict(tmp_path: Path):
    assert location_status(data_root=tmp_path) == {"ok": True, "has_location": False}

    # Empty JSON dict is not a valid location
    (tmp_path / "current-location.json").write_text("{}", encoding="utf-8")
    assert location_status(data_root=tmp_path) == {"ok": True, "has_location": False}

    # Overlong city and non-string fields are safely sanitized, coordinates never leaked
    (tmp_path / "current-location.json").write_text(
        json.dumps(
            {
                "updated_at": {"bad": "dict"},
                "captured_at": "2026-12-09T03:59:50Z",
                "source": "ava_ios",
                "coordinates": {"latitude": 43.6532, "longitude": -79.3832},
                "address": {"city": "A" * 200, "region": "ON", "street": "456 Private Ave"},
            }
        ),
        encoding="utf-8",
    )
    out = location_status(data_root=tmp_path)
    assert out["ok"] is True
    assert out["has_location"] is True
    assert out["updated_at"] is None
    assert len(out["coarse_display"]) <= 120
    assert "456 Private Ave" not in json.dumps(out)
    assert "43.6532" not in json.dumps(out)


def test_mobile_capabilities_advertises_location_pulse():
    from tui_gateway import server as tui_server

    resp = tui_server._methods["mobile.capabilities"]("req-1", {})
    caps = resp["result"]
    assert "location_pulse" in caps["features"]
    assert caps["feature_versions"]["location_pulse"] == 1


def test_plugin_api_location_routes_enforce_owner_and_no_store(monkeypatch):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from plugins.cloudseed_mobile.dashboard import plugin_api

    allow_owner = {"ok": False}

    def fake_owner():
        if not allow_owner["ok"]:
            raise HTTPException(status_code=401, detail="unauthorized")
        return {"user": "owner"}

    monkeypatch.setattr(
        dannyos_bridge,
        "update_location",
        lambda body: {"ok": True, "updated_at": "2026-12-09T04:00:00Z", "captured_at": None, "source": "ava_ios", "coarse_display": "Toronto, ON"},
    )
    monkeypatch.setattr(
        dannyos_bridge,
        "location_status",
        lambda: {"ok": True, "has_location": True, "updated_at": "2026-12-09T04:00:00Z", "captured_at": None, "source": "ava_ios", "coarse_display": "Toronto, ON"},
    )

    app = FastAPI()
    app.include_router(plugin_api.router)
    app.dependency_overrides[plugin_api.owner] = fake_owner
    client = TestClient(app)

    # Unauthenticated blocked
    assert client.get("/dannyos/location/status").status_code == 401
    assert client.post("/dannyos/location/update", json={"latitude": 43.65, "longitude": -79.38}).status_code == 401

    # Owner allowed with Cache-Control: private, no-store
    allow_owner["ok"] = True
    r_status = client.get("/dannyos/location/status")
    assert r_status.status_code == 200
    assert r_status.headers.get("cache-control") == "private, no-store"
    assert r_status.json()["coarse_display"] == "Toronto, ON"

    r_post = client.post("/dannyos/location/update", json={"latitude": 43.65, "longitude": -79.38})
    assert r_post.status_code == 200
    assert r_post.headers.get("cache-control") == "private, no-store"
    assert r_post.json()["ok"] is True
