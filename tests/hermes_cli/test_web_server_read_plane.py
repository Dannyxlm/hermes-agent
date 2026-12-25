"""Tests for the dedicated strictly read-only HTTP read plane (:9121)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import stat
from typing import Optional

import hermes_bootstrap  # settle one-time checkout bootstrap before per-test home_io_guard
import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

from hermes_cli import projects_db
from hermes_cli.main import _build_cli_parser as _MAIN_BUILD_CLI_PARSER
from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.base import DashboardAuthProvider, Session
from hermes_cli.dashboard_auth.cookies import gateway_cookie_name
from hermes_cli.read_plane_mode import is_read_plane_only
from hermes_cli.route_metrics import RouteMetrics
from hermes_cli.web_server_read_plane import create_read_plane_app
from hermes_cli.webapp_sign_in import RECORD_PATH, TOKEN_PATH, _reset_for_tests, binding, cookie_gateway


class _StubProvider(DashboardAuthProvider):
    name = "stub"
    display_name = "Stub"
    interactive_login = True

    def __init__(self, valid_tokens: dict[str, str]):
        self._valid = valid_tokens

    def _make_session(self, user_id: str, access_token: str) -> Session:
        return Session(
            user_id=user_id,
            email=f"{user_id}@example.test",
            display_name=user_id,
            org_id="",
            provider=self.name,
            expires_at=0.0,
            access_token=access_token,
            refresh_token="",
        )

    def verify_session(self, access_token: str) -> Optional[Session]:
        user_id = self._valid.get(access_token)
        if not user_id:
            return None
        return self._make_session(user_id, access_token)

    def start_login(self, callback_url: str, *, state: str, code_challenge: str) -> str:
        return f"https://example.test/login?state={state}"

    def complete_login(self, *, code: str, code_verifier: str, callback_url: str) -> Session:
        return self._make_session("alice", "browser-at")

    def refresh_session(self, refresh_token: str) -> Session:
        return self._make_session("alice", "browser-at")

    def revoke_session(self, access_token: str, refresh_token: Optional[str] = None) -> None:
        return None


def _seed_profile_env(tmp_path: Path, monkeypatch):
    """Create an isolated default home with state.db, projects.db, cron/jobs.json, and skills."""
    from hermes_cli import profiles
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    from tests.persistence_sqlite.core._fork_store import SessionDB

    close_data_version_probes()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: root / "profiles")

    # Seed state.db with one desktop session + messages
    db = SessionDB(db_path=root / "state.db")
    db.create_session("sess-rp-1", source="desktop")
    db.connection.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Initial Read Plane Title", "sess-rp-1"))
    db.append_message(session_id="sess-rp-1", role="user", content="hello from read plane")
    db.append_message(session_id="sess-rp-1", role="assistant", content="world from read plane")
    db.connection.commit()
    db.close()

    # Seed projects.db
    prev_rp = os.environ.pop("HERMES_READ_PLANE_ONLY", None)
    try:
        with projects_db.connect_closing(root / "projects.db") as conn:
            projects_db.create_project(conn, name="Alpha", folders=[str(tmp_path / "repo-alpha")])
    finally:
        if prev_rp is not None:
            os.environ["HERMES_READ_PLANE_ONLY"] = prev_rp

    # Seed cron/jobs.json as a bare list (an auto-repairable shape that must NOT be rewritten on :9121!)
    cron_dir = root / "cron"
    cron_dir.mkdir(parents=True, exist_ok=True)
    jobs_payload = json.dumps(
        [
            {
                "id": "job-rp-1",
                "name": "Read Plane Job",
                "prompt": "say hi",
                "schedule": {"kind": "interval", "minutes": 60, "display": "every 60m"},
                "enabled": True,
                "state": "scheduled",
                "created_at": "2026-12-01T00:00:00+00:00",
                "next_run_at": "2026-12-16T00:00:00+00:00",
            }
        ]
    )
    (cron_dir / "jobs.json").write_text(jobs_payload, encoding="utf-8")

    # Seed a skill
    skill_dir = root / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")

    return root


def test_read_plane_health_allowlist_method_and_host_gates(tmp_path, monkeypatch):
    root = _seed_profile_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-test-secret-token")

    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-test-secret-token"}

    with TestClient(app) as client:
        # 1. Public health check (GET & HEAD) with no auth token
        from hermes_cli.read_plane_manifest import MANIFEST_SCHEMA_VERSION, build_read_plane_manifest

        expected_route_count = len(build_read_plane_manifest(read_plane_app=app)["read_plane_routes"])
        resp = client.get("/api/health", headers={"Host": "127.0.0.1"})
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "ok",
            "role": "read_plane",
            "read_only": True,
            "unserved_status": 503,
            "read_plane_manifest_schema_version": MANIFEST_SCHEMA_VERSION,
            "read_plane_route_count": expected_route_count,
        }

        head_resp = client.head("/api/health", headers={"Host": "127.0.0.1"})
        assert head_resp.status_code == 200

        head_sess = client.head("/api/profiles/sessions", headers=headers)
        assert head_sess.status_code == 200

        # 2. Private route without auth -> 401
        unauth = client.get("/api/profiles/sessions", headers={"Host": "127.0.0.1"})
        assert unauth.status_code == 401

        # 3. Host header check runs first (bad host -> 400 even on POST)
        bad_host = client.post("/api/cron/jobs", headers={"Host": "evil.attacker.test"})
        assert bad_host.status_code == 400

        # 4. Strict method gate -> 405 with Allow header for mutating methods (even unauthenticated)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            m_resp = client.request(method, "/api/cron/jobs", headers={"Host": "127.0.0.1"})
            assert m_resp.status_code == 405, f"{method} should return 405"
            assert m_resp.headers.get("allow") == "GET, HEAD, OPTIONS"

        # 5. Default-deny: non-allowlisted routes + OpenAPI docs return 503 (nginx failover contract)
        for blocked_path in (
            "/api/status",
            "/api/desktop-plugins/root",
            "/api/files/read",
            "/api/sessions/search",
            "/api/cron/jobs/job-rp-1",
            "/api/cron/jobs/job-rp-1/runs",
            "/api/cron/delivery-targets",
            "/openapi.json",
            "/docs",
            "/redoc",
        ):
            r = client.get(blocked_path, headers=headers)
            assert r.status_code == 503, f"{blocked_path} must return 503 on read plane for failover"

        # 6. CORS preflight on trusted loopback origin succeeds
        preflight = client.options(
            "/api/profiles/sessions",
            headers={
                "Host": "127.0.0.1",
                "Origin": "http://127.0.0.1:9121",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "http://127.0.0.1:9121"


def test_read_plane_zero_write_on_chmod_0444_db_and_0555_dir(tmp_path, monkeypatch):
    """Real filesystem read-only enforcement: chmod 0444 files + chmod 0555 parent dirs."""
    root = _seed_profile_env(tmp_path, monkeypatch)
    # Also create a second profile with NO projects.db and NO cron/executions.db
    empty_prof = root / "profiles" / "bare"
    empty_prof.mkdir(parents=True, exist_ok=True)
    (empty_prof / "config.yaml").write_text("{}\n", encoding="utf-8")

    # Checkpoint state.db & projects.db to DELETE journal so SQLite needs no -wal/-shm creation in 0555 dir
    for db_file in (root / "state.db", root / "projects.db"):
        with sqlite3.connect(db_file) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-ro-token")
    assert is_read_plane_only() is True

    # Defense-in-depth: projects_db.connect() must refuse in read-plane mode
    with pytest.raises(sqlite3.OperationalError, match="forbidden in read-plane mode"):
        projects_db.connect(root / "projects.db")

    jobs_file = root / "cron" / "jobs.json"
    jobs_before = jobs_file.read_bytes()

    locked_files = [root / "state.db", root / "projects.db", jobs_file]
    locked_dirs = [root / "cron", empty_prof, root]
    try:
        for f in locked_files:
            os.chmod(f, 0o444)
        for d in locked_dirs:
            os.chmod(d, 0o555)

        app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
        headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-ro-token"}

        with TestClient(app) as client:
            r_tree = client.get("/api/profiles/projects/tree", headers=headers)
            assert r_tree.status_code == 200, r_tree.text

            r_side = client.get("/api/profiles/sessions/sidebar", headers=headers)
            assert r_side.status_code == 200, r_side.text

            r_sess = client.get("/api/profiles/sessions", headers=headers)
            assert r_sess.status_code == 200, r_sess.text
            assert any(s["id"] == "sess-rp-1" for s in r_sess.json()["sessions"])

            r_msgs = client.get("/api/sessions/sess-rp-1/messages", headers=headers)
            assert r_msgs.status_code == 200, r_msgs.text
            assert len(r_msgs.json()["messages"]) == 2

            # Only the list is served. Detail and runs still require the gateway.
            assert client.get("/api/cron/jobs", headers=headers).status_code == 200
            for cron_path in ("/api/cron/jobs/job-rp-1", "/api/cron/jobs/job-rp-1/runs"):
                assert client.get(cron_path, headers=headers).status_code == 503

            r_skills = client.get("/api/skills", headers=headers)
            assert r_skills.status_code == 200, r_skills.text

            r_tools = client.get("/api/tools/toolsets", headers=headers)
            assert r_tools.status_code == 200, r_tools.text

        # Zero side-effects on disk: no created DBs, no rewritten jobs.json
        assert not (empty_prof / "projects.db").exists()
        assert not (root / "cron" / "executions.db").exists()
        assert jobs_file.read_bytes() == jobs_before
    finally:
        for d in reversed(locked_dirs):
            os.chmod(d, 0o755)
        for f in locked_files:
            os.chmod(f, 0o644)


def test_read_plane_refuses_writable_session_db_and_drift_reconcile(tmp_path, monkeypatch):
    from hermes_cli.web_server_sessions import _open_session_db_at_path
    from persistence.core.errors import DeclarativeDrift
    import persistence_assembly

    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")

    # P1-1: writable open in read-plane mode returns 503 so nginx transparently fails over to :9120.
    with pytest.raises(HTTPException) as exc_write:
        _open_session_db_at_path(db_path, read_only=False)
    assert exc_write.value.status_code == 503

    # DeclarativeDrift must NOT call open_store_admin(...).reconcile_drift_for_browse()
    admin_called = []

    def _boom_reader(*_args, **_kwargs):
        raise DeclarativeDrift("missing declared column")

    def _forbid_admin(*_args, **_kwargs):
        admin_called.append(True)
        raise AssertionError("open_store_admin must never be called in read-plane mode")

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", _boom_reader)
    monkeypatch.setattr(persistence_assembly, "open_store_admin", _forbid_admin)

    with pytest.raises(HTTPException) as exc_drift:
        _open_session_db_at_path(db_path, read_only=True)
    assert exc_drift.value.status_code == 503
    assert "missing declared column" in str(exc_drift.value.detail)
    assert admin_called == []


def test_read_plane_round_trips_durable_cursor_on_messages(tmp_path, monkeypatch):
    root = _seed_profile_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-delta-token")

    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-delta-token"}

    with TestClient(app) as client:
        path = "/api/sessions/sess-rp-1/messages?display_only=true"
        baseline = client.get(path + "&return_cursor=true", headers=headers).json()
        assert len(baseline["messages"]) == 2
        tip, cursor = baseline["tip_row_id"], baseline["history_cursor"]
        delta = client.get(f"{path}&after_row_id={tip}&have_cursor={cursor}", headers=headers).json()
        assert delta["delta_status"] == "append"
        assert delta["messages"] == []
        assert delta["history_cursor"] == cursor
        reset = client.get(f"{path}&after_row_id={tip}&have_cursor={'0' * 64}", headers=headers).json()
        assert reset["delta_status"] == "reset"
        assert reset["messages"] == baseline["messages"]
        assert client.get(path, headers={**headers, "X-Hermes-Gateway-Ticket": "test"}).status_code == 503


def test_read_plane_cross_process_sessions_list_revision_busts_cache(tmp_path, monkeypatch):
    from hermes_cli.web_routers.profile_sessions_cache import _dependencies

    root = _seed_profile_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-cache-token")

    # Outside read-plane mode: list_revision is None (zero overhead on :9120)
    monkeypatch.delenv("HERMES_READ_PLANE_ONLY", raising=False)
    snap_gw = _dependencies({"profile": "default", "source": None, "sources": None, "exclude_sources": None}, "sessions")
    assert snap_gw.profiles[0].list_revision is None

    # Inside read-plane mode: list_revision tracks state_meta['sessions_list_revision']
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-cache-token"}

    with TestClient(app) as client:
        r1 = client.get("/api/profiles/sessions?profile=default", headers=headers)
        assert r1.status_code == 200
        assert r1.json()["sessions"][0]["title"] == "Initial Read Plane Title"

        r1_side = client.get("/api/profiles/sessions/sidebar?recents_profile=default", headers=headers)
        assert r1_side.status_code == 200
        assert r1_side.json()["recents"]["sessions"][0]["title"] == "Initial Read Plane Title"

        r1_tree = client.get("/api/profiles/projects/tree?profile=default", headers=headers)
        assert r1_tree.status_code == 200

        # Simulate primary gateway (:9120) committing a title rename directly into state.db
        # (triggers bump state_meta['sessions_list_revision'] without in-process invalidation!)
        with sqlite3.connect(root / "state.db") as conn:
            conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Renamed By Gateway 9120", "sess-rp-1"))
            conn.commit()
            rev_row = conn.execute(
                "SELECT value FROM state_meta WHERE key = 'sessions_list_revision'"
            ).fetchone()
            assert rev_row is not None and int(rev_row[0]) >= 2

        # Next request on :9121 immediately reflects the rename (Hard Identity Key changed!)
        r2 = client.get("/api/profiles/sessions?profile=default", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["sessions"][0]["title"] == "Renamed By Gateway 9120"

        r2_side = client.get("/api/profiles/sessions/sidebar?recents_profile=default", headers=headers)
        assert r2_side.status_code == 200
        assert r2_side.json()["recents"]["sessions"][0]["title"] == "Renamed By Gateway 9120"


def test_read_plane_cross_process_webapp_auth_parity_and_rotation(tmp_path, monkeypatch):
    """Cross-process native-sign-in-tokens.json reload + webapp/session-token rotation on :9121."""
    import hashlib
    import time

    root = _seed_profile_env(tmp_path, monkeypatch)
    (root / "config.yaml").write_text(
        "webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9120\n  public_url: https://ava.example.test\n",
        encoding="utf-8",
    )
    token_a = secrets.token_urlsafe(32)
    token_b = secrets.token_urlsafe(32)
    token_file = root / TOKEN_PATH
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token_a + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.delenv("HERMES_DASHBOARD_SESSION_TOKEN", raising=False)
    _reset_for_tests()
    clear_providers()
    register_provider(_StubProvider({"browser-at": "alice", "native-at": "alice"}))
    try:
        app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
        assert app.state.auth_required is True
        assert app.state.ui_surface == "webapp"
        assert "ava.example.test" in app.state.trusted_public_hosts

        class _DummyReq:
            def __init__(self, state):
                self.app = type("App", (), {"state": state})()

        gw = cookie_gateway(_DummyReq(app.state))
        at_cookie = gateway_cookie_name("hermes_session_at", gw)
        si_cookie = gateway_cookie_name("hermes_webapp_signin", gw)
        host_hdr = {"Host": "127.0.0.1"}

        with TestClient(app) as client:
            # 1. Public health stays open; private route rejects unauthenticated
            assert client.get("/api/health", headers=host_hdr).status_code == 200
            assert client.get("/api/profiles/sessions", headers=host_hdr).status_code == 401

            # 2. Browser cookie bound to token_a passes
            client.cookies.set(at_cookie, "browser-at")
            client.cookies.set(si_cookie, binding(token_a))
            assert client.get("/api/profiles/sessions", headers=host_hdr).status_code == 200

            # 3. Rotate webapp/session-token on disk (simulating `hermes webapp --sign-out` on :9120)
            tmp_tok = token_file.with_suffix(".tmp")
            tmp_tok.write_text(token_b + "\n", encoding="utf-8")
            os.replace(tmp_tok, token_file)

            # Old cookie bound to token_a is IMMEDIATELY rejected without restart!
            assert client.get("/api/profiles/sessions", headers=host_hdr).status_code == 401
            # New cookie bound to token_b immediately passes!
            client.cookies.set(si_cookie, binding(token_b))
            assert client.get("/api/profiles/sessions", headers=host_hdr).status_code == 200

            # 4. Missing webapp/session-token fails closed and NEVER creates the file
            token_file.unlink()
            assert client.get("/api/profiles/sessions", headers=host_hdr).status_code == 401
            assert not token_file.exists()
            client.cookies.clear()

            # 5. Cross-process native-sign-in-tokens.json stat-guard reload
            # Before :9120 records native-at, :9121 rejects it as bearer
            bearer_hdr = {**host_hdr, "Authorization": "Bearer native-at"}
            assert client.get("/api/profiles/sessions", headers=bearer_hdr).status_code == 401

            # Simulate :9120 recording native-at into webapp/native-sign-in-tokens.json
            record_file = root / RECORD_PATH
            digest = hashlib.sha256(b"native-at").hexdigest()
            record_file.write_text(json.dumps({digest: int(time.time()) + 3600}) + "\n", encoding="utf-8")

            # Next request on :9121 IMMEDIATELY accepts native-at without restart!
            assert client.get("/api/profiles/sessions", headers=bearer_hdr).status_code == 200

            # 6. The identity probe follows the same bearer rules: a recorded native token names its
            # principal; a browser login's token, a bad one and no credential are each a plain 401.
            me = client.get("/api/auth/me", headers=bearer_hdr)
            assert me.status_code == 200, me.text
            assert (me.json()["user_id"], me.json()["provider"]) == ("alice", "stub")
            for refused in ("Bearer browser-at", "Bearer nope", None):
                sent = {**host_hdr, **({"Authorization": refused} if refused else {})}
                assert client.get("/api/auth/me", headers=sent).status_code == 401, refused
    finally:
        clear_providers()
        _reset_for_tests()


def test_route_metrics_role_tag_only_when_configured(caplog):
    default_metrics = RouteMetrics()
    rp_metrics = RouteMetrics(role="read_plane")

    default_metrics.record(("http", "/api/health", "unknown", "unknown", "2xx"), 2.0, 42)
    rp_metrics.record(("http", "/api/health", "unknown", "unknown", "2xx"), 3.0, 42)

    with caplog.at_level(logging.INFO, logger="hermes_cli.web_server.route_metrics"):
        default_metrics.emit_summary()
        rp_metrics.emit_summary()

    payloads = [
        json.loads(rec.getMessage().split("route_metrics ", 1)[1])
        for rec in caplog.records
        if rec.getMessage().startswith("route_metrics ")
    ]
    assert len(payloads) == 2
    assert "role" not in payloads[0][0]
    assert payloads[1][0]["role"] == "read_plane"


def test_cli_read_plane_parser():
    from hermes_cli.subcommands.read_plane import cmd_read_plane

    parser, _subparsers = _MAIN_BUILD_CLI_PARSER()
    args_default = parser.parse_args(["read-plane"])
    assert args_default.command == "read-plane"
    assert args_default.host == "127.0.0.1"
    assert args_default.port == 9121
    assert args_default.func is cmd_read_plane

    args_custom = parser.parse_args(["read-plane", "--host", "127.0.0.1", "--port", "9199"])
    assert args_custom.host == "127.0.0.1"
    assert args_custom.port == 9199


def test_read_plane_maps_closed_wal_readonly_db_to_503_for_failover(tmp_path, monkeypatch):
    """P1-1: cleanly closed WAL state.db/projects.db on read-only FS must return 503 (never 200 errors or 500)."""
    root = _seed_profile_env(tmp_path, monkeypatch)
    # Keep state.db and projects.db in WAL mode and close cleanly (removing -wal/-shm files).
    for db_file in (root / "state.db", root / "projects.db"):
        with sqlite3.connect(db_file) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_file}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-wal-ro-token")

    locked_files = [root / "state.db", root / "projects.db"]
    try:
        for f in locked_files:
            os.chmod(f, 0o444)
        os.chmod(root, 0o555)

        app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
        headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "rp-wal-ro-token"}
        with TestClient(app, raise_server_exceptions=False) as client:
            for endpoint in (
                "/api/profiles/sessions",
                "/api/profiles/sessions/sidebar",
                "/api/profiles/projects/tree",
                "/api/sessions/sess-rp-1/messages",
                "/api/sessions/sess-rp-1/messages?display_only=true&return_cursor=true",
                "/api/sessions/sess-rp-1/timeline",
                "/api/sessions/sess-rp-1",
                "/api/sessions/batch?ids=sess-rp-1",
            ):
                resp = client.get(endpoint, headers=headers)
                assert resp.status_code == 503, f"expected 503 for closed WAL on {endpoint}, got {resp.status_code}: {resp.text}"
    finally:
        os.chmod(root, 0o755)
        for f in locked_files:
            os.chmod(f, 0o644)


def test_read_plane_delegates_expired_cookie_refresh_to_primary_with_503(tmp_path, monkeypatch):
    """P1-3: expired access token + refresh cookie returns 503 on read plane without calling refresh_session_coalesced."""
    from hermes_cli.dashboard_auth import middleware as auth_mw

    root = _seed_profile_env(tmp_path, monkeypatch)
    (root / "config.yaml").write_text(
        "webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9120\n  public_url: https://ava.example.test\n",
        encoding="utf-8",
    )
    token_a = secrets.token_urlsafe(32)
    token_file = root / TOKEN_PATH
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token_a + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.delenv("HERMES_DASHBOARD_SESSION_TOKEN", raising=False)
    _reset_for_tests()
    clear_providers()
    register_provider(_StubProvider({"valid-at": "alice"}))

    refresh_calls = []
    monkeypatch.setattr(
        auth_mw,
        "refresh_session_coalesced",
        lambda *a, **kw: (refresh_calls.append((a, kw)), (_ for _ in ()).throw(AssertionError("must not refresh on read plane")))[1],
    )
    try:
        app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)

        class _DummyReq:
            def __init__(self, state):
                self.app = type("App", (), {"state": state})()

        gw = cookie_gateway(_DummyReq(app.state))
        at_cookie = gateway_cookie_name("hermes_session_at", gw)
        rt_cookie = gateway_cookie_name("hermes_session_rt", gw)
        si_cookie = gateway_cookie_name("hermes_webapp_signin", gw)
        host_hdr = {"Host": "127.0.0.1"}

        with TestClient(app) as client:
            # 1. Expired AT + valid RT -> 503 immediately, zero calls to refresh_session_coalesced, cookies preserved.
            client.cookies.set(at_cookie, "expired-at")
            client.cookies.set(rt_cookie, "refresh-token-1")
            client.cookies.set(si_cookie, binding(token_a))
            r1 = client.get("/api/profiles/sessions", headers=host_hdr)
            assert r1.status_code == 503
            assert r1.json() == {"detail": "Read plane delegates token refresh to primary gateway"}
            assert refresh_calls == []
            assert "set-cookie" not in {k.lower() for k in r1.headers}

            # 2. Absent AT + present RT (browser evicted AT on Max-Age) -> 503 immediately too.
            client.cookies.delete(at_cookie)
            r2 = client.get("/api/profiles/sessions", headers=host_hdr)
            assert r2.status_code == 503
            assert refresh_calls == []

            # 3. The identity probe nginx uses delegates the same way, so it can fail over to :9120.
            me = client.get("/api/auth/me", headers=host_hdr)
            assert me.status_code == 503
            assert me.json() == {"detail": "Read plane delegates token refresh to primary gateway"}
            assert refresh_calls == []

    finally:
        clear_providers()
        _reset_for_tests()


def test_read_plane_all_routes_have_fully_defined_pydantic_validators(tmp_path, monkeypatch):
    """Every mounted read-plane route parameter must resolve without ForwardRef/MockValSer."""
    from fastapi.routing import APIRoute
    from pydantic._internal._mock_val_ser import MockValSer

    _seed_profile_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "test-rp-token-validators")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121)

    api_routes = [route for route in app.routes if isinstance(route, APIRoute)]
    assert len(api_routes) >= 12
    unresolved = []
    for route in api_routes:
        dep = route.dependant
        for group in ("path_params", "query_params", "header_params", "cookie_params", "body_params"):
            for field in getattr(dep, group, ()):
                ta = getattr(field, "_type_adapter", None)
                if ta is None:
                    continue
                if isinstance(getattr(ta, "validator", None), MockValSer):
                    unresolved.append((route.path, group, field.name, repr(field.field_info.annotation)))
                _ = ta.core_schema
    assert unresolved == [], f"Unresolved ForwardRef params on read plane: {unresolved}"


def test_read_plane_session_messages_validates_tool_preview_chars(tmp_path, monkeypatch):
    """GET /api/sessions/{id}/messages?tool_preview_chars=400 must succeed (no PydanticUserError)."""
    _seed_profile_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "test-rp-token-preview")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121)
    headers = {"Host": "127.0.0.1:9121", "X-Hermes-Session-Token": "test-rp-token-preview"}
    with TestClient(app) as client:
        ok = client.get(
            "/api/sessions/sess-rp-1/messages?tool_preview_chars=400&display_only=true&limit=50",
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["session_id"] == "sess-rp-1"
        assert len(body["messages"]) == 2

        invalid = client.get(
            "/api/sessions/sess-rp-1/messages?tool_preview_chars=0",
            headers=headers,
        )
        assert invalid.status_code == 422


def _isolated_reads(root, paths, *, reader):
    """Cold processes must agree without sharing session, config, auth or SWR caches."""
    import subprocess
    import sys

    child = """
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from starlette.testclient import TestClient

