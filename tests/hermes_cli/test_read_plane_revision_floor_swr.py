"""Comprehensive U7A tests: revision-floor SWR, structure triggers, Portal REST paging, and :9121 RO warning silence."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import threading
import time

import hermes_bootstrap  # settle one-time bootstrap before per-test home_io_guard
import pytest
from starlette.testclient import TestClient

from hermes_cli import profiles as profiles_mod, projects_db
from hermes_cli.sqlite_safe_read import close_data_version_probes
from hermes_cli.web_routers import profile_sessions_cache as psc
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_server_read_plane import create_read_plane_app
from persistence_assembly import open_persistence, profile_scope
from tests.persistence_sqlite.core._fork_store import SessionDB


def _seed_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    close_data_version_probes()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "u7a-test-token")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")
    profiles_router._sidebar_profile_cache_clear()
    proj_dir = tmp_path / "proj-a"
    proj_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    db = SessionDB(db_path=root / "state.db")
    try:
        db.connection.execute(
            "INSERT INTO sessions (id, source, title, started_at, last_activity_at, message_count, cwd, last_read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("sess-1", "cli", "First Chat", now - 60, now - 60, 2, str(proj_dir), None),
        )
        db.connection.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("sess-1", "user", "hello one", now - 60),
        )
        db.connection.execute(
            "INSERT INTO sessions (id, source, title, started_at, last_activity_at, message_count, cwd, last_read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("sess-2", "cli", "Second Chat", now - 30, now - 30, 2, str(proj_dir), None),
        )
        db.connection.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("sess-2", "user", "hello two", now - 30),
        )
        db.connection.commit()
    finally:
        db.close()
    prev_rp = os.environ.pop("HERMES_READ_PLANE_ONLY", None)
    try:
        with projects_db.connect_closing(root / "projects.db") as conn:
            projects_db.create_project(conn, name="ProjA", folders=[str(proj_dir)])
    finally:
        if prev_rp is not None:
            os.environ["HERMES_READ_PLANE_ONLY"] = prev_rp
    return root


def test_real_event_mark_read_and_cursor_frame_revisions(tmp_path, monkeypatch):
    """Invariant #2: mark-read -> real emitted sessions.changed -> X-Hermes-Min-Revision -> unread=false."""
    from tui_gateway import change_watcher, session_change_cursor
    from tui_gateway.change_notice_log import ChangeNoticeLog

    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setattr(change_watcher, "_watched_profile_homes", lambda: {"default": root})
    monkeypatch.setattr(change_watcher, "_change_notice_log", ChangeNoticeLog())
    session_change_cursor.reset_for_tests()

    # Seed real change_watcher baseline (also seeds session_change_cursor)
    before = change_watcher._sessions_sig()
    change_watcher._seed_sessions_fingerprints(before)

    # Register a cursor subscriber so pump() emits a real cursor frame
    sent_cursor_frames: list[dict] = []
    sub_token = object()
    session_change_cursor.subscribe(sub_token, True)

    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u7a-test-token"}

    try:
        with TestClient(app) as client:
            r1 = client.get("/api/profiles/sessions?profile=default", headers=headers)
            assert r1.status_code == 200
            row1 = next(s for s in r1.json()["sessions"] if s["id"] == "sess-1")
            assert row1.get("last_read_at") is None

            r1_side = client.get("/api/profiles/sessions/sidebar?recents_profile=default", headers=headers)
            assert r1_side.status_code == 200

            # Capture initial structure_revision before mark-read
            ok0, state0 = psc.read_store_revision_state(root / "state.db")
            assert ok0 and state0.list_revision is not None and state0.structure_revision is not None

            # Perform mark-read directly in state.db (simulating :9120 writer)
            mark_ts = time.time()
            with sqlite3.connect(root / "state.db") as conn:
                conn.execute("UPDATE sessions SET last_read_at = ? WHERE id = ?", (mark_ts, "sess-1"))
                conn.commit()

            # Emit REAL sessions.changed payload via change_watcher
            after = change_watcher._sessions_sig()
            payload = change_watcher._sessions_changed_payload(before, after)
            assert payload is not None
            assert payload["profiles"] == ["default"]
            change = payload["changes"][0]
            assert change["profile"] == "default"
            assert change["seq"] >= 1
            assert change["list_revision"] > state0.list_revision
            # Mark-read is non-structural: structure_revision stays stable!
            assert change["structure_revision"] == state0.structure_revision
            assert isinstance(change["store_schema_cookie"], int)

            # Also verify cursor frame carries durable revisions
            session_change_cursor.pump(
                lambda _targets, frame: sent_cursor_frames.append(frame),
                live=[sub_token],
                now=time.monotonic() + 10.0,
            )
            assert sent_cursor_frames
            cursor_frame = sent_cursor_frames[-1]
            assert cursor_frame["list_revision"] == change["list_revision"]
            assert cursor_frame["structure_revision"] == change["structure_revision"]
            assert cursor_frame["store_schema_cookie"] == change["store_schema_cookie"]

            # Drive X-Hermes-Min-Revision from the REAL emitted sessions.changed event!
            min_rev_hdr = f"{change['profile']}={change['list_revision']}@{change['store_schema_cookie']}"
            r2 = client.get(
                "/api/profiles/sessions?profile=default",
                headers={**headers, "X-Hermes-Min-Revision": min_rev_hdr},
            )
            assert r2.status_code == 200
            assert r2.headers.get("X-Hermes-Cache-Stale") is None
            row2 = next(s for s in r2.json()["sessions"] if s["id"] == "sess-1")
            assert row2["last_read_at"] == pytest.approx(mark_ts, abs=1e-3)

            r2_side = client.get(
                "/api/profiles/sessions/sidebar?recents_profile=default",
                headers={**headers, "X-Hermes-Min-Revision": min_rev_hdr},
            )
            assert r2_side.status_code == 200
            side_row = next(s for s in r2_side.json()["recents"]["sessions"] if s["id"] == "sess-1")
            assert side_row["last_read_at"] == pytest.approx(mark_ts, abs=1e-3)
    finally:
        session_change_cursor.reset_for_tests()


