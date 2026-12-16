"""Tests for the random per-login JS-readable ``__Host-hermes_cache_scope`` cookie."""
from __future__ import annotations

import time
from http.cookies import SimpleCookie

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.dashboard_auth import (
    LoginStart,
    RefreshExpiredError,
    Session,
    clear_providers,
    register_provider,
)
from hermes_cli.dashboard_auth.cookies import (
    CACHE_SCOPE_COOKIE,
    SESSION_AT_COOKIE,
    SESSION_PROVIDER_COOKIE,
    SESSION_RT_COOKIE,
    _RT_MAX_AGE,
)
from hermes_cli.dashboard_auth.middleware import gated_auth_middleware
from hermes_cli.dashboard_auth.routes import (
    _reset_password_rate_limit,
    router as auth_router,
)


class _StubOAuthProvider:
    name = "stub-oauth"
    display_name = "Stub OAuth"
    supports_session = True
    interactive_login = True
    supports_password = False

    def __init__(self, *, refresh_token: str = "rt-1", ttl_seconds: int = 3600) -> None:
        self._refresh_token = refresh_token
        self._ttl_seconds = ttl_seconds

    def start_login(self, *, redirect_uri: str) -> LoginStart:
        return LoginStart(
            redirect_url="https://idp.example/authorize?state=st1",
            cookie_payload={"hermes_session_pkce": "state=st1;verifier=v1"},
        )

    def complete_login(
        self, *, code: str, state: str, code_verifier: str, redirect_uri: str
    ) -> Session:
        return Session(
            user_id="user-alice",
            email="alice@example.com",
            display_name="Alice",
            org_id="org-1",
            provider=self.name,
            access_token="at-1",
            refresh_token=self._refresh_token,
            expires_at=int(time.time()) + self._ttl_seconds,
        )

    def verify_session(self, *, access_token: str):
        return None

    def refresh_session(self, *, refresh_token: str):
        return None

    def revoke_session(self, *, refresh_token: str) -> None:
        return None

    def revoke_access_session(self, *, access_token: str) -> None:
        return None


class _StubPasswordProvider(_StubOAuthProvider):
    name = "stub-pw"
    display_name = "Stub Password"
    supports_password = True

    def complete_password_login(self, *, username: str, password: str) -> Session:
        return Session(
            user_id=f"user-{username}",
            email=f"{username}@example.com",
            display_name=username,
            org_id="org-1",
            provider=self.name,
            access_token="at-pw",
            refresh_token=self._refresh_token,
            expires_at=int(time.time()) + self._ttl_seconds,
        )


def _make_app() -> FastAPI:
    app = FastAPI()
    app.state.auth_required = True
    app.include_router(auth_router)
    return app


def _parse_set_cookies(response) -> dict[str, dict[str, object]]:
    parsed: dict[str, dict[str, object]] = {}
    for header in response.headers.get_list("set-cookie"):
        jar = SimpleCookie()
        jar.load(header)
        for name, morsel in jar.items():
            parsed[name] = {
                "value": morsel.value,
                "path": morsel["path"],
                "domain": morsel["domain"],
                "samesite": str(morsel["samesite"]).lower(),
                "secure": bool(morsel["secure"]),
                "httponly": bool(morsel["httponly"]),
                "max_age": morsel["max-age"],
            }
    return parsed


@pytest.fixture(autouse=True)
def _clean_auth_state():
    clear_providers()
    _reset_password_rate_limit()
    yield
    clear_providers()
    _reset_password_rate_limit()


