"""Comprehensive tests for U8A: auth-first ``web_swr_cache.py`` and ``:9120`` hot HTTP routes.

Covers:
- Two-principal zero shared bytes across EVERY cached route
- Unauthenticated 401 before cache lookup (never hits or warms cache)
- RFC 9110 Cron ETag matrix (weak/strong/multiple/quoted-comma/*/missing/304/gzip/heartbeat change)
- ``/api/status`` verified vs signed-out isolation + wired ``_fresh_count``
- ``/api/messaging/platforms`` zero ``_SKILLS_PROFILE_LOCK`` hold during liveness & catalog fetches
- ``/api/model/options`` non-blocking custom probe on ``refresh=False`` & bypass on ``refresh=True``
- ``/api/analytics/usage`` off-lock sidecar save & foreground budget SWR
- ``/api/fs/stat`` slim cached ``(sid, profile) -> cwd`` + live security checks + ETag/304
- ``WebSwrCache`` bounded ``<25 MB`` deterministic LRU eviction, ``asyncio.shield`` singleflight,
  and incomplete-result guards.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from hermes_cli import web_swr_cache as swr
from hermes_cli.web_swr_cache import (
    CacheResult,
    SwrRepresentationKey,
    VerifiedRequestScope,
    WEB_SWR_CACHE,
    WebSwrCache,
    canonical_args,
    etag_matches_if_none_match,
    format_etag,
)


@pytest.fixture(autouse=True)
def _reset_swr_cache():
    from hermes_cli.web_cron_wire import clear_cron_wire_snapshots

    WEB_SWR_CACHE.clear()
    clear_cron_wire_snapshots()
    yield
    WEB_SWR_CACHE.clear()
    clear_cron_wire_snapshots()


def _make_principal_app(*routers, auth_required: bool = True, surface: str = "dashboard") -> FastAPI:
    """Create a FastAPI app whose middleware maps ``Authorization: Bearer <user>`` to a verified
    ``request.state.session`` (no auth header -> ``request.state.session = None``)."""
    app = FastAPI()
    app.state.auth_required = auth_required
    app.state.ui_surface = surface

    @app.middleware("http")
    async def _principal_middleware(request: Request, call_next):
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ").strip()
            request.state.session = SimpleNamespace(
                provider="test",
                user_id=token,
                email=f"{token}@example.test",
                subject=token,
                access_token=token,
            )
        else:
            request.state.session = None
        return await call_next(request)

    for router in routers:
        app.include_router(router)
    return app


# ── 1. WebSwrCache Core Invariants ───────────────────────────────────────────


def test_swr_cache_enforces_strictly_under_25mb_and_deterministic_lru_eviction():
    with pytest.raises(ValueError):
        WebSwrCache(max_bytes=25 * 1024 * 1024)

    cache = WebSwrCache(max_bytes=1024, max_entries=16)
    scope = VerifiedRequestScope("p1", "verified", True, "dashboard")

    def _key(n: int) -> SwrRepresentationKey:
        return SwrRepresentationKey("/test", "op", scope, "ws", canonical_args(n=n))

    # Insert 3 entries of 400 bytes each (1200 > 1024) -> oldest (k1) evicted deterministically.
    cache.get_sync_or_build(_key(1), lambda: CacheResult("a", byte_size=400), fresh_ttl_s=60)
    cache.get_sync_or_build(_key(2), lambda: CacheResult("b", byte_size=400), fresh_ttl_s=60)
    # Touch k1 so k2 becomes the LRU victim.
    assert cache.get_sync_or_build(_key(1), lambda: CacheResult("miss", byte_size=400), fresh_ttl_s=60) == "a"
    cache.get_sync_or_build(_key(3), lambda: CacheResult("c", byte_size=400), fresh_ttl_s=60)

    assert cache.total_bytes <= 1024
    assert cache.peek(_key(1)) is not None
    assert cache.peek(_key(3)) is not None
    assert cache.peek(_key(2)) is None

    # Oversized single entry (> max_bytes) is returned uncached and does not evict existing entries.
    big = cache.get_sync_or_build(_key(99), lambda: CacheResult("huge", byte_size=5000), fresh_ttl_s=60)
    assert big == "huge"
    assert cache.peek(_key(99)) is None
    assert cache.peek(_key(1)) is not None
    assert cache.total_bytes <= 1024


def test_swr_cache_asyncio_shield_singleflight_and_incomplete_guard():
    cache = WebSwrCache(max_bytes=1024 * 1024)
    scope = VerifiedRequestScope("p1", "verified", True, "dashboard")
    key = SwrRepresentationKey("/test", "sf", scope, "ws")

    async def _exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def _build():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"ok": True, "calls": calls}

        t1 = asyncio.create_task(cache.get_or_fetch(key, _build, fresh_ttl_s=30))
        await started.wait()
        t2 = asyncio.create_task(cache.get_or_fetch(key, _build, fresh_ttl_s=30))
        await asyncio.sleep(0)

        # Cancel first waiter; asyncio.shield keeps the shared build alive for t2.
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        release.set()
        res = await t2
        assert res == {"ok": True, "calls": 1}
        assert calls == 1

        # Incomplete-result guard: never caches CacheResult(cacheable=False) or is_complete=False.
        inc_key = SwrRepresentationKey("/test", "inc", scope, "ws")
        inc_calls = 0

        async def _partial():
            nonlocal inc_calls
            inc_calls += 1
            return {"partial": True}

        await cache.get_or_fetch(inc_key, _partial, fresh_ttl_s=30, is_complete=lambda v: "complete" in v)
        await cache.get_or_fetch(inc_key, _partial, fresh_ttl_s=30, is_complete=lambda v: "complete" in v)
        assert inc_calls == 2
        assert cache.peek(inc_key) is None

    asyncio.run(_exercise())


# ── 2. Two-Principal Isolation & Auth-Before-Lookup Across ALL Cached Routes ─


def test_two_principal_zero_shared_bytes_and_auth_before_cache_all_routes(tmp_path, monkeypatch):
    from hermes_cli.web_routers import (
        analytics,
        config_env,
        cron,
        desktop_plugins,
        files,
        gateway_connections,
        messaging,
        models,
        ui_preferences,
    )
    from hermes_cli import gateway_connections as gc_store
    from hermes_cli import ui_preferences as ui_store
    from hermes_cli import web_server_cron
    from hermes_cli import inventory as inv
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(analytics, "_usage_caches", {})

    # Seed state.db for analytics & fs/stat
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session("sess-1", source="cli", model="m")
    db.close()

    # Seed cron
    (tmp_path / "cron").mkdir(parents=True, exist_ok=True)
    jobs_file = tmp_path / "cron" / "jobs.json"
    jobs_file.write_text(json.dumps({"jobs": [{"id": "j1", "prompt": "hi"}]}))
    os.utime(jobs_file, (10, 10))
    from cron import executions as cron_exec
    with web_server_cron._cron_store_scope(tmp_path), cron_exec._transaction():
        pass
    # Touch a read-only open so SQLite creates any WAL sidecar before we pin mtimes.
    with web_server_cron._cron_store_scope(tmp_path):
        cron_exec.live_executions(["j1"])
    for fname in ("executions.db", "executions.db-wal", "executions.db-shm"):
        p = tmp_path / "cron" / fname
        if p.exists():
            os.utime(p, (10, 10))
    monkeypatch.setattr(web_server_cron, "_cron_profile_dicts", lambda: [{"name": "default"}])
    monkeypatch.setattr(web_server_cron, "_cron_profile_home", lambda name: (name, tmp_path))

    # Seed desktop plugin
    plugin_root = tmp_path / "desktop-plugins"
    plug_dir = plugin_root / "demo"
    plug_dir.mkdir(parents=True)
    plug_file = plug_dir / "plugin.js"
    plug_file.write_text("console.log('hi');", encoding="utf-8")
    monkeypatch.setattr(desktop_plugins, "desktop_plugins_root", lambda: plugin_root)

    # Seed stat target
    stat_file = tmp_path / "hello.txt"
    stat_file.write_text("hello world", encoding="utf-8")

    # Track builder invocations per route
    counts = {
        "cron": 0,
        "messaging": 0,
        "models": 0,
        "analytics": 0,
        "gateway_connections": 0,
        "ui_preferences": 0,
        "desktop_plugins_list": 0,
        "desktop_plugins_read": 0,
        "config": 0,
    }

    orig_list_cron = cron._list_cron_jobs_sync
    def _counted_cron(*a, **kw):
        counts["cron"] += 1
        return orig_list_cron(*a, **kw)
    monkeypatch.setattr(cron, "_list_cron_jobs_sync", _counted_cron)

    def _counted_msg(profile, snap):
        counts["messaging"] += 1
        return {"signature": "s", "env_path": "", "gateway_start_command": "", "platforms": [], "available": []}
    monkeypatch.setattr(messaging, "_capture_messaging_scope_inputs", lambda p: {})
    monkeypatch.setattr(messaging, "_build_messaging_platforms_unlocked", _counted_msg)

    def _counted_models(ctx, **kw):
        counts["models"] += 1
        return {"providers": [{"slug": "demo", "models": ["m1"]}]}
    monkeypatch.setattr(inv, "build_model_options_payload", _counted_models)

    orig_usage = analytics._get_usage_analytics
    def _counted_usage(days, profile):
        counts["analytics"] += 1
        return orig_usage(days, profile)
    monkeypatch.setattr(analytics, "_get_usage_analytics", _counted_usage)

    def _counted_gc():
        counts["gateway_connections"] += 1
        return {"connections": [], "launchMode": "auto"}
    monkeypatch.setattr(gc_store, "read_registry", _counted_gc)
    monkeypatch.setattr(gc_store, "public_registry", lambda r: r)

    def _counted_ui():
        counts["ui_preferences"] += 1
        return {"values": {"theme": "dark"}, "generation": 1}
    monkeypatch.setattr(ui_store, "read_preferences", _counted_ui)

    orig_dp_list = desktop_plugins._list
    def _counted_dp_list(raw):
        counts["desktop_plugins_list"] += 1
        return orig_dp_list(raw)
    monkeypatch.setattr(desktop_plugins, "_list", _counted_dp_list)

    orig_dp_read = desktop_plugins._read
    def _counted_dp_read(raw):
        counts["desktop_plugins_read"] += 1
        return orig_dp_read(raw)
    monkeypatch.setattr(desktop_plugins, "_read", _counted_dp_read)

    def _counted_config():
        counts["config"] += 1
        return {"model": {"default": "m1"}}
    monkeypatch.setattr(config_env, "load_config", _counted_config)
    monkeypatch.setattr(config_env, "_normalize_config_for_web", lambda c: c)

    app = _make_principal_app(
        cron.router,
        messaging.router,
        models.router,
        analytics.router,
        files.router,
        gateway_connections.router,
        ui_preferences.router,
        desktop_plugins.router,
        config_env.config_router,
    )

    routes = [
        ("cron", "/api/cron/jobs?profile=default"),
        ("messaging", "/api/messaging/platforms"),
        ("models", "/api/model/options"),
        ("analytics", "/api/analytics/usage?days=7"),
        ("gateway_connections", "/api/gateway-connections"),
        ("ui_preferences", "/api/ui-preferences"),
        ("desktop_plugins_list", f"/api/desktop-plugins/list?path={plugin_root}"),
        ("desktop_plugins_read", f"/api/desktop-plugins/read?path={plug_file}"),
        ("config", "/api/config"),
    ]

    with TestClient(app) as client:
        # 1. Unauthenticated caller MUST get 401 BEFORE cache lookup (0 builder runs!).
        for name, url in routes:
            unauth = client.get(url)
            assert unauth.status_code == 401, f"{name} allowed unauthenticated caller"
            assert counts[name] == 0, f"{name} ran builder for unauthenticated caller"
        assert client.get("/api/fs/stat", params={"path": str(stat_file), "session_id": "sess-1"}).status_code == 401

        hdr_a = {"Authorization": "Bearer alice"}
        hdr_b = {"Authorization": "Bearer bob"}

        # 2. Principal A warms cache (1 build), second call by A hits cache (still 1 build).
        # 3. Principal B MUST NOT share A's cache entry (must build a 2nd time!).
        for name, url in routes:
            r_a1 = client.get(url, headers=hdr_a)
            assert r_a1.status_code == 200, f"{name} failed for alice: {r_a1.text}"
            assert counts[name] == 1, f"{name} expected 1 build for alice"

            r_a2 = client.get(url, headers=hdr_a)
            assert r_a2.status_code == 200
            assert counts[name] == 1, f"{name} should hit alice's cache on repeat"

            r_b1 = client.get(url, headers=hdr_b)
            assert r_b1.status_code == 200
            assert counts[name] == 2, f"{name} LEAKED alice's cache entry to bob!"

        # 4. Also verify /api/fs/stat slim session cache isolates Alice vs Bob
        slim_calls = []
        orig_slim = files._slim_session_cwd_query
        def _counted_slim(sid, prof):
            slim_calls.append(sid)
            return orig_slim(sid, prof)
        monkeypatch.setattr(files, "_slim_session_cwd_query", _counted_slim)

        assert client.get("/api/fs/stat", params={"path": str(stat_file), "session_id": "sess-1"}, headers=hdr_a).status_code == 200
        assert len(slim_calls) == 1
        assert client.get("/api/fs/stat", params={"path": str(stat_file), "session_id": "sess-1"}, headers=hdr_a).status_code == 200
        assert len(slim_calls) == 1
        assert client.get("/api/fs/stat", params={"path": str(stat_file), "session_id": "sess-1"}, headers=hdr_b).status_code == 200
        assert len(slim_calls) == 2, "fs/stat session cwd cache leaked across principals!"


# ── 3. RFC 9110 Cron ETag Matrix ─────────────────────────────────────────────


def test_rfc9110_cron_etag_matrix_and_live_heartbeat_separation(tmp_path, monkeypatch):
    from cron import executions as cron_exec
    from cron import jobs as cron_jobs
    from hermes_cli import web_server_cron
    from hermes_cli.web_routers import cron

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cron_dir = tmp_path / "cron"
    cron_dir.mkdir(parents=True)
    jobs_path = cron_dir / "jobs.json"
    jobs_path.write_text(json.dumps({"jobs": [{"id": "j1", "prompt": "payload " * 500}]}))
    os.utime(jobs_path, (10, 10))
    with web_server_cron._cron_store_scope(tmp_path), cron_exec._transaction():
        pass
    os.utime(cron_dir / "executions.db", (10, 10))

    marker = cron_dir / "ticker_heartbeat"
    marker.write_text("100")
    os.utime(marker, (10, 10))
    monkeypatch.setattr(cron_jobs.time, "time", lambda: 1000.0)
    monkeypatch.setattr(web_server_cron, "_cron_profile_dicts", lambda: [{"name": "default"}])
    monkeypatch.setattr(web_server_cron, "_cron_profile_home", lambda name: (name, tmp_path))

    loads = []
    real_load = cron_jobs.load_jobs
    def _counted_load(*a, **kw):
        loads.append(1)
        return real_load(*a, **kw)
    monkeypatch.setattr(cron_jobs, "load_jobs", _counted_load)

    app = FastAPI()
    app.include_router(cron.router)

    with TestClient(app) as client:
        # Identity representation
        r_id = client.get("/api/cron/jobs?profile=default", headers={"Accept-Encoding": "identity"})
        assert r_id.status_code == 200
        assert "content-encoding" not in r_id.headers
        assert "accept-encoding" in r_id.headers["vary"].lower()
        etag_id = r_id.headers["etag"]
        assert etag_id.startswith('W/"')
        assert r_id.json()[0]["scheduler_heartbeat_age_s"] == 900
        loads_after_first = len(loads)

        # Weak match -> 304 without re-reading jobs.json
        r_weak = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": etag_id,
        })
        assert r_weak.status_code == 304 and r_weak.content == b""
        assert len(loads) == loads_after_first

        # Strong tag matching weak ETag (RFC 9110 §13.1.2 weak comparison) -> 304
        strong_tag = etag_id.removeprefix("W/")
        r_strong = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": strong_tag,
        })
        assert r_strong.status_code == 304

        # Multiple ETags + quoted comma -> 304
        r_list = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity",
            "If-None-Match": f'"other,with,comma", W/"nope", {etag_id}',
        })
        assert r_list.status_code == 304

        # Wildcard '*' -> 304
        r_star = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": "*",
        })
        assert r_star.status_code == 304

        # Mismatched ETag -> 200
        r_miss = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": 'W/"definitely-wrong"',
        })
        assert r_miss.status_code == 200

        # Gzip compression variant gets distinct ETag (--gzip) and Content-Encoding: gzip
        r_gz = client.get("/api/cron/jobs?profile=default", headers={"Accept-Encoding": "gzip"})
        assert r_gz.status_code == 200
        assert r_gz.headers.get("content-encoding") == "gzip"
        etag_gz = r_gz.headers["etag"]
        assert etag_gz != etag_id and "--gzip" in etag_gz

        # Gzip ETag matches gzip request -> 304
        assert client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "gzip", "If-None-Match": etag_gz,
        }).status_code == 304

        # Gzip ETag does NOT match identity request -> 200
        assert client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": etag_gz,
        }).status_code == 200

        # Freshness observation separation: advancing heartbeat_age WITHOUT touching jobs.json
        # MUST invalidate the ETag and NEVER serve a stale 304!
        monkeypatch.setattr(cron_jobs.time, "time", lambda: 1050.0)
        r_fresh = client.get("/api/cron/jobs?profile=default", headers={
            "Accept-Encoding": "identity", "If-None-Match": etag_id,
        })
        assert r_fresh.status_code == 200
        assert r_fresh.headers["etag"] != etag_id
        assert r_fresh.json()[0]["scheduler_heartbeat_age_s"] == 950
        # Still zero re-reads of jobs.json because stable snapshot was reused!
        assert len(loads) == loads_after_first


def test_etag_matcher_helper_edge_cases():
    tag = format_etag("abc123", weak=True)
    assert etag_matches_if_none_match(tag, "*") is True
    assert etag_matches_if_none_match(tag, 'W/"abc123"') is True
    assert etag_matches_if_none_match(tag, '"abc123"') is True
    assert etag_matches_if_none_match(tag, '"abc123"', weak_comparison=False) is False
    assert etag_matches_if_none_match(tag, '"x,y", W/"abc123"') is True
    assert etag_matches_if_none_match(tag, "") is False


# ── 4. /api/status Verified vs Signed-Out Isolation ───────────────────────────


def test_status_verified_vs_signed_out_cache_isolation(monkeypatch):
    import hermes_cli.web_server_gateway as _wsg
    from hermes_cli.web_routers import status

    monkeypatch.setattr(_wsg, "_collect_profile_gateway_topology_cached", lambda: {
        "profiles": ["default", "secret_profile"], "parked_profiles": [], "gateway_mode": "standalone",
        "gateways": [],
    })

    app = _make_principal_app(status.router, auth_required=True, surface="webapp")
    with TestClient(app) as client:
        # 1. Warm cache as verified principal
        r_verified = client.get("/api/status", headers={"Authorization": "Bearer alice"})
        assert r_verified.status_code == 200
        body_v = r_verified.json()
        assert "profiles" in body_v
        assert "secret_profile" in body_v["profiles"]

        # 2. Signed-out caller MUST NOT receive alice's cached verified representation!
        r_signed_out = client.get("/api/status")
        assert r_signed_out.status_code == 200
        body_so = r_signed_out.json()
        assert set(body_so).issubset(status._WEBAPP_SIGNED_OUT_STATUS_KEYS)
        assert "profiles" not in body_so
        assert "install_id" not in body_so

        # 3. Verified caller after signed-out warm STILL gets full verified payload
        r_verified_2 = client.get("/api/status", headers={"Authorization": "Bearer bob"})
        assert r_verified_2.status_code == 200
        assert "profiles" in r_verified_2.json()


# ── 5. /api/messaging/platforms Zero Lock Hold During HTTP / Catalog Fetch ───


def test_messaging_platforms_holds_zero_skills_profile_lock_during_liveness_and_catalog(monkeypatch):
    from hermes_cli import web_server_profiles
    from hermes_cli.web_routers import messaging

    lock_held_during_liveness: list[bool] = []
    lock_held_during_catalog: list[bool] = []

    def _probe_lock_from_other_thread() -> bool:
        """Return True iff _SKILLS_PROFILE_LOCK is currently held by another thread."""
        held = []

        def _try():
            acquired = web_server_profiles._SKILLS_PROFILE_LOCK.acquire(blocking=False)
            if acquired:
                web_server_profiles._SKILLS_PROFILE_LOCK.release()
            held.append(not acquired)

        t = threading.Thread(target=_try)
        t.start()
        t.join(5)
        return held[0]

    def _fake_liveness(**_kwargs):
        lock_held_during_liveness.append(_probe_lock_from_other_thread())
        return SimpleNamespace(running=False, pid=None, runtime=None, health_body=None)

    def _fake_catalog():
        lock_held_during_catalog.append(_probe_lock_from_other_thread())
        return []

    monkeypatch.setattr(messaging, "resolve_gateway_liveness", _fake_liveness)
    monkeypatch.setattr(messaging, "available_catalog_platforms", _fake_catalog)
    monkeypatch.setattr(messaging, "_messaging_platform_catalog", list)

    app = FastAPI()
    app.include_router(messaging.router)
    with TestClient(app) as client:
        resp = client.get("/api/messaging/platforms")
        assert resp.status_code == 200

    assert lock_held_during_liveness == [False], "_SKILLS_PROFILE_LOCK was held during liveness probe!"
    assert lock_held_during_catalog == [False], "_SKILLS_PROFILE_LOCK was held during catalog fetch!"


# ── 6. /api/model/options Non-Blocking Custom Probe + Refresh Bypass ────────


def test_model_options_non_blocking_custom_probe_and_refresh_bypass(monkeypatch):
    from hermes_cli import inventory as inv
    from hermes_cli.web_routers import models

    seen_calls: list[dict] = []

    def _fake_build_models(ctx, **kw):
        seen_calls.append(kw)
        return {"providers": [{"slug": "custom", "models": ["m1"]}]}

    monkeypatch.setattr(inv, "build_models_payload", _fake_build_models)
    monkeypatch.setattr(inv, "_apply_limits", lambda rows: None)
    monkeypatch.setattr(inv, "_apply_usage", lambda rows, **_: None)
    monkeypatch.setattr(inv, "_prewarm_pricing_async", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(models.router)
    with TestClient(app) as client:
        r1 = client.get("/api/model/options")
        assert r1.status_code == 200
        assert len(seen_calls) == 1
        assert seen_calls[0]["probe_current_custom_provider"] is False
        assert seen_calls[0]["fast_custom_probe"] is True
        assert seen_calls[0]["non_blocking_catalogs"] is True

        # Second call with refresh=False hits SWR cache
        r2 = client.get("/api/model/options")
        assert r2.status_code == 200
        assert len(seen_calls) == 1

        # Explicit refresh=True bypasses cache and probes
        r3 = client.get("/api/model/options?refresh=true")
        assert r3.status_code == 200
        assert len(seen_calls) == 2
        assert seen_calls[1]["refresh"] is True


# ── 7. /api/analytics/usage Off-Lock Save ────────────────────────────────────


def test_analytics_usage_cache_saves_sidecar_outside_lock(tmp_path):
    from hermes_cli.web_routers import analytics
    from hermes_state import SessionDB

    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session("s1", source="cli", model="m")
    db.append_message("s1", role="tool", content="ok", tool_name="terminal")
    db.close()

    store_path = str(tmp_path / "cache" / "usage-tallies.json")
    cache = analytics._make_offlock_usage_cache(store_path, (1, 2))
    lock_held_during_save: list[bool] = []
    orig_write = cache._write_payload_offlock

    def _spy_write(payload):
        acquired = cache._lock.acquire(blocking=False)
        if acquired:
            cache._lock.release()
        lock_held_during_save.append(not acquired)
        return orig_write(payload)

    cache._write_payload_offlock = _spy_write  # type: ignore[method-assign]

    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        cache.collect(conn, 0.0)
    finally:
        conn.close()

    assert lock_held_during_save == [False], "SessionUsageCache._lock was held during disk save!"
    assert (tmp_path / "cache" / "usage-tallies.json").exists()


def test_analytics_usage_foreground_budget_stale_fallback_is_principal_isolated(tmp_path, monkeypatch):
    """After a DB write changes data_generation, a slow rebuild exceeding foreground_budget_s
    returns the SAME principal's stale snapshot within budget while the shielded rebuild finishes,
    and a SECOND principal NEVER receives the first principal's fallback."""
    from hermes_cli.web_routers import analytics
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(analytics, "_usage_caches", {})
    monkeypatch.setattr(analytics, "_USAGE_FOREGROUND_BUDGET_S", 0.05)

    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session("s1", source="cli", model="m")
    db.append_message("s1", role="tool", content="r", tool_name="terminal")
    db.close()

    orig_get = analytics._get_usage_analytics
    release = threading.Event()
    slow_mode = {"enabled": False}
    call_count = {"n": 0}

    def _controlled_usage(days, profile):
        call_count["n"] += 1
        if slow_mode["enabled"]:
            release.wait(5)
        return orig_get(days, profile)

    monkeypatch.setattr(analytics, "_get_usage_analytics", _controlled_usage)

    app = _make_principal_app(analytics.router, auth_required=True)
    with TestClient(app) as client:
        hdr_a = {"Authorization": "Bearer alice"}
        hdr_b = {"Authorization": "Bearer bob"}

        # 1. Alice warms the cache with terminal=1
        r_a1 = client.get("/api/analytics/usage?days=7", headers=hdr_a)
        assert r_a1.status_code == 200
        assert {t["tool"]: t["count"] for t in r_a1.json()["tools"]}["terminal"] == 1

        # 2. Mutate DB (terminal=2) -> data_generation changes; enable slow rebuild (> 50ms budget)
        db = SessionDB(db_path=db_path)
        db.append_message("s1", role="tool", content="r2", tool_name="terminal")
        db.close()
        slow_mode["enabled"] = True

        # 3. Alice hits foreground_budget_s and gets her stale snapshot (terminal=1) immediately
        r_a_stale = client.get("/api/analytics/usage?days=7", headers=hdr_a)
        assert r_a_stale.status_code == 200
        assert {t["tool"]: t["count"] for t in r_a_stale.json()["tools"]}["terminal"] == 1

        # 4. Release the slow build in the background; Bob MUST NOT receive Alice's stale fallback!
        bob_result: list[dict] = []

        def _bob_call():
            resp = client.get("/api/analytics/usage?days=7", headers=hdr_b)
            bob_result.append(resp.json())

        t_bob = threading.Thread(target=_bob_call)
        t_bob.start()
        # Wait > foreground_budget_s to prove Bob does NOT return Alice's stale snapshot early
        t_bob.join(timeout=0.15)
        assert t_bob.is_alive(), "Bob must NOT return Alice's stale fallback!"

        release.set()
        t_bob.join(timeout=5)
        assert not t_bob.is_alive()
        assert {t["tool"]: t["count"] for t in bob_result[0]["tools"]}["terminal"] == 2

        # 5. Alice's shielded rebuild also populated her fresh entry (terminal=2)
        slow_mode["enabled"] = False
        r_a_fresh = client.get("/api/analytics/usage?days=7", headers=hdr_a)
        assert r_a_fresh.status_code == 200
        assert {t["tool"]: t["count"] for t in r_a_fresh.json()["tools"]}["terminal"] == 2