def test_absent_and_unparseable_floor_default_to_current_db_revision(tmp_path, monkeypatch):
    """iOS and pre-U10B clients (no/invalid X-Hermes-Min-Revision) always see fresh mark-read."""
    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u7a-test-token"}

    with TestClient(app) as client:
        r1 = client.get("/api/profiles/sessions?profile=default", headers=headers)
        assert r1.status_code == 200
        assert next(s for s in r1.json()["sessions"] if s["id"] == "sess-1").get("last_read_at") is None

        # Mark read in DB
        mark_ts = time.time()
        with sqlite3.connect(root / "state.db") as conn:
            conn.execute("UPDATE sessions SET last_read_at = ? WHERE id = ?", (mark_ts, "sess-1"))
            conn.commit()

        # Absent floor -> defaults to current_db_revision -> fresh!
        r2 = client.get("/api/profiles/sessions?profile=default", headers=headers)
        assert r2.status_code == 200
        assert next(s for s in r2.json()["sessions"] if s["id"] == "sess-1")["last_read_at"] == pytest.approx(mark_ts, abs=1e-3)

        # Rename in DB, then send unparseable floor -> defaults to current_db_revision -> fresh!
        with sqlite3.connect(root / "state.db") as conn:
            conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Unparseable Floor Fresh", "sess-1"))
            conn.commit()

        r3 = client.get(
            "/api/profiles/sessions?profile=default",
            headers={**headers, "X-Hermes-Min-Revision": "not-a-valid-floor!!!"},
        )
        assert r3.status_code == 200
        assert next(s for s in r3.json()["sessions"] if s["id"] == "sess-1")["title"] == "Unparseable Floor Fresh"