home = Path(os.environ["HERMES_HOME"])
if os.environ["HERMES_READ_PLANE_ONLY"] == "1":
    from hermes_cli.web_server_read_plane import create_read_plane_app
    app = create_read_plane_app(webapp_home=home)
else:
    from hermes_cli.web_server import app
    from tui_gateway import server
    from tui_gateway.mobile_push_store import PushStore
    service = SimpleNamespace(store=PushStore(home / "mobile-push/outbox.sqlite3", time.time))
    server._mobile_push_service = lambda: service
    app.state.ui_surface = "webapp"
    app.state.webapp_home = home
    app.state.auth_required = False
    app.state.provisioned_session_token = os.environ["HERMES_DASHBOARD_SESSION_TOKEN"]

# The roster returns the last known count while a background scan runs.
# Seed the same fixture count in each child before comparing the entire body.
from hermes_cli.profiles import _count_skills
_count_skills(home)
client = TestClient(app, base_url="http://127.0.0.1")
results = {}
for path in json.load(sys.stdin):
    widget = path.startswith("/api/mobile/widgets/")
    headers = ({"Authorization": "Bearer " + "aa" * 32} if widget else
               {"X-Hermes-Session-Token": os.environ["HERMES_DASHBOARD_SESSION_TOKEN"]})
    response = client.get(path, headers=headers)
    body = response.json()
    if widget:
        body.pop("generated_at", None)
    if path.startswith("/api/sessions/cron_"):
        assert body["scheduler_owned"] is True
    if path.startswith("/api/sessions/batch?ids=cron_"):
        assert body["sessions"][0]["scheduler_owned"] is True
    if path == "/api/cron/jobs":
        assert body[0]["live_execution"]["id"] == "run"
    # Keep the seeded transcript so the parent can resume from the reader's cursor.
    result = body if "/messages?" in path else hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    results[path] = [response.status_code, result]