# ── 8. /api/fs/stat Slim Session CWD Cache + Live Security Checks + ETag ────


def test_fs_stat_slim_session_cache_live_security_and_etag_304(tmp_path, monkeypatch):
    from hermes_cli.web_routers import files, sessions
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session("s-stat", source="cli", model="m")
    db.close()

    target = tmp_path / "readme.md"
    target.write_text("v1", encoding="utf-8")

    app = FastAPI()
    app.include_router(files.router)
    with TestClient(app) as client:
        r1 = client.get("/api/fs/stat", params={"path": str(target), "session_id": "s-stat"})
        assert r1.status_code == 200
        assert r1.headers["cache-control"] == "no-store"
        etag = r1.headers["etag"]
        assert etag

        # Conditional 304 when unchanged
        r2 = client.get("/api/fs/stat", params={"path": str(target), "session_id": "s-stat"}, headers={
            "If-None-Match": etag,
        })
        assert r2.status_code == 304
        assert r2.headers["etag"] == etag

        # File edit changes ETag -> 200
        target.write_text("v2-updated", encoding="utf-8")
        r3 = client.get("/api/fs/stat", params={"path": str(target), "session_id": "s-stat"}, headers={
            "If-None-Match": etag,
        })
        assert r3.status_code == 200
        assert r3.headers["etag"] != etag

        # Live security check still blocks sensitive files even with ETag header
        env_file = tmp_path / ".env"
        env_file.write_text("SECRET=1\n", encoding="utf-8")
        assert client.get(
            "/api/fs/stat",
            params={"path": str(env_file), "session_id": "s-stat"},
            headers={"If-None-Match": "*"},
        ).status_code == 403