def test_https_password_login_issues_random_host_cache_scope_cookie():
    register_provider(_StubPasswordProvider(refresh_token="rt-1"))
    client = TestClient(_make_app(), base_url="https://hermes.example")

    r1 = client.post(
        "/auth/password-login",
        json={"provider": "stub-pw", "username": "alice", "password": "secret"},
    )
    r2 = client.post(
        "/auth/password-login",
        json={"provider": "stub-pw", "username": "alice", "password": "secret"},
    )

    assert r1.status_code == 200
    assert r2.status_code == 200

    c1 = _parse_set_cookies(r1)
    c2 = _parse_set_cookies(r2)
    cookie_name = f"__Host-{CACHE_SCOPE_COOKIE}"
    assert cookie_name in c1
    assert cookie_name in c2

    m1 = c1[cookie_name]
    m2 = c2[cookie_name]
    assert m1["value"] and m2["value"]
    # Random per-login token, NOT a deterministic hash of user identity.
    assert m1["value"] != m2["value"]
    assert m1["secure"] is True
    assert m1["httponly"] is False
    assert m1["path"] == "/"
    assert m1["domain"] == ""
    assert m1["samesite"] == "lax"
    assert int(str(m1["max_age"])) == _RT_MAX_AGE


def test_http_localhost_login_uses_bare_cookie_without_secure():
    register_provider(_StubPasswordProvider(refresh_token=""))
    client = TestClient(_make_app(), base_url="http://127.0.0.1:9120")

    r = client.post(
        "/auth/password-login",
        json={"provider": "stub-pw", "username": "alice", "password": "secret"},
    )
    assert r.status_code == 200
    cookies = _parse_set_cookies(r)
    assert CACHE_SCOPE_COOKIE in cookies
    assert f"__Host-{CACHE_SCOPE_COOKIE}" not in cookies
    m = cookies[CACHE_SCOPE_COOKIE]
    assert m["secure"] is False
    assert m["httponly"] is False
    assert m["path"] == "/"
    assert m["domain"] == ""
    assert m["samesite"] == "lax"
    # Access-token-only session binds cache-scope lifetime to AT TTL (not 30-day RT TTL).
    max_age = int(str(m["max_age"]))
    assert 3500 <= max_age <= 3600


def test_https_proxy_prefix_uses_secure_prefixed_cookie_with_prefix_path():
    register_provider(_StubPasswordProvider(refresh_token="rt-1"))
    client = TestClient(_make_app(), base_url="https://hermes.example")

    r = client.post(
        "/auth/password-login",
        json={"provider": "stub-pw", "username": "alice", "password": "secret"},
        headers={"X-Forwarded-Prefix": "/hermes"},
    )
    assert r.status_code == 200
    cookies = _parse_set_cookies(r)
    name = f"__Secure-{CACHE_SCOPE_COOKIE}"
    assert name in cookies
    m = cookies[name]
    assert m["secure"] is True
    assert m["httponly"] is False
    assert m["path"] == "/hermes"
    assert m["domain"] == ""
    assert m["samesite"] == "lax"


def test_oauth_callback_sets_host_cache_scope_cookie_and_logout_clears_all_variants():
    register_provider(_StubOAuthProvider(refresh_token="rt-1"))
    client = TestClient(_make_app(), base_url="https://hermes.example")

    start = client.get("/auth/login?provider=stub-oauth", follow_redirects=False)
    assert start.status_code == 302

    cb = client.get(
        "/auth/callback?code=ok&state=st1",
        follow_redirects=False,
    )
    assert cb.status_code == 302
    cb_cookies = _parse_set_cookies(cb)
    host_name = f"__Host-{CACHE_SCOPE_COOKIE}"
    assert host_name in cb_cookies
    assert cb_cookies[host_name]["httponly"] is False
    assert cb_cookies[host_name]["secure"] is True
    assert cb_cookies[host_name]["path"] == "/"

    logout = client.post("/auth/logout", follow_redirects=False)
    assert logout.status_code == 302
    logout_cookies = _parse_set_cookies(logout)
    for variant in (host_name, f"__Secure-{CACHE_SCOPE_COOKIE}", CACHE_SCOPE_COOKIE):
        assert variant in logout_cookies
        assert str(logout_cookies[variant]["max_age"]) == "0"
        assert logout_cookies[variant]["httponly"] is False


