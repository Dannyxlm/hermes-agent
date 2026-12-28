"""A title audit uses the same profile-scoped session page as a normal list."""
import sqlite3
from unittest.mock import patch

from fastapi import FastAPI
from starlette.testclient import TestClient

from hermes_cli.web_routers import profiles
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session


def test_session_titles_keep_compressed_owners_and_pins_without_polluting_full_pages(_isolate_hermes_home):
    app = FastAPI()
    app.include_router(profiles.sessions_router)
    with open_persistence(profile_scope()) as store:
        seed_session(store, "pin", "desktop", title="Group: Core", pinned=True, archived=True)
        seed_session(store, "hidden", "desktop", title="Agent Inbox", hidden=True)
        seed_session(store, "root", "desktop", end_reason="compression")
        seed_session(store, "middle", "desktop", parent_session_id="root", title="Bot Chat", end_reason="compression")
        seed_session(store, "tip", "desktop", parent_session_id="middle")
        seed_messages(store, "tip", {"role": "user", "content": "a private preview"})
        seed_session(store, "draft", "desktop")

    path = "/api/profiles/sessions?profile=default&order=created&archived=exclude&min_messages=0&limit=2"
    titles = path + "&titles_only=true"
    with TestClient(app) as client:
        compact = client.get(titles)
        assert compact.status_code == 200
        rows = compact.json()["sessions"]
        assert [row["id"] for row in rows] == ["draft", "tip", "pin"]
        assert rows[1]["title"] == "Bot Chat"
        assert rows[1]["_lineage_ids"] == ["root", "middle", "tip"]
        assert rows[2]["archived"] and rows[2]["pinned"]
        assert all(row["profile"] == "default" for row in rows)
        assert client.get(titles, headers={"If-None-Match": compact.headers["etag"]}).status_code == 304
        ordinary = client.get(path, headers={"If-None-Match": compact.headers["etag"]})
        assert ordinary.status_code == 200
        assert ordinary.json()["sessions"][1]["preview"] == "a private preview"
        fields = ("id", "profile", "title", "started_at", "pinned", "archived", "settled", "settled_at",
                  "settle_after_run", "_lineage_root_id", "_lineage_ids")
        expected = ordinary.json()
        expected["sessions"] = [{k: r[k] for k in fields if k in r} for r in expected["sessions"]]
        assert compact.json() == expected
        assert client.get(titles).content == compact.content
        assert client.get("/api/profiles/sessions?titles_only=true").status_code == 400
        assert client.get(titles + "&full=true").status_code == 400


def test_failed_title_audit_keeps_profile_error_and_retries_without_a_write(_isolate_hermes_home):
    app = FastAPI()
    app.include_router(profiles.sessions_router)
    with open_persistence(profile_scope()) as store:
        seed_session(store, "chat", "desktop", title="Bot Chat")

    path = "/api/profiles/sessions?profile=default&order=created&titles_only=true"
    with TestClient(app) as client:
        with patch.object(profiles, "_open_session_db_at_path", side_effect=sqlite3.OperationalError("busy")):
            assert client.get(path).json()["errors"] == [{"profile": "default", "error": "Could not read the session store. Check the server logs for details."}]
        recovered = client.get(path).json()
        assert recovered["errors"] == []
        assert [row["id"] for row in recovered["sessions"]] == ["chat"]
