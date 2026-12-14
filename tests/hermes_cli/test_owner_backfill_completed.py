"""A completed migration is a read, even when another process owns writes."""
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tests.persistence_sqlite.core._fork_store import SessionDB
from hermes_cli.web_routers import sessions
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session


def test_live_owner_rechecks_on_reconnect_and_only_writes_when_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sessions, "_serving_profile", lambda profile: "default")
    app = FastAPI()
    app.include_router(sessions.manage_router)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        app.state.gateway_runner = SimpleNamespace(session_authority=SimpleNamespace(persistence=store))
        for sid in ("legacy", "blank", "preserved"):
            seed_session(store, sid, "cli", profile_name="other")
        holder = raw_holder(store)
        writes = []
        original = holder._execute_write

        def counted(*args, **kwargs):
            writes.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(holder, "_execute_write", counted)
        with TestClient(app) as client:
            def reconnect():
                response = client.post("/api/sessions/owner-backfill", json={})
                assert response.status_code == 200, response.text
                return response.json()["stamped"]

            assert reconnect() == 0
            assert not writes
            original(lambda conn: conn.executemany(
                "UPDATE sessions SET profile_name = ? WHERE id = ?", [(None, "legacy"), ("   ", "blank")]))
            assert reconnect() == 2
            assert reconnect() == 0
            assert len(writes) == 1
            assert [session_row(store, sid)["profile_name"] for sid in ("legacy", "blank", "preserved")] == [
                "default", "default", "other"]


def test_completed_owner_backfill_does_not_attempt_refused_maintenance(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with SessionDB(db_path=path) as db:
        db.create_session("owned", "desktop", profile_name="default")
    monkeypatch.setattr(sessions, "_serving_profile", lambda profile: "default")
    monkeypatch.setattr(sessions, "_profile_store", lambda profile, *, read_only:
                        open_persistence_reader(path) if read_only else open_persistence(profile_scope(home=tmp_path)))
    attempts = []

    def refused(profile, run):
        attempts.append(profile)
        raise HTTPException(409, "Exclusive maintenance refused")

    monkeypatch.setattr("hermes_cli.web_server_sessions._with_session_maintenance", refused)
    app = FastAPI()
    app.include_router(sessions.manage_router)
    with TestClient(app) as client:
        for _ in range(3):
            response = client.post("/api/sessions/owner-backfill", json={})
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True, "stamped": 0, "profile": "default"}
    assert attempts == []


def test_unowned_rows_still_require_owner_authority(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with SessionDB(db_path=path) as db:
        db.create_session("legacy", "desktop")
        db.connection.execute("UPDATE sessions SET profile_name=NULL")
        db.connection.commit()
    monkeypatch.setattr(sessions, "_serving_profile", lambda profile: "default")
    monkeypatch.setattr(sessions, "_profile_store", lambda profile, *, read_only:
                        open_persistence_reader(path) if read_only else open_persistence(profile_scope(home=tmp_path)))

    def refused(profile, run):
        raise HTTPException(409, "Exclusive maintenance refused")

    monkeypatch.setattr("hermes_cli.web_server_sessions._with_session_maintenance", refused)
    app = FastAPI()
    app.include_router(sessions.manage_router)
    with TestClient(app) as client:
        assert client.post("/api/sessions/owner-backfill", json={}).status_code == 409
    with SessionDB(db_path=path, read_only=True) as db:
        assert db.require_session("legacy")["profile_name"] is None