def test_stale_hit_marks_header_and_304_validates_floor_and_cookie_mismatch_bypasses(tmp_path, monkeypatch):
    """Covers SWR stale hit + X-Hermes-Cache-Stale: 1, 304 floor validation, clamping, and cookie mismatch."""
    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u7a-test-token"}

    # Suppress background revalidate during deterministic assertions so cache stays at R1
    scheduled: list[tuple] = []

    def _capture_revalidate(self, key):
        scheduled.append(key)
        return False

    monkeypatch.setattr(psc._ResponseBytesCache, "try_begin_revalidate", _capture_revalidate)

    with TestClient(app) as client:
        ok1, st1 = psc.read_store_revision_state(root / "state.db")
        assert ok1 and st1.list_revision is not None and st1.schema_cookie is not None

        r1 = client.get("/api/profiles/sessions?profile=default", headers=headers)
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]

        # Non-structural edit bumps list_revision (R1 -> R2) while structure_revision stays unchanged
        with sqlite3.connect(root / "state.db") as conn:
            conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Updated Title R2", "sess-1"))
            conn.commit()
        ok2, st2 = psc.read_store_revision_state(root / "state.db")
        assert ok2 and st2.list_revision > st1.list_revision
        assert st2.structure_revision == st1.structure_revision

        # 1) Client with older floor R1@cookie gets fast stale hit + X-Hermes-Cache-Stale: 1
        r_stale = client.get(
            "/api/profiles/sessions?profile=default",
            headers={**headers, "X-Hermes-Min-Revision": f"default={st1.list_revision}@{st1.schema_cookie}"},
        )
        assert r_stale.status_code == 200
        assert r_stale.headers.get("X-Hermes-Cache-Stale") == "1"
        assert next(s for s in r_stale.json()["sessions"] if s["id"] == "sess-1")["title"] == "First Chat"
        assert scheduled  # background SWR revalidate was scheduled

        # 2) If-None-Match with older floor returns 304 + X-Hermes-Cache-Stale: 1
        r_304_stale = client.get(
            "/api/profiles/sessions?profile=default",
            headers={
                **headers,
                "If-None-Match": etag1,
                "X-Hermes-Min-Revision": f"default={st1.list_revision}@{st1.schema_cookie}",
            },
        )
        assert r_304_stale.status_code == 304
        assert r_304_stale.headers.get("X-Hermes-Cache-Stale") == "1"

        # 3) If-None-Match with newer floor R2 MUST NOT return stale 304 -> rebuilds and returns 200 fresh!
        r_fresh = client.get(
            "/api/profiles/sessions?profile=default",
            headers={
                **headers,
                "If-None-Match": etag1,
                "X-Hermes-Min-Revision": f"default={st2.list_revision}@{st2.schema_cookie}",
            },
        )
        assert r_fresh.status_code == 200
        assert r_fresh.headers.get("X-Hermes-Cache-Stale") is None
        assert next(s for s in r_fresh.json()["sessions"] if s["id"] == "sess-1")["title"] == "Updated Title R2"

        # 4) Clamping: bogus high floor 999999@cookie clamps to current_db_revision (cache hit, no thrash)
        r_clamped = client.get(
            "/api/profiles/sessions?profile=default",
            headers={**headers, "X-Hermes-Min-Revision": f"default=999999@{st2.schema_cookie}"},
        )
        assert r_clamped.status_code == 200
        assert r_clamped.headers.get("X-Hermes-Cache-Stale") is None

        # 5) Restored DB cookie mismatch bypasses stale client floor!
        with sqlite3.connect(root / "state.db") as conn:
            conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Post Restore Title", "sess-1"))
            conn.commit()
        r_cookie_mismatch = client.get(
            "/api/profiles/sessions?profile=default",
            headers={**headers, "X-Hermes-Min-Revision": f"default=1@{st2.schema_cookie + 999}"},
        )
        assert r_cookie_mismatch.status_code == 200
        assert r_cookie_mismatch.headers.get("X-Hermes-Cache-Stale") is None
        assert next(s for s in r_cookie_mismatch.json()["sessions"] if s["id"] == "sess-1")["title"] == "Post Restore Title"


def test_zero_to_n_message_count_and_last_activity_at_revision_and_recent_order(tmp_path, monkeypatch):
    """0 -> N message_count bumps structure+list; 1 -> 2 and last_activity_at bump list only; order=recent updates."""
    from persistence.sqlite.conversation._store._activity_coalescer import _apply_pending_ts

    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    db_path = root / "state.db"

    now = time.time()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, source, title, started_at, last_activity_at, message_count, cwd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess-zero", "cli", "Zero Msg", now - 120, now - 120, 0, str(tmp_path / "proj-a")),
        )
        conn.commit()

    ok0, s0 = psc.read_store_revision_state(db_path)
    assert ok0 and s0.list_revision is not None and s0.structure_revision is not None

    # 0 -> 1 message_count MUST bump BOTH list_revision and structure_revision
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE sessions SET message_count = 1 WHERE id = ?", ("sess-zero",))
        conn.commit()
    ok1, s1 = psc.read_store_revision_state(db_path)
    assert ok1
    assert s1.list_revision > s0.list_revision
    assert s1.structure_revision > s0.structure_revision

    # 1 -> 2 message_count bumps list_revision ONLY (structure_revision stays stable)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE sessions SET message_count = 2 WHERE id = ?", ("sess-zero",))
        conn.commit()
    ok2, s2 = psc.read_store_revision_state(db_path)
    assert ok2
    assert s2.list_revision > s1.list_revision
    assert s2.structure_revision == s1.structure_revision

    # Warm :9121 order=recent (sess-2 is newest at now - 30)
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u7a-test-token"}
    with TestClient(app) as client:
        r_before = client.get("/api/profiles/sessions?profile=default&order=recent", headers=headers)
        assert r_before.status_code == 200
        assert r_before.json()["sessions"][0]["id"] == "sess-2"

        # Update last_activity_at via _activity_coalescer._apply_pending_ts -> bumps list_revision!
        with sqlite3.connect(db_path) as conn:
            _apply_pending_ts(conn, "sess-1", now + 50)
            conn.commit()
        ok3, s3 = psc.read_store_revision_state(db_path)
        assert ok3
        assert s3.list_revision > s2.list_revision
        assert s3.structure_revision == s2.structure_revision

        # order=recent immediately reflects the new last_activity_at!
        r_after = client.get("/api/profiles/sessions?profile=default&order=recent", headers=headers)
        assert r_after.status_code == 200
        assert r_after.json()["sessions"][0]["id"] == "sess-1"