os.write(1, json.dumps(results).encode())
"""
    env = dict(os.environ, HOME=str(root.parent / "machine"), HERMES_HOME=str(root),
               HERMES_READ_PLANE_ONLY=str(int(reader)), HERMES_DASHBOARD_SESSION_TOKEN="isolated-test",
               HERMES_DASHBOARD_NO_BACKGROUND_SERVICES="1")
    run = subprocess.run([sys.executable, "-c", child], env=env, input=json.dumps(paths),
                         capture_output=True, text=True, timeout=45, check=False)
    assert run.returncode == 0, run.stderr[-1800:]
    return json.loads(run.stdout.splitlines()[-1])


def _locked_reads(root, paths):
    from contextlib import ExitStack

    def inventory():
        return {p: (p.stat().st_mode, p.stat().st_size, p.stat().st_mtime_ns)
                for p in (root, *root.rglob("*"))}

    with ExitStack() as cleanup:
        for path in inventory():
            cleanup.callback(path.chmod, stat.S_IMODE(path.stat().st_mode))
            path.chmod(0o555 if path.is_dir() else 0o444)
        before = inventory()
        result = _isolated_reads(root, paths, reader=True)
        assert inventory() == before
        return result


def test_isolated_read_plane_matches_gateway_under_readonly_home(tmp_path, monkeypatch):
    import time
    import uuid
    from contextlib import closing

    from cron import executions
    from hermes_cli import gateway_connections, ui_preferences
    from tests.persistence_sqlite.core._fork_store import SessionDB
    from tui_gateway.inbox_summaries import publish_widget_attention_sidecar
    from tui_gateway.mobile_push_payloads import Scope
    from tui_gateway.mobile_push_store import PushStore

    root = _seed_profile_env(tmp_path, monkeypatch)
    (root / "config.yaml").write_text("webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9120\n")
    ui_preferences.store_path().write_text(json.dumps({"revision": 3, "values": {"theme": "light"}}))
    gateway_connections.store_path().write_text(json.dumps({"version": 1, "revision": 2, "connections": []}))
    named = root / "profiles" / "ops"
    named.mkdir(parents=True)
    (named / "config.yaml").write_text("agent:\n  max_turns: 12\n")
    cron_session = "cron_job-rp-1_20261201_000000"
    with SessionDB(db_path=root / "state.db") as db:
        db.create_session(cron_session, source="cron")
    _seed_lineage(root)
    plugins = root / "desktop-plugins"
    plugin = plugins / "demo" / "plugin.js"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("export default {}")
    local = tmp_path / "local.txt"
    local.write_text("data")
    for db in ("state.db", "projects.db"):
        with closing(sqlite3.connect(root / db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")

    widget = "/api/mobile/widgets/snapshot"
    messages = "/api/sessions/sess-rp-1/messages?display_only=true"
    baseline = messages + "&return_cursor=true"
    paths = [
        widget, "/api/profiles", "/api/gateway-connections", "/api/ui-preferences", "/api/config",
        "/api/config?include_defaults=false", "/api/config?profile=ops", "/api/sessions/sess-rp-1/timeline",
        f"/api/sessions/{cron_session}", f"/api/sessions/batch?ids={cron_session},sess-rp-1",
        "/api/sessions/batch?ids=sess-rp-1,missing", "/api/sessions/sess-rp-1",
        baseline,
        f"/api/fs/stat?path={local}", f"/api/fs/stat?path={local}&session_id=sess-rp-1",
        f"/api/desktop-plugins/list?path={plugins}",
        f"/api/desktop-plugins/read?path={plugin}", "/api/cron/jobs",
        "/api/auth/me", "/api/sessions/parent-rp/latest-descendant",
        "/api/sessions/list-membership?profile=default&ids=%5B%22thread-rp%22%2C%22sess-rp-1%22%5D",
    ]
    with closing(PushStore(root / "mobile-push/outbox.sqlite3", time.time)) as store, \
            closing(sqlite3.connect(root / "cron/executions.db")) as ledger:
        ledger.execute("PRAGMA journal_mode=WAL")
        executions._initialize_schema(ledger)
        ledger.execute(
            "INSERT INTO executions(id,job_id,source,process_id,pid,status,claimed_at,process_started_at) "
            "VALUES ('run','job-rp-1','test','scheduler',?,'running','2026-12-01T00:00:00+00:00',?)",
            (os.getpid(), executions._process_start_time(os.getpid()) or 1),
        )
        ledger.commit()
        scope = Scope("native_session", "default", "sess-rp-1")
        store.register("owner", scope, installation_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()),
                       token="ab" * 32, environment="sandbox", kind="widget", read_token="aa" * 32)
        store.start_run(scope, run_id="read-plane-test")
        expected = _isolated_reads(root, paths, reader=False)
        assert all(status == 200 for status, _ in expected.values()), expected
        publish_widget_attention_sidecar(root)
        actual = _locked_reads(root, paths)
        for path in paths:
            assert actual[path] == expected[path], path

        first = actual[baseline][1]
        with SessionDB(db_path=root / "state.db") as db:
            new_id = db.append_message("sess-rp-1", role="user", content="new follow-up")
        with closing(sqlite3.connect(root / "state.db")) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
        delta = f"{messages}&after_row_id={first['tip_row_id']}&have_cursor={first['history_cursor']}"
        expected_delta = _isolated_reads(root, [delta], reader=False)
        actual_delta = _locked_reads(root, [delta])
        assert actual_delta == expected_delta
        status, body = actual_delta[delta]
        assert status == 200
        assert body["delta_status"] == "append"
        assert [row["content"] for row in body["messages"]] == ["new follow-up"]
        assert body["tip_row_id"] == new_id
        assert body["history_cursor"] != first["history_cursor"]

        publish_widget_attention_sidecar(root, now=1)
        assert _locked_reads(root, [widget])[widget][0] == 503


def _seed_lineage(root):
    """A parent with a newer child, and a thread launched from ``sess-rp-1``."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    with open_persistence(profile_scope(home=root)) as store:
        seed_session(store, "parent-rp", "desktop")
        store.sessions.end("parent-rp", "compression")
        seed_session(store, "child-rp", "desktop", parent_session_id="parent-rp")
        seed_session(store, "thread-rp", "desktop")
        store.sessions.record_launch(
            "thread:thread-rp", kind="lane", launcher_profile="default",
            launcher_session_id="sess-rp-1", child_profile="default")
        store.sessions.bind_launch("thread:thread-rp", child_session_id="thread-rp")


