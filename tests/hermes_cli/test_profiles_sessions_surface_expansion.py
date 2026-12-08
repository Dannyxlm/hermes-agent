"""L3-02 + P2-1: /api/profiles/sessions keeps 3.21 byte-identical and gates local rows by created_source when local is requested."""

import sqlite3

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from hermes_cli.web_routers import profiles
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


def _seed_sessions(home, rows):
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text("{}\n")
    with open_persistence(profile_scope(home=home)) as store:
        for sid, source, _created_source, ts in rows:
            store.sessions.create(NewSession(session_id=sid, source=source))
            store.messages.append(sid, NewMessage(role="user", content=f"msg {sid}", timestamp=ts))
    conn = sqlite3.connect(home / "state.db")
    try:
        for sid, _source, created_source, ts in rows:
            conn.execute(
                "UPDATE sessions SET created_source=?, started_at=?, last_activity_at=? WHERE id=?",
                (created_source, ts, ts, sid),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def teammate_profiles(tmp_path, monkeypatch):
    home = tmp_path / "matisse"
    rows = [
        ("s-desktop", "desktop", "desktop", 1700000100),
        ("s-gui", "gui", "desktop", 1700000110),
        ("s-tui", "tui", "tui", 1700000120),
        ("s-mobile", "mobile", "mobile", 1700000125),
        ("s-local-desktop", "local", "desktop", 1700000130),
        ("s-local-gui", "local", "gui", 1700000140),
        ("s-local-tui", "local", "tui", 1700000150),
        ("s-local-mobile", "local", "mobile", 1700000155),
        ("s-local-cli", "local", "cli", 1700000160),
        ("s-local-acp", "local", "acp", 1700000170),
        ("s-local-unknown", "local", "unknown", 1700000180),
        ("s-webui", "webui", None, 1700000190),
        ("s-cron", "cron", None, 1700000200),
        ("s-ava-thread", "ava-thread", None, 1700000210),
    ]
    _seed_sessions(home, rows)
    targets = [("matisse", home)]
    monkeypatch.setattr(profiles, "_profile_targets", lambda label: targets)
    monkeypatch.setattr(profiles, "_cron_profile_home", lambda name: ("matisse", home))
    profiles._sidebar_profile_cache_clear()
    app = FastAPI()
    app.add_api_route("/api/profiles/sessions", profiles.get_profiles_sessions)
    with TestClient(app) as client:
        yield client, home
    profiles._sidebar_profile_cache_clear()


def test_321_source_list_without_local_is_unchanged(teammate_profiles):
    """Shipped Ava 3.21 asks for desktop,webui,mobile,tui (no 'local') with limit=20 and drops local client-side;
    the server must not inject local rows into that page."""
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&sources=desktop,webui,mobile,tui&limit=20")
    assert resp.status_code == 200
    data = resp.json()
    ids = {row["id"] for row in data["sessions"]}
    assert ids == {"s-desktop", "s-tui", "s-mobile", "s-webui"}
    assert data["total"] == len(ids)
    assert data["profile_totals"] == {"matisse": len(ids)}


def test_322_source_list_with_local_keeps_mobile_local_and_excludes_cli_acp(teammate_profiles):
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&sources=desktop,webui,mobile,tui,local,gui&limit=50")
    assert resp.status_code == 200
    data = resp.json()
    ids = {row["id"] for row in data["sessions"]}
    assert ids == {
        "s-desktop", "s-gui", "s-tui", "s-mobile", "s-webui",
        "s-local-desktop", "s-local-gui", "s-local-tui", "s-local-mobile",
    }
    assert data["total"] == len(ids)
    assert data["profile_totals"] == {"matisse": len(ids)}


def test_desktop_with_local_expands_gui_and_local_desktop_gui(teammate_profiles):
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&sources=desktop,local&limit=50")
    assert resp.status_code == 200
    data = resp.json()
    ids = {row["id"] for row in data["sessions"]}
    assert ids == {"s-desktop", "s-gui", "s-local-desktop", "s-local-gui"}
    assert data["total"] == len(ids)


def test_single_source_desktop_without_local_keeps_raw_filter(teammate_profiles):
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&source=desktop&limit=50")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["sessions"]}
    assert ids == {"s-desktop"}


def test_explicit_local_only_keeps_raw_filter(teammate_profiles):
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&source=local&limit=50")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["sessions"]}
    assert ids == {
        "s-local-desktop", "s-local-gui", "s-local-tui", "s-local-mobile",
        "s-local-cli", "s-local-acp", "s-local-unknown",
    }


def test_explicit_ava_thread_with_local_passes_through(teammate_profiles):
    client, _ = teammate_profiles
    resp = client.get("/api/profiles/sessions?profile=matisse&sources=desktop,local,ava-thread&limit=50")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["sessions"]}
    assert ids == {"s-desktop", "s-gui", "s-local-desktop", "s-local-gui", "s-ava-thread"}


def test_without_created_source_falls_back_to_raw_filter(teammate_profiles, monkeypatch):
    client, _ = teammate_profiles
    monkeypatch.setattr(profiles, "_has_created_source_column", lambda _store: False)
    profiles._sidebar_profile_cache_clear()
    resp = client.get("/api/profiles/sessions?profile=matisse&sources=desktop,tui,local&limit=50")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()["sessions"]}
    assert ids == {
        "s-desktop", "s-tui",
        "s-local-desktop", "s-local-gui", "s-local-tui", "s-local-mobile",
        "s-local-cli", "s-local-acp", "s-local-unknown",
    }