# ── 9. Cross-Process Disk Mutation Invalidation (Read Plane :9121) ──────────


def test_cross_process_disk_mutation_immediately_invalidates_read_plane_caches(tmp_path, monkeypatch):
    """Mutating gateway-connections, ui-preferences, or profiles directly on disk
    (simulating a write on :9120 with zero in-process epoch bump in :9121) MUST
    immediately yield the fresh post-write body on the read-plane reader."""
    from hermes_cli import gateway_connections as gc_store
    from hermes_cli import profiles as profiles_mod
    from hermes_cli import ui_preferences as ui_store
    from hermes_cli.web_routers import gateway_connections, profiles, ui_preferences
    from hermes_cli.web_routers.profile_sessions_cache import invalidate_profiles_list_cache

    root = tmp_path / ".hermes"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text("model:\n  default: initial-model\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")
    monkeypatch.setattr(profiles_mod, "_get_wrapper_dir", lambda: tmp_path / "bin")
    invalidate_profiles_list_cache()

    app = _make_principal_app(
        gateway_connections.router,
        ui_preferences.router,
        profiles.router,
        auth_required=True,
        surface="webapp",
    )
    app.state.read_plane_only = True
    hdr = {"Authorization": "Bearer alice"}

    with TestClient(app) as client:
        # 1. /api/gateway-connections: warm cache -> mutate on disk without epoch bump -> immediate fresh read
        r_gc1 = client.get("/api/gateway-connections", headers=hdr)
        assert r_gc1.status_code == 200
        assert [c["id"] for c in r_gc1.json()["connections"]] == ["local"]

        gc_store.save_connection({
            "label": "Secondary Gateway",
            "kind": "remote",
            "url": "https://gw2.example.test",
            "authMode": "oauth",
        })
        r_gc2 = client.get("/api/gateway-connections", headers=hdr)
        assert r_gc2.status_code == 200
        assert "Secondary Gateway" in [c["label"] for c in r_gc2.json()["connections"]]

        # 2. /api/ui-preferences: warm cache -> mutate on disk without epoch bump -> immediate fresh read
        r_ui1 = client.get("/api/ui-preferences", headers=hdr)
        assert r_ui1.status_code == 200
        assert r_ui1.json()["values"] == {}

        ui_store.write_preferences({"hermes.desktop.theme": "midnight"})
        r_ui2 = client.get("/api/ui-preferences", headers=hdr)
        assert r_ui2.status_code == 200
        assert r_ui2.json()["values"].get("hermes.desktop.theme") == "midnight"

        # 3. /api/profiles: warm cache -> create profile + edit model + delete on disk -> immediate fresh reads
        r_p1 = client.get("/api/profiles", headers=hdr)
        assert r_p1.status_code == 200
        assert [p["name"] for p in r_p1.json()["profiles"]] == ["default"]
        assert r_p1.json()["profiles"][0]["model"] == "initial-model"

        # Simulate another process creating a named profile on disk
        alpha_dir = root / "profiles" / "alpha"
        alpha_dir.mkdir(parents=True)
        (alpha_dir / "config.yaml").write_text("model:\n  default: alpha-v1\n", encoding="utf-8")
        r_p2 = client.get("/api/profiles", headers=hdr)
        assert r_p2.status_code == 200
        by_name = {p["name"]: p for p in r_p2.json()["profiles"]}
        assert set(by_name) == {"default", "alpha"}
        assert by_name["alpha"]["model"] == "alpha-v1"

        # Simulate another process updating alpha's model on disk
        (alpha_dir / "config.yaml").write_text("model:\n  default: alpha-v2-updated\n", encoding="utf-8")
        r_p3 = client.get("/api/profiles", headers=hdr)
        assert r_p3.status_code == 200
        by_name3 = {p["name"]: p for p in r_p3.json()["profiles"]}
        assert by_name3["alpha"]["model"] == "alpha-v2-updated"