def test_read_plane_serves_membership_descendant_and_identity(tmp_path, monkeypatch):
    root = _seed_profile_env(tmp_path, monkeypatch)
    _seed_lineage(root)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "rp-token")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    host = {"Host": "127.0.0.1"}
    headers = {**host, "X-Hermes-Session-Token": "rp-token"}
    with TestClient(app) as client:
        # The literal path reaches its own handler, not ``/api/sessions/{session_id}``.
        member = client.get("/api/sessions/list-membership", headers=headers, params={
            "profile": "default", "ids": json.dumps(["thread-rp", "sess-rp-1", "missing"])})
        assert member.status_code == 200, member.text
        assert member.json() == {"profile": "default", "thread_session_ids": ["thread-rp"]}
        assert client.get("/api/sessions/list-membership", headers=headers).status_code == 422

        latest = client.get("/api/sessions/parent-rp/latest-descendant", headers=headers)
        assert latest.status_code == 200, latest.text
        assert latest.json() == {"requested_session_id": "parent-rp", "session_id": "child-rp",
                                 "path": ["parent-rp", "child-rp"], "changed": True}
        assert client.get("/api/sessions/nope/latest-descendant", headers=headers).status_code == 404

        for good in (headers, {**host, "Authorization": "Bearer rp-token"}):
            me = client.get("/api/auth/me", headers=good)
            assert me.status_code == 200, me.text
            assert (me.json()["user_id"], me.json()["provider"]) == ("local", "loopback")
        for path in ("/api/auth/me", "/api/sessions/list-membership", "/api/sessions/parent-rp/latest-descendant"):
            assert client.get(path, headers=host).status_code == 401, path


