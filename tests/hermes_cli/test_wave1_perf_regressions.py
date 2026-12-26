"""Targeted regressions for Wave 1 backend perf, SWR cache, lock-convoy, and hot-route fixes."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.waiting import wait_until


# ── Item 1: Zero-migration projects/tree (include_preview=False) & Preview LRU ─


def test_projects_tree_hydrates_only_visible_previews_and_matches_full_parity(tmp_path, monkeypatch):
    from hermes_cli import profiles as profiles_mod, projects_db
    from hermes_cli.web_routers import profiles as routes
    from hermes_constants import get_hermes_home
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    from tests.persistence_sqlite.core._fork_store import SessionDB
    from tui_gateway import server as gw_server

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = get_hermes_home()
    root.mkdir(parents=True, exist_ok=True)
    home = root / "profiles" / "worker"
    home.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")
    routes._sidebar_profile_cache_clear()

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    with routes._hermes_home_scope(home), projects_db.connect_closing() as conn:
        projects_db.create_project(conn, name="ProjA", folders=[str(repo_a)])
        projects_db.create_project(conn, name="ProjB", folders=[str(repo_b)])

    db = SessionDB(db_path=home / "state.db")
    try:
        for i in range(5):
            sid = f"plain-{i}"
            db.create_session(sid, source="desktop", cwd=str(repo_a))
            db.set_session_title(sid, f"Plain {i}")
            db.append_message(sid, "user", f"hello plain {i}")
            db.connection.execute(
                "UPDATE sessions SET started_at=?, last_activity_at=? WHERE id=?",
                (100 + i, 100 + i, sid),
            )
        # Compression tip lineage
        db.create_session("comp-root", source="desktop", cwd=str(repo_b))
        db.set_session_title("comp-root", "CompRoot")
        db.append_message("comp-root", "user", "initial root prompt")
        db.end_session("comp-root", "compression")
        db.create_session("comp-tip", source="desktop", cwd=str(repo_b), parent_session_id="comp-root")
        db.set_session_title("comp-tip", "CompTip")
        db.append_message("comp-tip", "user", "compressed follow-up")
        db.connection.execute("UPDATE sessions SET started_at=50, last_activity_at=50 WHERE id='comp-root'")
        db.connection.execute("UPDATE sessions SET started_at=300, last_activity_at=300 WHERE id='comp-tip'")
        # Branched session
        db.create_session(
            "br-1", source="desktop", cwd=str(repo_b), parent_session_id="comp-root",
            model_config={"_branched_from": "comp-root", "fork_after_row_id": 1},
        )
        db.set_session_title("br-1", "Branched")
        db.append_message("br-1", "user", "branch point")
        db.connection.execute("UPDATE sessions SET started_at=250, last_activity_at=250 WHERE id='br-1'")
        # Unlinked session
        db.create_session("unlinked-1", source="desktop")
        db.set_session_title("unlinked-1", "Unlinked")
        db.append_message("unlinked-1", "user", "orphan msg")
        db.connection.commit()
    finally:
        db.close()

    # Capture oracle with full preview hydration.
    with routes._hermes_home_scope(home):
        from persistence_assembly import open_persistence_reader
        with open_persistence_reader(home / "state.db") as store:
            oracle_rows = gw_server._project_tree_rows(store, 50, include_preview=True)
            oracle_tree, _ = gw_server._build_project_tree(
                None, preview_limit=2, hydrate=False, session_limit=50,
                include_discovered=False, persistence=store, ranked_sessions=oracle_rows,
                include_preview=True,
            )

    row_calls = []
    tree_calls = []
    preview_ids_requested = []
    orig_rows = gw_server._project_tree_rows
    orig_tree = gw_server._build_project_tree
    orig_previews_for = SQLiteSessionRepository.previews_for

    def wrap_rows(store, limit, **kw):
        row_calls.append(kw.get("include_preview"))
        return orig_rows(store, limit, **kw)

    def wrap_tree(*args, **kw):
        tree_calls.append(kw.get("include_preview"))
        return orig_tree(*args, **kw)

    def wrap_previews_for(self, session_ids):
        preview_ids_requested.extend(str(s) for s in session_ids)
        return orig_previews_for(self, session_ids)

    monkeypatch.setattr(gw_server, "_project_tree_rows", wrap_rows)
    monkeypatch.setattr(gw_server, "_build_project_tree", wrap_tree)
    monkeypatch.setattr(SQLiteSessionRepository, "previews_for", wrap_previews_for)

    routes._sidebar_profile_cache_clear()
    payload = routes.get_profiles_projects_tree(preview_limit=2, session_limit=50, profile="worker")

    assert row_calls == [False]
    assert tree_calls == [False]
    # Only the top 2 visible sessions of ProjA (plain-4, plain-3), NOT plain-0/1/2, plus unlinked-1.
    assert "plain-0" not in preview_ids_requested
    assert "plain-1" not in preview_ids_requested
    assert "plain-2" not in preview_ids_requested
    assert "plain-4" in preview_ids_requested
    assert "plain-3" in preview_ids_requested
    assert set(payload["scoped_session_ids"]) == {
        "plain-0", "plain-1", "plain-2", "plain-3", "plain-4",
        "comp-tip", "br-1", "unlinked-1",
    }

    proj_a = next(p for p in payload["projects"] if p["label"] == "ProjA")
    oracle_a = next(p for p in oracle_tree["projects"] if p["label"] == "ProjA")
    assert [r["id"] for r in proj_a["previewSessions"]] == [r["id"] for r in oracle_a["previewSessions"]]
    assert [r.get("preview") for r in proj_a["previewSessions"]] == [r.get("preview") for r in oracle_a["previewSessions"]]
    assert len(proj_a["sessionIds"]) == 5

    proj_b = next(p for p in payload["projects"] if p["label"] == "ProjB")
    oracle_b = next(p for p in oracle_tree["projects"] if p["label"] == "ProjB")
    assert [r.get("preview") for r in proj_b["previewSessions"]] == [r.get("preview") for r in oracle_b["previewSessions"]]
    assert [r.get("first_branch_message") for r in proj_b["previewSessions"]] == [
        r.get("first_branch_message") for r in oracle_b["previewSessions"]
    ]


def test_preview_lru_survives_data_version_commits_and_bounds_size(tmp_path, monkeypatch):
    from hermes_cli import profiles as profiles_mod
    from hermes_cli.web_routers import profiles as routes
    from hermes_constants import get_hermes_home
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    from tests.persistence_sqlite.core._fork_store import SessionDB

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = get_hermes_home()
    root.mkdir(parents=True, exist_ok=True)
    home = root / "profiles" / "worker"
    home.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")
    routes._sidebar_profile_cache_clear()

    db = SessionDB(db_path=home / "state.db")
    try:
        for sid in ("s1", "s2", "s3", "s4"):
            db.create_session(sid, source="desktop")
            db.set_session_title(sid, sid)
            db.append_message(sid, "user", f"msg {sid}")
        db.connection.commit()
    finally:
        db.close()

    previews_calls = []
    orig_previews = SQLiteSessionRepository.previews_for

    def spy_previews(self, sids):
        previews_calls.append([str(s) for s in sids])
        return orig_previews(self, sids)

    monkeypatch.setattr(SQLiteSessionRepository, "previews_for", spy_previews)
    try:
        routes.get_profiles_projects_tree(preview_limit=4, session_limit=50, profile="worker")
        assert previews_calls and set(previews_calls[0]) == {"s1", "s2", "s3", "s4"}
        previews_calls.clear()

        # Unrelated commit bumps data_version; clear _SIDEBAR_PROFILE_CACHE only (preserve _PREVIEW_LRU).
        with sqlite3.connect(home / "state.db") as conn:
            conn.execute("UPDATE sessions SET title='renamed s1' WHERE id='s1'")
            conn.commit()
        with routes._SIDEBAR_PROFILE_CACHE_LOCK:
            routes._SIDEBAR_PROFILE_CACHE.clear()
        routes.invalidate_profile_cache(home)

        second = routes.get_profiles_projects_tree(preview_limit=4, session_limit=50, profile="worker")
        assert previews_calls == [], f"Unmodified sessions should reuse _PREVIEW_LRU: {previews_calls}"
        assert any(r["title"] == "renamed s1" for p in second["projects"] for r in p["previewSessions"])

        # Transcript revision bump on s2 misses _PREVIEW_LRU ONLY for s2.
        with sqlite3.connect(home / "state.db") as conn:
            conn.execute("UPDATE messages SET content='updated msg s2' WHERE session_id='s2'")
            conn.execute("UPDATE sessions SET transcript_revision=COALESCE(transcript_revision, 0) + 1 WHERE id='s2'")
            conn.commit()
        with routes._SIDEBAR_PROFILE_CACHE_LOCK:
            routes._SIDEBAR_PROFILE_CACHE.clear()
        routes.invalidate_profile_cache(home)

        third = routes.get_profiles_projects_tree(preview_limit=4, session_limit=50, profile="worker")
        assert previews_calls == [["s2"]]
        s2_row = next(r for p in third["projects"] for r in p["previewSessions"] if r["id"] == "s2")
        assert "updated msg s2" in s2_row["preview"]

        # Bounded LRU eviction check.
        monkeypatch.setattr(routes, "_PREVIEW_LRU_MAX_ENTRIES", 2)
        routes._preview_lru_put(("store", 1, 1), {"id": "a"}, {"preview": "pa"})
        routes._preview_lru_put(("store", 1, 1), {"id": "b"}, {"preview": "pb"})
        routes._preview_lru_put(("store", 1, 1), {"id": "c"}, {"preview": "pc"})
        with routes._PREVIEW_LRU_LOCK:
            assert len(routes._PREVIEW_LRU) <= 2
    finally:
        routes._sidebar_profile_cache_clear()


# ── Item 2: Two-Tier Hard-Key / Soft-Validator SWR Cache ──────────────────────


def test_swr_soft_drift_rate_limits_bg_refresh_and_evicts_on_corrupt_or_error(tmp_path, monkeypatch):
    from hermes_cli.web_routers import profile_sessions_cache as psc, profiles as routes
    from persistence.sqlite._state.health import mark_storage_corrupt, reset_storage_state

    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(psc, "_FRESH_TTL_SECONDS", 5.0)
    monkeypatch.setattr(psc, "_STALE_TTL_SECONDS", 30.0)
    monkeypatch.setattr(psc, "_REVALIDATE_MIN_INTERVAL_S", 5.0)
    routes._sidebar_profile_cache_clear()

    home = tmp_path / "p1"
    home.mkdir()
    db_path = home / "state.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t(x INTEGER)")
        conn.commit()

    monkeypatch.setattr(routes, "_cron_profile_home", lambda _p: ("p1", home))
    monkeypatch.setattr(psc, "subagent_listing_scope", lambda *a, **k: (False, None))

    builds = 0
    bg_gate = threading.Event()
    bg_entered = threading.Event()
    fail_mode = {"mode": None}

    @psc.profile_sessions_response_cache("sessions")
    def fake_sessions(
        profile: str = "p1",
        full: bool = False,
        archived: str = "exclude",
        order: str = "recent",
        source: str = "",
        sources: str = "",
        exclude_sources: str = "",
        *,
        snapshot=None,
    ):
        nonlocal builds
        builds += 1
        if builds >= 2 and fail_mode["mode"] == "block":
            bg_entered.set()
            assert bg_gate.wait(timeout=5.0)
        if fail_mode["mode"] == "raise":
            raise RuntimeError("store exploded during bg refresh")
        if fail_mode["mode"] == "corrupt_payload":
            return {"sessions": [], "storage": {"p1": "corrupt"}, "errors": []}
        return {"sessions": [{"id": f"build-{builds}", "started_at": 0}], "errors": [], "storage": {}}

    # 1. Cold build
    r1 = json.loads(fake_sessions().body)
    assert r1["sessions"][0]["id"] == "build-1"
    assert builds == 1

    # 2. Pure db_version drift -> serves stale build-1 IMMEDIATELY without blocking, kicks off 1 bg refresh.
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    clock[0] = 1002.0
    fail_mode["mode"] = "block"
    stale = json.loads(fake_sessions().body)
    assert stale["sessions"][0]["id"] == "build-1"
    assert bg_entered.wait(timeout=5.0)
    # Concurrent reader during blocked bg refresh also gets build-1 immediately without starting another build.
    assert json.loads(fake_sessions().body)["sessions"][0]["id"] == "build-1"
    fail_mode["mode"] = None
    bg_gate.set()
    wait_until(lambda: json.loads(fake_sessions().body)["sessions"][0]["id"] == "build-2", timeout=5.0)
    assert builds == 2

    # 3. Rapid commit inside _REVALIDATE_MIN_INTERVAL_S (<5s since 1002.0) serves build-2 and throttles bg rebuild.
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO t VALUES (2)")
        conn.commit()
    clock[0] = 1004.0
    assert json.loads(fake_sessions().body)["sessions"][0]["id"] == "build-2"
    time.sleep(0.05)  # health: allow HX013 -- brief grace window to prove throttled background rebuild does not fire
    assert builds == 2

    # 4. Past min interval (>= 1007.0), bg revalidation failure EVICTS the stale healthy entry!
    clock[0] = 1008.0
    fail_mode["mode"] = "corrupt_payload"
    first_after_interval = json.loads(fake_sessions().body)
    assert first_after_interval["sessions"][0]["id"] == "build-2"
    wait_until(
        lambda: json.loads(fake_sessions().body).get("storage") == {"p1": "corrupt"},
        timeout=5.0,
        what="eviction of stale healthy entry after failing bg revalidation",
    )

    # 5. Also verify storage health latch (Hard Key) is NEVER served stale.
    fail_mode["mode"] = None
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO t VALUES (3)")
        conn.commit()
    healthy = json.loads(fake_sessions().body)
    assert healthy["sessions"][0]["id"].startswith("build-")
    mark_storage_corrupt(db_path, "structural corruption")
    try:
        corrupt_now = json.loads(fake_sessions().body)
        assert corrupt_now["sessions"][0]["id"] != healthy["sessions"][0]["id"]
    finally:
        reset_storage_state(db_path)


def test_swr_response_cache_put_rejects_older_generations():
    from hermes_cli.web_routers import profile_sessions_cache as psc

    cache = psc._ResponseBytesCache()
    snap_rev1 = psc.ListingSnapshot(
        (("p", "default"),),
        (psc._ProfileVersion("default", "/h", "/h", (1, 1), (0, 1), "ok", (False, None)),),
        None,
        (("default", Path("/h")),),
        soft_validator=(("default", 1),),
    )
    snap_rev2 = psc.ListingSnapshot(
        (("p", "default"),),
        (psc._ProfileVersion("default", "/h", "/h", (1, 1), (0, 2), "ok", (False, None)),),
        None,
        (("default", Path("/h")),),
        soft_validator=(("default", 2),),
    )
    now = time.time()
    cache.put(
        snap_rev2,
        psc._WireResponse(b"rev2", 200, (), now, now + 10, now + 30, time.monotonic(), soft_validator=(("default", 2),), build_seq=10),
    )
    # Older Hard-Key revision (rev1) must NOT overwrite or insert alongside newer rev2.
    cache.put(
        snap_rev1,
        psc._WireResponse(b"rev1-stale", 200, (), now + 1, now + 10, now + 30, time.monotonic(), soft_validator=(("default", 1),), build_seq=11),
    )
    assert snap_rev1 not in cache.entries
    assert cache.entries[snap_rev2].body == b"rev2"

    # Older soft_validator must NOT overwrite when cache already holds current_soft.
    cache.put(
        snap_rev2,
        psc._WireResponse(b"older-soft", 200, (), now + 1, now + 10, now + 30, time.monotonic(), soft_validator=(("default", 1),), build_seq=12),
        current_soft=(("default", 2),),
    )
    assert cache.entries[snap_rev2].body == b"rev2"

    # Lower build_seq must NOT overwrite higher build_seq.
    cache.put(
        snap_rev2,
        psc._WireResponse(b"older-seq", 200, (), now + 1, now + 10, now + 30, time.monotonic(), soft_validator=(("default", 2),), build_seq=5),
    )
    assert cache.entries[snap_rev2].body == b"rev2"


def test_patch_session_forces_synchronous_read_your_writes_under_swr(tmp_path, monkeypatch):
    from hermes_cli import profiles as profiles_mod
    from hermes_cli.web_routers import profiles as routes, sessions as session_routes
    from hermes_constants import get_hermes_home
    from tests.persistence_sqlite.core._fork_store import SessionDB

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = get_hermes_home()
    root.mkdir(parents=True, exist_ok=True)
    home = root / "profiles" / "worker"
    home.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")
    routes._sidebar_profile_cache_clear()

    from hermes_constants import get_hermes_home as _ghh
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    monkeypatch.setenv("HERMES_HOME", str(root))

    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "rw-1", "desktop", title="Before Title")
        seed_messages(store, "rw-1", {"role": "user", "content": "hello"})

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    with TestClient(app) as client:
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
        warm = client.get("/api/profiles/sessions", params={"profile": "worker", "limit": 10}).json()
        assert warm["sessions"][0]["title"] == "Before Title"

        # Rename via PATCH -> must invalidate revision Hard Key so next GET sees it synchronously.
        patch_resp = client.patch(
            "/api/sessions/rw-1",
            json={
                "profile": "worker",
                "title": "After Patch",
                "request_id": "req-swr-ryw-1",
                "expected_revision": 0,
            },
        )
        assert patch_resp.status_code == 200, patch_resp.text

        immediate = client.get("/api/profiles/sessions", params={"profile": "worker", "limit": 10}).json()
        assert immediate["sessions"][0]["title"] == "After Patch"
        tree = client.get("/api/profiles/projects/tree", params={"profile": "worker"}).json()
        assert any(r["title"] == "After Patch" for p in tree["projects"] for r in p["previewSessions"])


# ── Item 3: Monster Lock-Convoy Bodies & Config Read Pool ─────────────────────


def test_messaging_platform_payloads_parses_config_once_for_all_platforms(tmp_path, monkeypatch):
    from gateway import config as gw_config
    from hermes_cli.web_routers import messaging as msg_router

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("platforms:\n  telegram:\n    enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    entries = msg_router._messaging_platform_catalog()
    assert len(entries) >= 10

    gw_calls = 0
    prof_calls = 0

    def count_gw():
        nonlocal gw_calls
        gw_calls += 1
        return SimpleNamespace(platforms={})

    def count_prof():
        nonlocal prof_calls
        prof_calls += 1
        return {"platforms": {"telegram": {"home_channel": "123"}}}

    monkeypatch.setattr(gw_config, "load_gateway_config", count_gw)
    monkeypatch.setattr(msg_router, "load_config", count_prof)
    monkeypatch.setattr(msg_router, "read_runtime_status", lambda **_kw: {})
    monkeypatch.setattr(msg_router, "served_profile_runtime", lambda *_a, **_kw: {})
    monkeypatch.setattr(msg_router, "_relay_channel_view", lambda _home: (frozenset(), False))
    monkeypatch.setattr(msg_router, "load_env", lambda **_kw: {})

    unscoped = msg_router._platform_payloads(None, entries)
    assert len(unscoped) == len(entries)
    assert gw_calls == 1, f"expected 1 gateway config parse, got {gw_calls}"

    scoped = msg_router._platform_payloads(home, entries)
    assert len(scoped) == len(entries)
    assert prof_calls == 1, f"expected 1 profile config parse, got {prof_calls}"


def test_plugin_catalog_hot_hits_preserve_failure_state_and_skip_reclone(tmp_path, monkeypatch):
    from hermes_cli import catalog_platform_listing as cpl, plugin_catalog as pc

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    live_file = cache_dir / "plugin-catalog.json"
    doc = {
        "generated_at": "2026-09-22T10:00:00Z",
        "entries": [
            {
                "name": "p1",
                "repo": "https://github.com/NousResearch/p1",
                "sha": "a" * 40,
                "description": "P1 platform.",
                "maintainer": "Nous",
                "tier": "official",
                "category": "platform",
            }
        ],
        "removed": [{"name": "evil", "reason": "cve"}],
    }
    live_file.write_text(json.dumps(doc), encoding="utf-8")
    tree_dir = tmp_path / "catalog"
    tree_dir.mkdir()
    (tree_dir / "p1.yaml").write_text(
        f"name: p1\nrepo: https://github.com/NousResearch/p1\nsha: {'a' * 40}\ndescription: P1\nmaintainer: Nous\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(pc, "_live_cache_path", lambda: live_file)
    monkeypatch.setattr(pc, "get_catalog_dir", lambda: tree_dir)
    monkeypatch.setattr(pc, "_in_tree_catalog_time", 1000.0)
    pc._CATALOG_CACHE.clear()
    pc._LIVE_CATALOG_CACHE.clear()
    pc._LIVE_REMOVED_CACHE.clear()

    # Cold load initializes caches; then set failure deadline sentinel.
    first = pc.load_catalog_live()
    assert [e.name for e in first] == ["p1"]
    pc._live_fetch_failed_until = 98765.0

    # Hot hits must not touch json.loads, yaml.safe_load, or mutate _live_fetch_failed_until.
    with patch.object(pc.json, "loads", side_effect=AssertionError("must not re-parse JSON on hot hit")), \
            patch.object(pc.yaml, "safe_load", side_effect=AssertionError("must not re-parse YAML on hot hit")):
        second = pc.load_catalog_live()
        assert [e.name for e in second] == ["p1"]
        assert pc._live_fetch_failed_until == 98765.0

    # Mutating a cloned result never poisons the internal cache.
    second[0].description = "dirty"
    assert pc.load_catalog_live()[0].description == "P1 platform."

    # available_catalog_platforms skips _clone_entry entirely when unpatched.
    from hermes_cli import default_plugins
    monkeypatch.setattr(default_plugins, "fetch_allowed", lambda _home: True)
    monkeypatch.setattr(cpl, "installed_catalog_names", frozenset)
    with patch.object(pc, "_clone_entry", side_effect=AssertionError("available_catalog_platforms must not clone")):
        rows = cpl.available_catalog_platforms(provided=())
    assert [r.name for r in rows] == ["p1"]


def test_tools_config_vision_probe_uses_aux_probe_mode(monkeypatch):
    import agent.auxiliary_client as aux_mod
    from hermes_cli import tools_config

    entered_probe_mode = []
    orig_aux_probe = aux_mod.aux_probe_mode

    @contextmanager
    def spy_aux_probe():
        entered_probe_mode.append(True)
        with orig_aux_probe():
            yield

    monkeypatch.setattr(aux_mod, "aux_probe_mode", spy_aux_probe)

    def check_probe_active():
        assert aux_mod._aux_probe_active() is True
        return (None, "mock-model")

    monkeypatch.setattr(aux_mod, "resolve_vision_provider_client", check_probe_active)
    assert tools_config._toolset_has_keys("vision", config={}) is True
    assert entered_probe_mode == [True]


def test_config_read_uses_config_read_pool_while_writer_uses_profile_scope(tmp_path, monkeypatch):
    from hermes_cli import web_server_profiles
    from hermes_cli.web_routers import config_env

    home = tmp_path / ".hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("dashboard:\n  theme: default\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    seen_threads: list[str] = []
    real_load = config_env.load_config

    def record_thread(*a, **kw):
        seen_threads.append(threading.current_thread().name)
        return real_load(*a, **kw)

    monkeypatch.setattr(config_env, "load_config", record_thread)

    acquired = threading.Event()
    release = threading.Event()

    def hold_skills_lock():
        with web_server_profiles._SKILLS_PROFILE_LOCK:
            acquired.set()
            release.wait(5.0)

    t = threading.Thread(target=hold_skills_lock)
    t.start()
    try:
        assert acquired.wait(5.0)
        t0 = time.monotonic()
        res = asyncio.run(config_env.get_config())
        elapsed = time.monotonic() - t0
        assert isinstance(res, dict)
        assert elapsed < 0.5
        assert seen_threads and seen_threads[0].startswith("config-read")
    finally:
        release.set()
        t.join(timeout=5.0)


# ── Item 4: Hammered Hot Read Routes (profiles, git, hardware/local-models) ───


def test_roster_host_cache_coalesces_polls_and_invalidates_on_mutations(tmp_path, monkeypatch):
    import hermes_cli.gateway as cli_gw
    from gateway import host_attach, host_topology, status
    from hermes_cli import gateway_multiplex_served, web_server_gateway
    from hermes_cli.web_routers import profiles as profiles_routes
    import hermes_constants

    root = tmp_path / ".hermes"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    worker = root / "profiles" / "a"
    worker.mkdir(parents=True)
    (worker / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    monkeypatch.setattr(web_server_gateway, "_ROSTER_HOST_TTL_S", 3.0)
    web_server_gateway.invalidate_roster_host_cache()

    identifies = 0
    shared = SimpleNamespace(pid=101, home=str(root), create_time=1, profiles=("default", "a"))

    def fake_probe_host(_ttl=0.0):
        nonlocal identifies
        identifies += 1
        return SimpleNamespace(
            pid=101, hermes_home=str(root), home=str(root),
            profile_label="default",
            profiles=("default", "a"), served_known=True,
            serves=lambda n: n in ("default", "a"),
        )

    monkeypatch.setattr(host_topology, "host_gateway_topology", lambda: shared)
    monkeypatch.setattr(host_attach, "_probe_host_gateway", fake_probe_host)
    monkeypatch.setattr(cli_gw, "_tenant_gateway", lambda h: h)
    monkeypatch.setattr(status, "get_running_pid", lambda *a, **k: 101)
    monkeypatch.setattr(status, "read_runtime_status", lambda *a: {"served_profiles": ["default", "a"]})
    monkeypatch.setattr(status, "get_runtime_status_running_pid", lambda *a, **k: None)
    monkeypatch.setattr(gateway_multiplex_served, "live_default_gateway_pid", lambda: None)

    for _ in range(4):
        asyncio.run(profiles_routes.list_profiles_endpoint())
    assert identifies == 1, f"expected 1 coalesced host probe across 4 polls, got {identifies}"

    # Explicit lifecycle invalidation forces a fresh probe on next read.
    web_server_gateway.invalidate_roster_host_cache()
    asyncio.run(profiles_routes.list_profiles_endpoint())
    assert identifies == 2


def test_git_status_cache_invalidates_on_mutations_and_home_epoch_race(tmp_path, monkeypatch):
    import subprocess
    from hermes_cli import web_git
    from hermes_cli.web_routers import git as router

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)

    monkeypatch.setattr(router, "_GIT_STATUS_CACHE_TTL_S", 3.0)
    router.invalidate_git_status_cache(all_roots=True)

    calls = 0
    orig_status = web_git.repo_status

    def counted_status(path):
        nonlocal calls
        calls += 1
        return orig_status(path)

    monkeypatch.setattr(web_git, "repo_status", counted_status)

    async def exercise():
        s1 = await router.git_status_route(str(tmp_path))
        s1["changed"] = -99
        s2 = await router.git_status_route(str(tmp_path))
        assert s2["changed"] == 0
        assert calls == 1

        # Mutation route invalidation clears cache immediately.
        (tmp_path / "f.txt").write_text("v2\n", encoding="utf-8")
        assert (await router.git_status_route(str(tmp_path)))["changed"] == 0  # still cached inside 3s
        await router.git_stage_route(router.GitFileBody(path=str(tmp_path), file="f.txt"))
        s3 = await router.git_status_route(str(tmp_path))
        assert s3["staged"] == 1
        assert calls == 2

    asyncio.run(exercise())

    # Mid-flight invalidation via all_roots=True (home_epoch) must prevent stale probe result caching.
    router.invalidate_git_status_cache(all_roots=True)
    entered, release = threading.Event(), threading.Event()
    midflight_calls = 0

    def slow_probe(path):
        nonlocal midflight_calls
        midflight_calls += 1
        if midflight_calls == 1:
            entered.set()
            assert release.wait(timeout=5.0)
            return {"stale": True, "changed": 0}
        return {"stale": False, "changed": 1}

    monkeypatch.setattr(web_git, "repo_status", slow_probe)

    async def race():
        task = asyncio.create_task(router.git_status_route(str(tmp_path)))
        await asyncio.to_thread(entered.wait, 5.0)
        router.invalidate_git_status_cache(all_roots=True)
        release.set()
        res1 = await task
        assert res1["stale"] is True
        res2 = await router.git_status_route(str(tmp_path))
        assert res2["stale"] is False
        assert midflight_calls == 2

    asyncio.run(race())


def test_hardware_probe_budget_and_local_models_static_verdict(monkeypatch):
    from hermes_cli.local_runtime import hardware
    from hermes_cli.web_routers import local_models as lm

    lm.invalidate_local_hardware_cache()
    with hardware._ram_cache_lock:
        hardware._ram_cache = None

    engine_calls = 0

    def fake_engine():
        nonlocal engine_calls
        engine_calls += 1

    meminfo_calls = 0

    def fake_meminfo():
        nonlocal meminfo_calls
        meminfo_calls += 1
        return "MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n"

    monkeypatch.setattr(hardware, "_configured_engine", fake_engine)
    monkeypatch.setattr(hardware, "_nvidia_vram", lambda: None)
    monkeypatch.setattr(hardware, "_unified_pool_bytes", lambda *a: None)
    monkeypatch.setattr(hardware, "_accelerator_device", lambda *a, **k: None)
    monkeypatch.setattr(hardware, "_windows_memory_status", lambda: None)
    monkeypatch.setattr(hardware, "_linux_meminfo_text", fake_meminfo)
    monkeypatch.setattr(hardware.sys, "platform", "linux")
    monkeypatch.setattr(hardware, "_RAM_CACHE_TTL_S", 3.0)
    monkeypatch.setattr(hardware, "_cached_nvidia_gpu_query", lambda: None)

    budget = hardware.probe_budget()
    assert budget.uma is True
    assert engine_calls <= 1, f"probe_budget called _configured_engine {engine_calls} times"
    assert meminfo_calls == 1

    payload1 = lm.local_models_hardware()
    assert payload1["ram_total_bytes"] == 16777216 * 1024
    engine_after_first = engine_calls

    payload2 = lm.local_models_hardware()
    assert payload2 == payload1
    assert engine_calls == engine_after_first
    assert meminfo_calls == 1


def test_skills_catalog_ttl_expires_for_inplace_edit_despite_revalidations(tmp_path, monkeypatch):
    """Group B P1-1: signature-match revalidation advances validated_at only, keeping the 30s scan TTL intact."""
    import tools.skills_tool as st
    from agent import skill_utils

    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "alpha"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: alpha\ndescription: original description\n---\nBody\n", encoding="utf-8")

    now = [1000.0]
    monkeypatch.setattr(st, "_SKILLS_CACHE", {})
    monkeypatch.setattr(st, "_SKILLS_CACHE_TTL_SECONDS", 30.0)
    monkeypatch.setattr(st, "_SKILLS_REVALIDATE_MIN_S", 5.0)
    monkeypatch.setattr(st.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(st, "skill_search_dirs", lambda: ([(skill_utils.TIER_LOCAL, skills_dir)], skills_dir))
    monkeypatch.setattr(st, "_get_disabled_skill_names", lambda: set())

    # Freeze scan signature to simulate same-stat / coarse-mtime in-place edit that signature misses.
    sig_calls = [0]
    def fixed_sig(dirs, disabled):
        sig_calls[0] += 1
        return (tuple((str(d), ("fixed",)) for d in dirs), frozenset(disabled), "linux")

    monkeypatch.setattr(st, "_skills_scan_signature", fixed_sig)

    # Initial scan at t=1000
    rows0 = st._skill_catalog()
    assert [r["description"] for r in rows0] == ["original description"]
    assert sig_calls[0] == 1

    # Edit SKILL.md in-place while signature stays unchanged.
    skill_md.write_text("---\nname: alpha\ndescription: updated description!\n---\nBody\n", encoding="utf-8")

    # Repeated polls every 6s trigger signature-match revalidation (at t=1006, 1012, 1018, 1024),
    # advancing validated_at without extending the original 30s scan TTL!
    for step in (1006.0, 1012.0, 1018.0, 1024.0):
        now[0] = step
        rows = st._skill_catalog()
        assert [r["description"] for r in rows] == ["original description"]
    assert sig_calls[0] == 5

    # Fast path within 5s of validated_at=1024 skips signature walk.
    now[0] = 1026.0
    assert [r["description"] for r in st._skill_catalog()] == ["original description"]
    assert sig_calls[0] == 5

    # At t=1031 (> 30s since original scan at t=1000), cache MUST expire and rescan SKILL.md!
    now[0] = 1031.0
    rows_after = st._skill_catalog()
    assert [r["description"] for r in rows_after] == ["updated description!"]


def test_local_models_hardware_verdict_ttl_and_unified_nvidia_not_clamped(monkeypatch):
    """Group B P1-6: static hardware verdict expires after 60s TTL and never clamps unified NVIDIA pool to RAM."""
    from hermes_cli.local_runtime import hardware
    from hermes_cli.web_routers import local_models as lm

    lm.invalidate_local_hardware_cache()
    with hardware._ram_cache_lock:
        hardware._ram_cache = None

    now = [2000.0]
    monkeypatch.setattr(lm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hardware, "_configured_engine", lambda: None)
    monkeypatch.setattr(hardware, "_model_engine_backend", lambda: "cuda")
    monkeypatch.setattr(hardware, "_accelerator_device", lambda *a, **k: None)
    monkeypatch.setattr(hardware, "_windows_memory_status", lambda: None)
    monkeypatch.setattr(hardware, "_RAM_CACHE_TTL_S", 0.0)
    monkeypatch.setattr(hardware, "_linux_meminfo_text", lambda: "MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n")
    monkeypatch.setattr(hardware.sys, "platform", "linux")
    monkeypatch.setattr(hardware, "_cached_nvidia_gpu_query", lambda: None)

    # 1. Transient nvidia-smi miss -> cached as uma_ram, then recovers once 60s TTL elapses.
    nvidia_state = [None]
    monkeypatch.setattr(hardware, "_nvidia_vram", lambda: nvidia_state[0])
    monkeypatch.setattr(hardware, "_unified_pool_bytes", lambda *a: None)

    p1 = lm.local_models_hardware()
    assert p1["uma"] is True

    # nvidia-smi recovers while within TTL; still cached briefly, then re-probed after 60s TTL.
    nvidia_state[0] = (24 << 30, 20 << 30, "RTX Test", 1)
    now[0] = 2010.0
    p_mid = lm.local_models_hardware()
    assert p_mid["uma"] is True  # inside 60s TTL

    now[0] = 2061.0
    p_recovered = lm.local_models_hardware()
    assert p_recovered["uma"] is False
    assert p_recovered["vram_total_bytes"] == 24 << 30

    # 2. Unified-memory NVIDIA pool larger than OS RAM (carve-out) must NOT be clamped to ram_total on cache hit!
    lm.invalidate_local_hardware_cache()
    unified_bytes = 64 << 30  # larger than 16 GiB OS RAM
    nvidia_state[0] = (48 << 30, 40 << 30, "GB10 Unified", 2)
    monkeypatch.setattr(hardware, "_unified_pool_bytes", lambda *a: unified_bytes)

    now[0] = 3000.0
    u1 = lm.local_models_hardware()
    assert u1["uma"] is True
    assert u1["vram_total_bytes"] == unified_bytes

    now[0] = 3005.0
    u2 = lm.local_models_hardware()
    assert u2["uma"] is True
    assert u2["vram_total_bytes"] == unified_bytes
    assert u2["vram_usable_bytes"] == u1["vram_usable_bytes"]


def test_roster_host_coalesced_followers_hit_cache_without_reprobing(monkeypatch):
    """Group B P2: _ROSTER_HOST_CACHE is populated before waiter.set() so woken followers never re-probe."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from hermes_cli import web_server_gateway as wsg

    wsg.invalidate_roster_host_cache()
    entered = threading.Event()
    release = threading.Event()
    probe_calls = 0

    def slow_probe():
        nonlocal probe_calls
        probe_calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return ("topo", "host")

    waiters_blocked = [0]
    waiters_lock = threading.Lock()
    monkeypatch.setattr(wsg, "_probe_roster_host_uncached", slow_probe)
    monkeypatch.setattr(wsg, "_ROSTER_HOST_TTL_S", 5.0)

    from tests.waiting import wait_until

    with ThreadPoolExecutor(max_workers=4) as pool:
        leader = pool.submit(wsg._roster_host)
        assert entered.wait(timeout=5.0)
        with wsg._ROSTER_HOST_LOCK:
            flight_waiter = next(iter(wsg._ROSTER_HOST_FLIGHTS.values()))
        orig_wait = flight_waiter.wait

        def counting_wait(timeout=None):
            with waiters_lock:
                waiters_blocked[0] += 1
            return orig_wait(timeout=timeout)

        flight_waiter.wait = counting_wait
        followers = [pool.submit(wsg._roster_host) for _ in range(3)]
        wait_until(lambda: waiters_blocked[0] == 3, timeout=5.0, what="followers blocked on leader waiter")
        release.set()
        results = [leader.result(timeout=5.0), *[f.result(timeout=5.0) for f in followers]]

    assert results == [("topo", "host")] * 4
    assert probe_calls == 1, f"expected 1 coalesced probe across 4 callers, got {probe_calls}"


def test_ws_known_rpc_methods_zero_alloc_view(monkeypatch):
    """PR1 P2: ws._KNOWN_RPC_METHODS reflects live server._methods + CANONICAL_METHODS without set union allocs."""
    from tui_gateway import server as gw_server
    from tui_gateway import ws

    assert "session.info" in ws._KNOWN_RPC_METHODS
    assert "nonexistent.method.xyz" not in ws._KNOWN_RPC_METHODS
    fake_methods = dict(gw_server._methods)
    fake_methods["custom.dynamic.method"] = lambda *_a: {}
    monkeypatch.setattr(gw_server, "_methods", fake_methods)
    assert "custom.dynamic.method" in ws._KNOWN_RPC_METHODS