# ── 10. Token-Authenticated Scope & Read-Plane Loopback Scope (P2-C) ────────


def test_verify_request_scope_token_auth_and_read_plane_loopback_avoids_web_server(tmp_path, monkeypatch):
    import sys
    from hermes_cli.dashboard_auth.base import TokenPrincipal
    from hermes_cli.web_server_read_plane import create_read_plane_app

    # 1. token_authenticated requests succeed and isolate distinct token principals
    tok_app = FastAPI()
    tok_app.state.auth_required = True
    tok_app.state.ui_surface = "dashboard"

    @tok_app.middleware("http")
    async def _tok_mw(request: Request, call_next):
        tok = request.headers.get("x-test-tok")
        if tok == "empty-unprincipled":
            request.state.token_authenticated = True
            request.state.token_principal = None
        elif tok:
            request.state.token_authenticated = True
            request.state.token_principal = TokenPrincipal(
                principal=tok, provider="svc-token", scopes=("read",),
            )
        return await call_next(request)

    @tok_app.get("/probe")
    def _probe(request: Request):
        sc = swr.verify_request_scope(request)
        return {"principal_id": sc.principal_id, "auth_variant": sc.auth_variant}

    with TestClient(tok_app) as client:
        assert client.get("/probe").status_code == 401
        # token_authenticated=True with token_principal=None and empty credential digest MUST fail closed (401)
        assert client.get("/probe", headers={"x-test-tok": "empty-unprincipled"}).status_code == 401
        r1 = client.get("/probe", headers={"x-test-tok": "svc-a", "Authorization": "Bearer secret-a"})
        r2 = client.get("/probe", headers={"x-test-tok": "svc-b", "Authorization": "Bearer secret-b"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["auth_variant"] == "verified"
        assert r1.json()["principal_id"].startswith("token:")
        assert r1.json()["principal_id"] != r2.json()["principal_id"]

    # 1b. Non-gated :9120 loopback path resolves app_state cleanly via web_server._has_valid_session_token
    monkeypatch.delenv("HERMES_READ_PLANE_ONLY", raising=False)
    gw_app = FastAPI()
    gw_app.state.auth_required = False

    @gw_app.get("/gw-probe")
    def _gw_probe(request: Request):
        sc = swr.verify_request_scope(request)
        return {"principal_id": sc.principal_id, "auth_variant": sc.auth_variant}

    import hermes_cli.web_server as _ws
    monkeypatch.setattr(_ws, "_has_valid_session_token", lambda req: req.headers.get("x-hermes-session-token") == "gw-ok")
    with TestClient(gw_app) as client:
        assert client.get("/gw-probe").status_code == 401
        r_gw = client.get("/gw-probe", headers={"X-Hermes-Session-Token": "gw-ok"})
        assert r_gw.status_code == 200
        assert r_gw.json()["principal_id"].startswith("loopback:")
        assert r_gw.json()["auth_variant"] == "verified"

    # 2. Read-plane loopback verify_request_scope must NOT touch hermes_cli.web_server
    root = tmp_path / ".hermes"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-loopback-tok")

    rp_app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)

    @rp_app.get("/api/test-scope")
    def _rp_scope(request: Request):
        sc = swr.verify_request_scope(request)
        return {"principal_id": sc.principal_id, "auth_variant": sc.auth_variant}

    # Poison hermes_cli.web_server._has_valid_session_token if loaded to prove it is never called
    ws_mod = sys.modules.get("hermes_cli.web_server")
    if ws_mod is not None:
        monkeypatch.setattr(
            ws_mod,
            "_has_valid_session_token",
            lambda _req: (_ for _ in ()).throw(AssertionError("read-plane must not call web_server")),
        )

    with TestClient(rp_app) as client:
        resp = client.get(
            "/api/test-scope",
            headers={"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-loopback-tok"},
        )
        assert resp.status_code == 200
        assert resp.json()["principal_id"].startswith("loopback:")
        assert resp.json()["auth_variant"] == "verified"