def test_fresh_existing_partially_migrated_and_reopened_db_triggers(tmp_path, monkeypatch):
    """Independent structure_revision trigger check falls back to list_revision on partial DB and heals on reopen."""
    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    db_path = root / "state.db"

    # 1) Fresh DB: both session_projection_revision and session_structure_revision present
    store = open_persistence(profile_scope(home=root))
    try:
        proj = store.maintenance.session_projection_revision()
        struct = store.maintenance.session_structure_revision()
        assert proj is not None and struct is not None
        assert proj[1] == struct[1]  # same schema cookie
    finally:
        store.close()

    # 2) Partially-migrated DB (drop 1 of 3 structure triggers):
    #    - existing 3-trigger session_projection_revision() STILL works!
    #    - session_structure_revision() returns None!
    #    - _hard_revision_key falls back cleanly to ("list", list_rev, cookie)!
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER sessions_structure_revision_update")
        conn.commit()

    ok_partial, st_partial = psc.read_store_revision_state(db_path)
    assert ok_partial
    assert st_partial.list_revision is not None
    assert st_partial.structure_revision is None
    hard_key = psc._hard_revision_key(ok_partial, st_partial)
    assert isinstance(hard_key, tuple) and hard_key[0] == "list"

    # 3) Reopen DB via open_persistence -> recreates missing trigger, advances schema cookie, restores structure_revision
    store2 = open_persistence(profile_scope(home=root))
    try:
        proj2 = store2.maintenance.session_projection_revision()
        struct2 = store2.maintenance.session_structure_revision()
        assert proj2 is not None and struct2 is not None
        assert struct2[1] > st_partial.schema_cookie
    finally:
        store2.close()


def test_portal_rest_paging_parity_and_subtree_cache_reuse(tmp_path, monkeypatch):
    """GET /api/profiles/projects/tree supports per_project_limit + pinned_ids + shelfSessions + subtree cache."""
    from tui_gateway import server as gateway_server

    root = _seed_store(tmp_path, monkeypatch)
    proj_dir = tmp_path / "proj-a"
    proj_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    # Add 2 more sessions in proj-a so there are 4 total (newest: sess-4, sess-3, sess-2, oldest: sess-1)
    with sqlite3.connect(root / "state.db") as conn:
        for idx, offset in ((3, 10), (4, 5)):
            sid = f"sess-{idx}"
            conn.execute(
                "INSERT INTO sessions (id, source, title, started_at, last_activity_at, message_count, cwd) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, "cli", f"Chat {idx}", now - offset, now - offset, 2, str(proj_dir)),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                (sid, "user", f"msg {idx}", now - offset),
            )
        conn.commit()

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    profiles_router._sidebar_profile_cache_clear()

    build_calls = []
    orig_build = gateway_server._build_project_tree

    def counting_build(*args, **kwargs):
        build_calls.append(True)
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(gateway_server, "_build_project_tree", counting_build)

    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u7a-test-token"}
    with TestClient(app) as client:
        r1 = client.get(
            "/api/profiles/projects/tree?profile=default&per_project_limit=2&pinned_ids=sess-1",
            headers=headers,
        )
        assert r1.status_code == 200
        data = r1.json()
        proj = next(p for p in data["projects"] if p.get("sessionCount", 0) >= 4)
        preview_ids = [s["id"] for s in proj["previewSessions"]]
        shelf_ids = [s["id"] for s in proj["shelfSessions"]]
        assert preview_ids == ["sess-4", "sess-3"]
        assert shelf_ids == ["sess-1"]
        assert proj["hasMore"] is True
        assert isinstance(proj["nextCursor"], str) and len(proj["nextCursor"]) > 0
        assert len(build_calls) == 1

        # Second call with different pinned_ids reuses the per-profile post-_build_project_tree subtree cache!
        r2 = client.get(
            "/api/profiles/projects/tree?profile=default&per_project_limit=2&pinned_ids=sess-2",
            headers=headers,
        )
        assert r2.status_code == 200
        proj2 = next(p for p in r2.json()["projects"] if p.get("sessionCount", 0) >= 4)
        assert [s["id"] for s in proj2["shelfSessions"]] == ["sess-2"]
        assert len(build_calls) == 1  # zero extra _build_project_tree calls!


