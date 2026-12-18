"""U3 REST tests: opt-in settled filter, keyset cursor, _LIST_TOTALS delta counts, PATCH & search."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import server as _gateway_server  # preload before _isolate_hermes_home guard


@pytest.fixture
def rest_client(monkeypatch, _isolate_hermes_home):
    from hermes_cli.web_routers import profile_sessions_cache, profiles, sessions
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home
    from tui_gateway import session_change_cursor

    assert _gateway_server is not None
    session_change_cursor.reset_for_tests()
    monkeypatch.setattr(profile_sessions_cache, "_FRESH_TTL_SECONDS", 0.0)
    monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    profiles._sidebar_profile_cache_clear()
    sessions._LIST_TOTALS.clear()

    home = get_hermes_home()
    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    yield client, home
    profiles._sidebar_profile_cache_clear()
    sessions._LIST_TOTALS.clear()
    session_change_cursor.reset_for_tests()


def _seed(
    home: Path,
    sid: str,
    *,
    cwd: str | None = None,
    ts: float = 1_700_000_100.0,
    settled: bool = False,
    settled_at: float | None = None,
    pinned: bool = False,
    settle_after_run: str | None = None,
    title: str | None = None,
    body: str | None = None,
) -> None:
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, sid, "desktop", cwd=cwd, title=title or f"Chat {sid}")
        raw_holder(store)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET started_at=?, last_activity_at=?, settled=?, settled_at=?, "
                "pinned=?, settle_after_run=? WHERE id=?",
                (
                    ts,
                    ts,
                    1 if settled else 0,
                    settled_at,
                    1 if pinned else 0,
                    settle_after_run,
                    sid,
                ),
            )
        )
        seed_messages(store, sid, {"role": "user", "content": body or f"hello {sid}"})
        raw_holder(store)._execute_write(
            lambda conn: conn.execute("UPDATE messages SET timestamp=? WHERE session_id=?", (ts, sid))
        )


def test_get_sessions_opt_in_settled_filter_wire_booleans_and_delta_totals(rest_client, tmp_path):
    client, home = rest_client
    ws_a = str(tmp_path / "ws-a")
    ws_b = str(tmp_path / "ws-b")
    os.makedirs(ws_a, exist_ok=True)
    os.makedirs(ws_b, exist_ok=True)

    _seed(home, "act-1", cwd=ws_a, ts=1_700_001_000.0, settle_after_run="adm:2:11")
    _seed(home, "set-1", cwd=ws_a, ts=1_700_000_900.0, settled=True, settled_at=1_700_002_100.0)
    _seed(home, "set-2", cwd=ws_b, ts=1_700_000_800.0, settled=True, settled_at=1_700_002_200.0)

    # R14: omitted `settled` defaults to "include"
    default_resp = client.get("/api/sessions?limit=20&offset=0&archived=exclude")
    assert default_resp.status_code == 200
    default_body = default_resp.json()
    assert {r["id"] for r in default_body["sessions"]} == {"act-1", "set-1", "set-2"}
    by_id = {r["id"]: r for r in default_body["sessions"]}
    assert by_id["act-1"]["settled"] is False
    assert by_id["act-1"]["settle_after_run"] is True
    assert by_id["set-1"]["settled"] is True
    assert by_id["set-1"]["settled_at"] == 1_700_002_100.0
    assert by_id["set-1"]["settle_after_run"] is False

    # Opt-in `settled=exclude`: excludes settled rows and surfaces settled counts + workspace map
    tracked_excludes = "kanban,tool,oneshot,subagent"
    excl_resp = client.get(
        f"/api/sessions?limit=20&offset=0&archived=exclude&settled=exclude&exclude_sources={tracked_excludes}&change_cursor=true"
    )
    assert excl_resp.status_code == 200
    excl_body = excl_resp.json()
    assert [r["id"] for r in excl_body["sessions"]] == ["act-1"]
    assert excl_body["total"] == 1
    assert excl_body["settled_count"] == 2
    norm_a = os.path.normpath(os.path.realpath(ws_a))
    norm_b = os.path.normpath(os.path.realpath(ws_b))
    assert excl_body["settled_counts_by_workspace"].get(norm_a) == 1
    assert excl_body["settled_counts_by_workspace"].get(norm_b) == 1

    # Unchanged delta (`changed_since`) retains settled_count & settled_counts_by_workspace
    cursor = excl_body.get("change_cursor")
    assert cursor
    delta_resp = client.get(
        f"/api/sessions?limit=20&offset=0&archived=exclude&settled=exclude&exclude_sources={tracked_excludes}&changed_since={cursor}"
    )
    assert delta_resp.status_code == 200
    delta_body = delta_resp.json()
    assert delta_body.get("delta") is True
    assert delta_body.get("repair") is False
    assert delta_body["sessions"] == []
    assert delta_body["total"] == 1
    assert delta_body["settled_count"] == 2
    assert delta_body["settled_counts_by_workspace"].get(norm_a) == 1


def test_get_sessions_settled_only_keyset_cursor_shift_free_and_no_pin_backfill(rest_client):
    client, home = rest_client
    _seed(home, "act-pinned", ts=1_700_005_000.0, pinned=True)
    _seed(home, "set-1", ts=1_700_000_100.0, settled=True, settled_at=1_700_010_100.0)
    _seed(home, "set-2", ts=1_700_000_200.0, settled=True, settled_at=1_700_010_200.0)
    _seed(home, "set-3", ts=1_700_000_300.0, settled=True, settled_at=1_700_010_300.0)
    _seed(home, "set-4", ts=1_700_000_400.0, settled=True, settled_at=1_700_010_400.0)

    p1 = client.get("/api/sessions?limit=2&settled=only&order=settled&archived=exclude").json()
    assert [r["id"] for r in p1["sessions"]] == ["set-4", "set-3"]
    assert p1["next_settled_cursor"]

    # Concurrent settle arrives AFTER page 1 with a newer settled_at!
    _seed(home, "set-5", ts=1_700_000_500.0, settled=True, settled_at=1_700_010_999.0)

    # Keyset cursor stays strictly shift-free (no duplicate set-3, no act-pinned backfill!)
    p2 = client.get(
        f"/api/sessions?limit=2&settled=only&order=settled&archived=exclude&settled_cursor={p1['next_settled_cursor']}"
    ).json()
    assert [r["id"] for r in p2["sessions"]] == ["set-2", "set-1"]
    assert p2["next_settled_cursor"] is None


def test_profiles_sessions_sidebar_and_tree_support_settled_modes(rest_client, tmp_path):
    client, home = rest_client
    ws = str(tmp_path / "proj-ws")
    os.makedirs(ws, exist_ok=True)
    _seed(home, "p-act", cwd=ws, ts=1_700_001_000.0, title="Active Alpha")
    _seed(home, "p-set-1", cwd=ws, ts=1_700_000_200.0, settled=True, settled_at=1_700_020_100.0, title="Settled One")
    _seed(home, "p-set-2", cwd=ws, ts=1_700_000_300.0, settled=True, settled_at=1_700_020_200.0, title="Settled Two")

    # /api/profiles/sessions default = include
    all_rows = client.get("/api/profiles/sessions?profile=default&archived=exclude&min_messages=0").json()
    assert {r["id"] for r in all_rows["sessions"]} == {"p-act", "p-set-1", "p-set-2"}
    assert all_rows["settled_count"] == 2

    # /api/profiles/sessions settled=exclude
    excl = client.get("/api/profiles/sessions?profile=default&archived=exclude&min_messages=0&settled=exclude").json()
    assert [r["id"] for r in excl["sessions"]] == ["p-act"]
    assert excl["total"] == 1
    assert excl["settled_count"] == 2

    # /api/profiles/sessions settled=only&order=settled keyset paging
    s1 = client.get(
        "/api/profiles/sessions?profile=default&archived=exclude&min_messages=0&settled=only&order=settled&limit=1"
    ).json()
    assert [r["id"] for r in s1["sessions"]] == ["p-set-2"]
    assert s1["next_settled_cursor"]
    s2 = client.get(
        "/api/profiles/sessions?profile=default&archived=exclude&min_messages=0&settled=only&order=settled&limit=1"
        f"&settled_cursor={s1['next_settled_cursor']}"
    ).json()
    assert [r["id"] for r in s2["sessions"]] == ["p-set-1"]
    assert s2["next_settled_cursor"] is None

    # /api/profiles/sessions search filter respects settled mode
    filtered = client.get(
        "/api/profiles/sessions?profile=default&archived=exclude&min_messages=0&settled=only&search=settled"
    ).json()
    assert {r["id"] for r in filtered["sessions"]} == {"p-set-1", "p-set-2"}

    # /api/profiles/sessions/sidebar settled=exclude
    sb = client.get("/api/profiles/sessions/sidebar?recents_profile=default&settled=exclude").json()
    assert [r["id"] for r in sb["recents"]["sessions"]] == ["p-act"]
    assert sb["settled_count"] == 2

    # /api/profiles/projects/tree settled=exclude keeps project settledCount accurate
    tree = client.get("/api/profiles/projects/tree?profile=default&settled=exclude&per_project_limit=25").json()
    assert sum(p.get("settledCount", 0) for p in tree["projects"]) == 2
    assert sum(p.get("sessionCount", 0) for p in tree["projects"]) == 1


def test_search_includes_settled_and_patch_session_forwards_settle_fields(rest_client):
    client, home = rest_client
    _seed(home, "patch-target", ts=1_700_001_000.0, pinned=True, body="unique_zephyr_token_42")

    with open_persistence(profile_scope(home=home)) as store:
        rec = store.sessions.get("patch-target")
        assert rec is not None
        rev = rec.runtime_revision

    # PATCH /api/sessions/{id} settles via operation="sidebar" and returns Undo receipt fields
    patch_resp = client.patch(
        "/api/sessions/patch-target",
        json={
            "settled": True,
            "request_id": "req-rest-settle-1",
            "expected_revision": rev,
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    body = patch_resp.json()
    assert body["ok"] is True
    assert body["previous_pinned"] is True

    # GET /api/sessions/search still finds settled chats and surfaces settled & settled_at
    search_resp = client.get("/api/sessions/search?q=unique_zephyr_token_42")
    assert search_resp.status_code == 200
    results = search_resp.json()["results"]
    assert len(results) == 1
    assert results[0]["session_id"] == "patch-target"
    assert results[0]["settled"] is True
    assert results[0]["settled_at"] is not None

    # Undo via PATCH with settled=False & pinned=True
    with open_persistence(profile_scope(home=home)) as store:
        rev2 = store.sessions.get("patch-target").runtime_revision
    undo_resp = client.patch(
        "/api/sessions/patch-target",
        json={
            "settled": False,
            "pinned": True,
            "request_id": "req-rest-unsettle-1",
            "expected_revision": rev2,
        },
    )
    assert undo_resp.status_code == 200, undo_resp.text
    with open_persistence(profile_scope(home=home)) as store:
        after = store.sessions.get("patch-target")
        assert after.settled is False
        assert after.pinned is True


def test_session_detail_and_batch_coerce_settled_and_hide_fence_string(rest_client):
    client, home = rest_client
    _seed(home, "detail-armed", ts=1_700_001_000.0, settled=False, settle_after_run="adm:3:secret-fence-1")
    _seed(home, "detail-settled", ts=1_700_000_900.0, settled=True, settled_at=1_700_002_500.0)

    detail_resp = client.get("/api/sessions/detail-armed")
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["settled"] is False
    assert detail["settle_after_run"] is True
    assert not isinstance(detail["settle_after_run"], str)

    settled_resp = client.get("/api/sessions/detail-settled")
    assert settled_resp.status_code == 200, settled_resp.text
    settled = settled_resp.json()
    assert settled["settled"] is True
    assert settled["settled_at"] == 1_700_002_500.0
    assert settled["settle_after_run"] is False

    batch_resp = client.get("/api/sessions/batch?ids=detail-armed,detail-settled")
    assert batch_resp.status_code == 200, batch_resp.text
    by_id = {row["id"]: row for row in batch_resp.json()["sessions"]}
    assert by_id["detail-armed"]["settled"] is False
    assert by_id["detail-armed"]["settle_after_run"] is True
    assert by_id["detail-settled"]["settled"] is True
    assert by_id["detail-settled"]["settle_after_run"] is False