class _RefreshableProvider(_StubOAuthProvider):
    name = "stub-refresh"
    display_name = "Stub Refresh"
    refresh_reuse_detection = False

    def __init__(self, *, valid_rt: str = "rt-valid") -> None:
        super().__init__(refresh_token="rt-rotated")
        self._valid_rt = valid_rt

    def verify_session(self, *, access_token: str):
        return None  # force refresh path

    def refresh_session(self, *, refresh_token: str) -> Session:
        if refresh_token != self._valid_rt:
            raise RefreshExpiredError("expired")
        return Session(
            user_id="user-alice",
            email="alice@example.com",
            display_name="Alice",
            org_id="org-1",
            provider=self.name,
            access_token="at-rotated",
            refresh_token="rt-rotated",
            expires_at=int(time.time()) + 3600,
        )


def _make_gated_app() -> FastAPI:
    app = _make_app()
    app.middleware("http")(gated_auth_middleware)

    @app.get("/api/ping")
    async def _ping():
        return {"ok": True}

    return app


def test_middleware_refresh_preserves_existing_cache_scope_cookie_and_renews_max_age():
    register_provider(_RefreshableProvider(valid_rt="rt-valid"))
    client = TestClient(_make_gated_app(), base_url="https://hermes.example")
    host_name = f"__Host-{CACHE_SCOPE_COOKIE}"

    resp = client.get(
        "/api/ping",
        cookies={
            f"__Host-{SESSION_AT_COOKIE}": "at-expired",
            f"__Host-{SESSION_RT_COOKIE}": "rt-valid",
            f"__Host-{SESSION_PROVIDER_COOKIE}": "stub-refresh",
            host_name: "preserved-login-gen-123",
        },
    )
    assert resp.status_code == 200
    cookies = _parse_set_cookies(resp)
    assert host_name in cookies
    m = cookies[host_name]
    assert m["value"] == "preserved-login-gen-123"
    assert int(str(m["max_age"])) == _RT_MAX_AGE
    assert m["httponly"] is False
    assert m["secure"] is True
    assert m["path"] == "/"


def test_middleware_refresh_mints_cache_scope_cookie_when_absent():
    register_provider(_RefreshableProvider(valid_rt="rt-valid-2"))
    client = TestClient(_make_gated_app(), base_url="https://hermes.example")
    host_name = f"__Host-{CACHE_SCOPE_COOKIE}"

    resp = client.get(
        "/api/ping",
        cookies={
            f"__Host-{SESSION_AT_COOKIE}": "at-expired",
            f"__Host-{SESSION_RT_COOKIE}": "rt-valid-2",
            f"__Host-{SESSION_PROVIDER_COOKIE}": "stub-refresh",
        },
    )
    assert resp.status_code == 200
    cookies = _parse_set_cookies(resp)
    assert host_name in cookies
    assert cookies[host_name]["value"]
    assert cookies[host_name]["httponly"] is False
    assert int(str(cookies[host_name]["max_age"])) == _RT_MAX_AGE


def test_middleware_session_expiry_clears_all_cache_scope_cookie_variants():
    register_provider(_RefreshableProvider(valid_rt="rt-other"))
    client = TestClient(_make_gated_app(), base_url="https://hermes.example")
    host_name = f"__Host-{CACHE_SCOPE_COOKIE}"

    resp = client.get(
        "/api/ping",
        cookies={
            f"__Host-{SESSION_AT_COOKIE}": "at-expired",
            f"__Host-{SESSION_RT_COOKIE}": "rt-revoked",
            f"__Host-{SESSION_PROVIDER_COOKIE}": "stub-refresh",
            host_name: "stale-login-gen",
        },
    )
    assert resp.status_code == 401
    cookies = _parse_set_cookies(resp)
    for variant in (host_name, f"__Secure-{CACHE_SCOPE_COOKIE}", CACHE_SCOPE_COOKIE):
        assert variant in cookies
        assert str(cookies[variant]["max_age"]) == "0"
        assert cookies[variant]["httponly"] is False