def test_profiles_swr_alias_cache_and_zero_ro_warnings_on_read_plane(tmp_path, monkeypatch, caplog):
    """Covers /api/profiles ETag SWR, build_alias_map() caching/invalidation, and 0 RO/codex/duplicate warnings."""
    from agent import auxiliary_client
    from hermes_cli import config_backups, profiles as profiles_mod
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from hermes_cli.dashboard_auth.base import DashboardAuthProvider
    from hermes_cli.plugins_context import PluginContext
    from providers import plugin_reload

    root = _seed_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")

    # 1) config_backups.backup_config() is a silent no-op on :9121
    cfg = root / "config.yaml"
    cfg.write_text("model: {}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert config_backups.backup_config(cfg, "good") is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # 2) providers.plugin_reload._new_root() uses tempdir on :9121 with 0 warnings
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        snap_root = plugin_reload._new_root()
        assert snap_root.exists()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # 3) auxiliary_client openai-codex probe logs 0 warnings under aux_probe_mode()
    caplog.clear()
    monkeypatch.setattr(auxiliary_client, "_resolve_codex_credential_and_base", lambda model=None: (None, None))
    monkeypatch.setattr(auxiliary_client, "_build_codex_client", lambda model=None: (None, None))
    req = auxiliary_client._ResolveRequest(
        provider="openai-codex",
        original_provider="openai-codex",
        model="gpt-5-codex",
        explicit_api_key=None,
        explicit_base_url=None,
        api_mode=None,
        main_runtime=None,
        task="vision",
        async_mode=False,
        is_vision=True,
        raw_codex=False,
    )
    with caplog.at_level(logging.WARNING), auxiliary_client.aux_probe_mode():
        assert auxiliary_client._resolve_openai_codex_branch(req) == (None, None)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # 4) Duplicate profile-scope dashboard-auth provider registration logs 0 warnings when already in launch scope
    class _DummyAuth(DashboardAuthProvider):
        name = "session-token"
        display_name = "Session Token"
        interactive_login = False

        def start_login(self, *args, **kwargs):
            return None

        def complete_login(self, *args, **kwargs):
            return None

        def verify_session(self, *args, **kwargs):
            return None

        def refresh_session(self, *args, **kwargs):
            return None

        def revoke_session(self, *args, **kwargs):
            return None

    clear_providers()
    try:
        register_provider(_DummyAuth())
        fake_mgr = type("Mgr", (), {"scope_key": str(tmp_path / "other-profile"), "_lock": threading.RLock()})()
        fake_manifest = type("Manifest", (), {"name": "session-token"})()
        ctx = PluginContext(fake_manifest, fake_mgr)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            ctx.register_dashboard_auth_provider(_DummyAuth())
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    finally:
        clear_providers()

    # 5) build_alias_map() caches and invalidates on wrapper create/remove
    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    monkeypatch.setattr(profiles_mod, "_get_wrapper_dir", lambda: wrapper_dir)
    profiles_mod.invalidate_alias_map_cache()
    assert profiles_mod.build_alias_map() == {}
    created = profiles_mod.create_wrapper_script("work-alias", target="work")
    assert created is not None
    assert profiles_mod.build_alias_map().get("work") == "work-alias"
    assert profiles_mod.remove_wrapper_script("work-alias") is True
    assert "work" not in profiles_mod.build_alias_map()

    # 6) /api/profiles ETag SWR returns ETag and 304 on matching If-None-Match
    from fastapi import FastAPI
    mini = FastAPI()
    mini.include_router(profiles_router.router)
    profiles_router._invalidate_profiles_list_cache()
    with TestClient(mini) as client:
        p1 = client.get("/api/profiles")
        assert p1.status_code == 200
        assert "etag" in p1.headers
        p2 = client.get("/api/profiles", headers={"If-None-Match": p1.headers["etag"]})
        assert p2.status_code == 304