def test_read_plane_identity_never_imports_the_gateway_app(tmp_path, monkeypatch):
    import subprocess
    import sys

    root = _seed_profile_env(tmp_path, monkeypatch)
    child = """
import os, sys
from pathlib import Path
from starlette.testclient import TestClient
from hermes_cli.web_server_read_plane import create_read_plane_app
app = create_read_plane_app(webapp_home=Path(os.environ["HERMES_HOME"]))
client = TestClient(app, base_url="http://127.0.0.1")
me = client.get("/api/auth/me", headers={"X-Hermes-Session-Token": "isolated-test"})
assert me.status_code == 200, me.text
assert "hermes_cli.web_server" not in sys.modules
"""
    env = dict(os.environ, HOME=str(tmp_path / "machine"), HERMES_HOME=str(root), HERMES_READ_PLANE_ONLY="1",
               HERMES_DASHBOARD_SESSION_TOKEN="isolated-test")
    run = subprocess.run([sys.executable, "-c", child], env=env, capture_output=True, text=True,
                         timeout=45, check=False)
    assert run.returncode == 0, run.stderr[-1800:]


def test_read_plane_delegates_ssh_and_uncertain_cron_ownership(tmp_path, monkeypatch):
    from contextlib import closing
    from cron import executions
    from tests.persistence_sqlite.core._fork_store import SessionDB

    root = _seed_profile_env(tmp_path, monkeypatch)
    active = "cron_job-rp-1_20261201_000000"
    ended = "cron_job-rp-1_20261130_000000"
    with SessionDB(db_path=root / "state.db") as store:
        store.create_session(active, source="cron")
        store.create_session(ended, source="cron")
        store.end_session(ended, "completed")
    (root / "config.yaml").write_text("terminal:\n  backend: ssh\n")
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "test-fallback")
    monkeypatch.setattr("hermes_cli.ssh_workspace_fs.get_ssh_workspace_fs",
                        lambda *_: pytest.fail("read plane must not dial SSH"))
    db = root / "cron/executions.db"
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "test-fallback"}
    with TestClient(create_read_plane_app(webapp_home=root), headers=headers) as client:
        assert client.get("/api/fs/stat?path=demo").status_code == 503
        client.app.state.ui_surface = "webapp"
        for operation in ("list", "read"):
            assert client.get(f"/api/desktop-plugins/{operation}?path=demo").status_code == 503
        assert not (root / "desktop-plugins").exists()

        def check_ledger_scope():
            for path in ("/api/cron/jobs", f"/api/sessions/{active}",
                         f"/api/sessions/batch?ids=sess-rp-1,{active}"):
                assert client.get(path).status_code == 503, path
            for path in ("/api/sessions/sess-rp-1", "/api/sessions/batch?ids=sess-rp-1",
                         f"/api/sessions/{ended}"):
                assert client.get(path).status_code == 200, path

        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            executions._initialize_schema(conn)
            conn.execute("INSERT INTO executions(id,job_id,source,process_id,pid,status,claimed_at) "
                         "VALUES ('attempt','job-rp-1','test','writer',1,'running','2026-12-01')")
            conn.commit()
            check_ledger_scope()
        check_ledger_scope()
        assert not Path(f"{db}-shm").exists()
