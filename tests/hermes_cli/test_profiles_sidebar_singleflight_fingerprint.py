"""The sidebar and project tree reuse unchanged responses and coalesce concurrent reads.

Committed database or WAL updates, effective visibility changes, corruption flags
and owner changes must invalidate the affected results before the next request.
"""

from __future__ import annotations

import shutil
import sys
import threading
from pathlib import Path
from types import FunctionType

import pytest

from tests.waiting import wait_until


@pytest.fixture
def profiles_on_disk(tmp_path, monkeypatch, _isolate_hermes_home):
    from hermes_cli import profiles
    from hermes_cli.web_routers import profiles as profiles_routes
    from hermes_constants import get_hermes_home

    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"

    for home in (default_home, worker_home):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    profiles_routes._sidebar_profile_cache_clear()
    yield {"default": default_home, "worker": worker_home, "profiles_root": profiles_root}
    profiles_routes._sidebar_profile_cache_clear()


@pytest.fixture
def client(profiles_on_disk):
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    http = TestClient(app)
    http.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return http


def _seed_session(home: Path, session_id: str, *, source: str = "desktop",
                  cwd: Path | None = None, parent_session_id: str | None = None,
                  title: str | None = None, model_config: dict | None = None,
                  notify: bool = True) -> None:
    from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as store:
        seed_session(
            store, session_id, source, cwd=str(cwd) if cwd else None,
            parent_session_id=parent_session_id, title=title, model_config=model_config,
        )
        seed_messages(store, session_id, {"role": "user", "content": "hi"})
    if notify:
        invalidate_profile_cache(home)


def _rename_session(home: Path, session_id: str, title: str, *, notify: bool = True) -> None:
    from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.set_title(session_id, title)
    if notify:
        invalidate_profile_cache(home)


def _seed_project(home: Path, name: str, folder: Path) -> str:
    from hermes_cli import projects_db
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)
    try:
        with projects_db.connect_closing() as conn:
            return projects_db.create_project(conn, name=name, folders=[str(folder)])
    finally:
        reset_hermes_home_override(token)


def _rename_project(home: Path, project_id: str, new_name: str) -> None:
    from hermes_cli import projects_db
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)
    try:
        with projects_db.connect_closing() as conn:
            projects_db.update_project(conn, project_id, name=new_name)
    finally:
        reset_hermes_home_override(token)

def _recent_ids(payload: dict) -> set[str]:
    return {row["id"] for row in payload["recents"]["sessions"]}


def _recent_titles(payload: dict) -> dict[str, str | None]:
    return {row["id"]: row.get("title") for row in payload["recents"]["sessions"]}


def _wait_all_in_wrapper(worker_tids: set[int], wrapper: FunctionType) -> None:
    wrapper_code = wrapper.__code__

    def all_contenders_waiting() -> bool:
        frames = sys._current_frames()
        in_wrapped = 0
        for tid in worker_tids:
            frame = frames.get(tid)
            while frame is not None:
                if frame.f_code is wrapper_code:
                    in_wrapped += 1
                    break
                frame = frame.f_back
        return in_wrapped == len(worker_tids)

    wait_until(all_contenders_waiting, timeout=5, what="all contenders inside singleflight wrapper")


@pytest.mark.parametrize("path", [
    "/api/profiles/sessions", "/api/profiles/sessions/sidebar?recents_profile=worker",
    "/api/profiles/projects/tree?profile=worker",
])
def test_temporary_enumeration_failure_cannot_cache_a_missing_sibling(
        path, profiles_on_disk, client, monkeypatch, tmp_path):
    from hermes_cli import profiles

    home = profiles_on_disk["worker"]
    _seed_session(home, "worker-only", title="Worker chat", cwd=tmp_path)
    _seed_project(home, "Worker project", tmp_path)
    enumerate_profiles = profiles.profiles_to_serve
    calls = 0

    def transient_failure(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:  # fail during the publication check
            raise OSError("roster changed during refresh")
        return enumerate_profiles(**kwargs)

    monkeypatch.setattr(profiles, "profiles_to_serve", transient_failure)
    first = client.get(path)
    assert first.status_code == 200
    assert calls == 2
    again = client.get(path)
    assert again.status_code == 200
    assert calls == 4  # the mismatched roster forced a fresh build
    assert "Worker" in again.text
    assert "Worker" in first.text
    assert client.get(path, headers={"If-None-Match": again.headers["etag"]}).status_code == 304


@pytest.fixture
def sidebar_work(monkeypatch):
    """Record each store open and the visibility applied to its recents query."""
    from hermes_cli.web_routers import profiles as profiles_routes

    reads = []
    scopes = []
    real_read = profiles_routes._read_profile_db
    real_rows = profiles_routes._listing_rows

    def recording_read(name, home, errors, fn):
        reads.append(name)
        return real_read(name, home, errors, fn)

    def recording_rows(store, **kwargs):
        # Only recents carries the desktop's cron exclusion in these requests.
        excluded = tuple(kwargs["exclude_sources"] or ())
        if "cron" in excluded:
            scopes.append((store.scope.profile_dir, kwargs["include_subagents"], excluded))
        return real_rows(store, **kwargs)

    def unexpected_policy_read(*args, **kwargs):
        pytest.fail("sidebar must reuse the visibility snapshot from cache validation")

    monkeypatch.setattr(profiles_routes, "_read_profile_db", recording_read)
    monkeypatch.setattr(profiles_routes, "_listing_rows", recording_rows)
    monkeypatch.setattr(profiles_routes, "subagent_listing_scope", unexpected_policy_read)
    return reads, scopes


def test_sidebar_sessions_invalidates_immediately_on_branch_and_rename(
    client, profiles_on_disk, sidebar_work
):
    default_home = profiles_on_disk["default"]
    _seed_session(default_home, "parent-1", title="parent")
    reads, scopes = sidebar_work
    expected = (default_home.resolve(), False, ("cron", "subagent"))

    params = {"recents_profile": "all", "recents_limit": 21, "recents_exclude": "cron,subagent"}
    first = client.get("/api/profiles/sessions/sidebar", params=params)
    assert _recent_ids(first.json()) == {"parent-1"}
    assert reads == ["default"]
    assert scopes == [expected]

    cached = client.get("/api/profiles/sessions/sidebar", params=params)
    assert _recent_ids(cached.json()) == {"parent-1"}
    assert cached.content == first.content
    assert reads == ["default"]
    assert scopes == [expected]

    _seed_session(
        default_home, "branch-1", parent_session_id="parent-1", title="branch",
        model_config={"_branched_from": "parent-1"},
    )
    after_branch = client.get("/api/profiles/sessions/sidebar", params=params,
                              headers={"If-None-Match": first.headers["etag"]})
    assert after_branch.status_code == 200
    assert _recent_ids(after_branch.json()) == {"parent-1", "branch-1"}
    assert reads == ["default"] * 2
    assert scopes == [expected] * 2

    _rename_session(default_home, "branch-1", "branch-renamed")
    after_rename = client.get("/api/profiles/sessions/sidebar", params=params,
                              headers={"If-None-Match": after_branch.headers["etag"]})
    assert after_rename.status_code == 200
    assert _recent_titles(after_rename.json())["branch-1"] == "branch-renamed"
    assert reads == ["default"] * 3
    assert scopes == [expected] * 3


def test_sidebar_sessions_invalidates_with_live_open_writer(
    client, profiles_on_disk, sidebar_work
):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    default_home = profiles_on_disk["default"]
    reads, scopes = sidebar_work
    expected = (default_home.resolve(), False, ("cron", "subagent"))

    params = {"recents_profile": "default", "recents_limit": 26, "recents_exclude": "cron,subagent"}
    with open_persistence(profile_scope(home=default_home)) as store:
        seed_session(store, "live-parent", "desktop", title="parent")
        seed_messages(store, "live-parent", {"role": "user", "content": "hi"})

        first = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert _recent_ids(first) == {"live-parent"}
        assert reads == ["default"]
        assert scopes == [expected]

        cached = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert _recent_ids(cached) == {"live-parent"}
        assert reads == ["default"]
        assert scopes == [expected]

        seed_session(
            store, "live-branch", "desktop", parent_session_id="live-parent",
            title="branch", model_config={"_branched_from": "live-parent"},
        )
        seed_messages(store, "live-branch", {"role": "user", "content": "branch turn"})
        from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
        invalidate_profile_cache(default_home)

        after_branch = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert _recent_ids(after_branch) == {"live-parent", "live-branch"}
        assert reads == ["default"] * 2
        assert scopes == [expected] * 2


def test_sidebar_sessions_respects_profile_scope_roster_and_config_changes(
    client, profiles_on_disk, sidebar_work
):
    default_home = profiles_on_disk["default"]
    worker_home = profiles_on_disk["worker"]
    profiles_root = profiles_on_disk["profiles_root"]

    _seed_session(default_home, "default-1")
    _seed_session(worker_home, "worker-1")

    reads, scopes = sidebar_work
    all_params = {"recents_profile": "all", "recents_limit": 22, "recents_exclude": "cron,subagent"}
    worker_params = {**all_params, "recents_profile": "worker"}

    assert _recent_ids(client.get("/api/profiles/sessions/sidebar", params=all_params).json()) == {
        "default-1", "worker-1"
    }
    assert _recent_ids(client.get("/api/profiles/sessions/sidebar", params=worker_params).json()) == {
        "worker-1"
    }
    reads.clear()
    scopes.clear()

    _seed_session(default_home, "default-2")
    worker_cached = client.get("/api/profiles/sessions/sidebar", params=worker_params).json()
    assert _recent_ids(worker_cached) == {"worker-1"}
    assert reads == []
    assert scopes == []

    all_after_default = client.get("/api/profiles/sessions/sidebar", params=all_params).json()
    assert _recent_ids(all_after_default) == {"default-1", "default-2", "worker-1"}
    assert reads == ["default"]
    assert scopes == [(default_home.resolve(), False, ("cron", "subagent"))]
    reads.clear()
    scopes.clear()

    _seed_session(worker_home, "worker-2")
    worker_fresh = client.get("/api/profiles/sessions/sidebar", params=worker_params).json()
    assert _recent_ids(worker_fresh) == {"worker-1", "worker-2"}
    assert reads == ["worker"]
    assert scopes == [(worker_home.resolve(), False, ("cron", "subagent"))]
    reads.clear()

    beta_home = profiles_root / "beta"
    beta_home.mkdir()
    (beta_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    _seed_session(beta_home, "beta-1")
    all_after_add = client.get("/api/profiles/sessions/sidebar", params=all_params).json()
    assert _recent_ids(all_after_add) == {"default-1", "default-2", "worker-1", "worker-2", "beta-1"}

    shutil.rmtree(beta_home)
    all_after_delete = client.get("/api/profiles/sessions/sidebar", params=all_params).json()
    assert _recent_ids(all_after_delete) == {"default-1", "default-2", "worker-1", "worker-2"}

    _seed_session(
        worker_home, "worker-sub", source="subagent", parent_session_id="worker-1",
        model_config={"_delegate_from": "worker-1"},
    )
    scopes.clear()
    before_toggle = client.get("/api/profiles/sessions/sidebar", params=worker_params).json()
    assert "worker-sub" not in _recent_ids(before_toggle)
    assert scopes == [(worker_home.resolve(), False, ("cron", "subagent"))]

    (worker_home / "config.yaml").write_text("sessions:\n  show_subagents: true\n", encoding="utf-8")
    scopes.clear()
    after_toggle = client.get("/api/profiles/sessions/sidebar", params=worker_params).json()
    assert "worker-sub" in _recent_ids(after_toggle)
    assert scopes == [(worker_home.resolve(), True, ("cron",))]


def test_sidebar_sessions_invalidates_on_managed_config_toggle(
    client, profiles_on_disk, tmp_path, monkeypatch
):
    from hermes_cli import managed_scope

    worker_home = profiles_on_disk["worker"]
    managed_dir = tmp_path / "managed"
    managed_dir.mkdir()
    managed_cfg = managed_dir / "config.yaml"
    managed_cfg.write_text("sessions:\n  show_subagents: false\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
    managed_scope.invalidate_managed_cache()

    _seed_session(worker_home, "worker-managed-parent")
    _seed_session(
        worker_home, "worker-managed-sub", source="subagent",
        parent_session_id="worker-managed-parent",
        model_config={"_delegate_from": "worker-managed-parent"},
    )

    params = {
        "recents_profile": "worker",
        "recents_limit": 27,
        "recents_exclude": "cron,subagent",
    }
    try:
        before = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert "worker-managed-sub" not in _recent_ids(before)

        managed_cfg.write_text("sessions:\n  show_subagents: true\n", encoding="utf-8")
        after = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert "worker-managed-sub" in _recent_ids(after)
    finally:
        managed_scope.invalidate_managed_cache()


def test_sidebar_sessions_invalidates_when_storage_corrupt_latch_flips(client, profiles_on_disk):
    from persistence.sqlite._state.health import mark_storage_corrupt, reset_storage_state

    default_home = profiles_on_disk["default"]
    _seed_session(default_home, "healthy-1")
    db_path = default_home / "state.db"
    params = {"recents_profile": "default", "recents_limit": 23}

    try:
        healthy = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert healthy["storage"] == {}
        assert _recent_ids(healthy) == {"healthy-1"}

        mark_storage_corrupt(db_path, RuntimeError("database disk image is malformed"))
        latched = client.get("/api/profiles/sessions/sidebar", params=params).json()
        assert latched["storage"] == {"default": "corrupt"}
    finally:
        reset_storage_state(db_path)


def test_paging_keeps_owner_tip_and_pin_identity_without_a_watcher(client, profiles_on_disk):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    for name in ("default", "worker"):
        with open_persistence(profile_scope(home=profiles_on_disk[name])) as store:
            for sid in ("same", "root", "tip", "old-1", "old-2"):
                seed_session(store, sid, "desktop", title=f"{name}-{sid}", pinned=sid == "same",
                             archived=sid.startswith("old"), parent_session_id="root" if sid == "tip" else None)
                seed_messages(store, sid, {"role": "user", "content": f"{name} {sid}"})
                if sid == "root":
                    store.sessions.end(sid, "compression")

    def fetch(query):
        response = client.get("/api/profiles/sessions" + query)
        assert response.status_code == 200
        payload = response.json()
        assert not payload.get("errors")
        return payload.get("recents", payload)

    def ids(rows):
        return {(r["profile"], r["id"]) for r in rows}

    expected = {(name, sid) for name in ("default", "worker") for sid in ("same", "tip")}
    for query in ("?limit=20", "/sidebar?recents_limit=20", "?limit=20"):
        listing = fetch(query)
        rows = listing["sessions"]
        assert ids(rows) == expected
        assert len(rows) == 4
        assert all(row["preview"].startswith(row["profile"] + " ") for row in rows)
        assert all(row["pinned"] == (row["id"] == "same") for row in rows)

    for query in ("?profile=worker", "/sidebar?recents_profile=worker"):
        assert ids(fetch(query)["sessions"]) == {("worker", "same"), ("worker", "tip")}

    def archived(offset):
        return fetch(f"?profile=worker&archived=only&limit=1&offset={offset}")

    pages = [archived(i) for i in (0, 1)]
    assert all(p["total"] == 2 for p in pages)
    assert [p["sessions"][0]["id"] for p in pages] == ["old-2", "old-1"]
    assert all(ids(p["sessions"][1:]) == {("worker", "same")} for p in pages)

    _rename_session(profiles_on_disk["worker"], "same", "Updated", notify=False)
    with open_persistence(profile_scope(home=profiles_on_disk["worker"])) as store:
        store.sessions.set_archived("old-2", False)
    # Without a watcher, the first request triggers background SWR convergence and subsequent reads settle.
    wait_until(
        lambda: ids(fetch("/sidebar?recents_limit=20")["sessions"]) == expected | {("worker", "old-2")},
        timeout=5.0,
        what="SWR convergence for unnotified DB rename+unarchive",
    )
    after = fetch("/sidebar?recents_limit=20")["sessions"]
    assert ids(after) == expected | {("worker", "old-2")}
    assert {r["profile"]: r["title"] for r in after if r["id"] == "same"} == {
        "default": "default-same", "worker": "Updated"}
    wait_until(
        lambda: archived(0)["total"] == 1,
        timeout=5.0,
        what="SWR convergence for archived count",
    )


def test_projects_build_with_the_exclusions_used_for_the_wire_key(client, profiles_on_disk, tmp_path, monkeypatch):
    from tui_gateway import server

    home = profiles_on_disk["worker"]
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "project-chat", cwd=repo)
    _seed_project(home, "Test", repo)
    exclude = server._project_path_excluder
    applied = []
    calls = 0

    def policy():
        nonlocal calls
        calls += 1
        return {"enabled": True, "roots": [], "exclude_paths": [] if calls == 2 else [str(repo)]}

    def capture(exclusions):
        applied.append(list(exclusions))
        return exclude(exclusions)

    monkeypatch.setattr(server, "_repo_discovery_policy", policy)
    monkeypatch.setattr(server, "_project_path_excluder", capture)
    for expected_calls in (2, 4, 5):
        result = client.get("/api/profiles/projects/tree?profile=worker")
        assert result.status_code == 200
        assert calls == expected_calls
    assert applied
    assert all(paths == [str(repo)] for paths in applied)


def test_projects_tree_invalidates_immediately_on_projects_and_state_mutations(
    client, profiles_on_disk, tmp_path, monkeypatch
):
    from hermes_cli.web_routers import profiles as profiles_routes

    default_home = profiles_on_disk["default"]
    worker_home = profiles_on_disk["worker"]
    repo_dir = tmp_path / "repos" / "alpha"
    worker_repo_dir = tmp_path / "repos" / "worker-repo"
    repo_dir.mkdir(parents=True)
    worker_repo_dir.mkdir(parents=True)

    _seed_session(default_home, "default-p1", cwd=repo_dir)
    _seed_session(worker_home, "worker-p1", cwd=worker_repo_dir)
    alpha_id = _seed_project(default_home, "Alpha", repo_dir)
    worker_proj_id = _seed_project(worker_home, "WorkerProj", worker_repo_dir)

    reads: list[str] = []
    real_read = profiles_routes._read_profile_db

    def recording_read(name, home, errors, fn):
        reads.append(name)
        return real_read(name, home, errors, fn)

    monkeypatch.setattr(profiles_routes, "_read_profile_db", recording_read)

    all_params = {"preview_limit": 3, "session_limit": 2001}
    worker_params = {"preview_limit": 3, "session_limit": 2001, "profile": "worker"}

    def _declared_by_label(payload: dict) -> dict[str, dict]:
        return {p["label"]: p for p in payload["projects"] if not p.get("isNoProject")}

    first = client.get("/api/profiles/projects/tree", params=all_params).json()
    assert _declared_by_label(first)["Alpha"]["sessionCount"] == 1
    assert "WorkerProj" in _declared_by_label(client.get("/api/profiles/projects/tree", params=worker_params).json())
    reads.clear()

    client.get("/api/profiles/projects/tree", params=all_params).json()
    client.get("/api/profiles/projects/tree", params=worker_params).json()
    assert reads == []

    _rename_project(default_home, alpha_id, "Alpha Renamed")
    after_proj_rename = client.get("/api/profiles/projects/tree", params=all_params).json()
    assert "Alpha Renamed" in _declared_by_label(after_proj_rename)
    client.get("/api/profiles/projects/tree", params=worker_params).json()
    reads.clear()

    _seed_session(default_home, "default-p2", cwd=repo_dir)
    client.get("/api/profiles/projects/tree", params=worker_params).json()
    assert reads == []
    after_session_add = client.get("/api/profiles/projects/tree", params=all_params).json()
    assert _declared_by_label(after_session_add)["Alpha Renamed"]["sessionCount"] == 2
    _rename_project(worker_home, worker_proj_id, "WorkerProj Renamed")
    after_worker_rename = client.get("/api/profiles/projects/tree", params=worker_params).json()
    assert "WorkerProj Renamed" in _declared_by_label(after_worker_rename)


def test_projects_tree_encodes_once_off_loop_and_revalidates_the_right_profile(
        profiles_on_disk, client, tmp_path, monkeypatch):
    import asyncio
    from hermes_cli.web_routers import profile_sessions_cache as cache, profiles as routes

    home = profiles_on_disk["worker"]
    _seed_session(home, "item", cwd=tmp_path, title="Première")
    _seed_project(home, "One", tmp_path)
    params = {"profile": "worker", "preview_limit": 2000}
    path = "/api/profiles/projects/tree"
    encoded = []
    original = cache.session_json_response

    def record(obj):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        encoded.append(True)
        return original(obj)

    monkeypatch.setattr(cache, "session_json_response", record)
    first = client.get(path, params=params)
    assert first.status_code == 200
    assert first.content == client.get(path, params=params).content
    assert len(encoded) == 1
    validator = {"If-None-Match": first.headers["etag"]}
    assert client.get(path, params=params, headers=validator).status_code == 304
    assert first.json() == routes.get_profiles_projects_tree(**params)
    _rename_session(home, "item", "Deuxième")
    changed = client.get(path, params=params, headers=validator)
    assert changed.status_code == 200 and changed.headers["etag"] != validator["If-None-Match"]
    assert "Deuxième" in changed.text
    assert len(encoded) == 2
    assert "Deuxième" not in client.get(path, params={"profile": "default"}, headers=validator).text
    monkeypatch.setattr(routes, "_SIDEBAR_CACHE_TTL_SECONDS", 0)
    assert client.get(path, params=params).content == changed.content


def test_oversized_project_body_does_not_stay_resident(profiles_on_disk, tmp_path, monkeypatch):
    from hermes_cli.web_routers import profile_sessions_cache as cache, profiles as routes
    from tui_gateway import server
    from unittest.mock import patch

    home = profiles_on_disk["default"]
    _seed_session(home, "large", cwd=tmp_path, title="x" * 100)
    _seed_project(home, "Folder", tmp_path)
    monkeypatch.setattr(cache, "_MAX_BODY_BYTES", 1)
    with patch.object(server, "_build_project_tree", wraps=server._build_project_tree) as build:
        first = routes.get_profiles_projects_tree(profile="default")
        assert routes.get_profiles_projects_tree(profile="default") == first
        assert build.call_count == 2


def test_projects_tree_reranks_only_the_changed_store(profiles_on_disk, tmp_path, monkeypatch):
    """Both owners share one folder. Keep the merge and project mapping live on every miss."""
    from hermes_cli.web_routers import profiles as routes
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository

    root, worker = profiles_on_disk["default"], profiles_on_disk["worker"]
    folder = tmp_path / "shared"
    folder.mkdir()
    for owner, home in (("left", root), ("right", worker)):
        _seed_session(home, owner, cwd=folder, title=owner)
    project = _seed_project(root, "Left", folder)
    _seed_project(worker, "Right", folder)
    ranks = []
    real = SQLiteSessionRepository.listing_rows

    def track(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        ranks.append(result[0]["id"])
        return result

    monkeypatch.setattr(SQLiteSessionRepository, "listing_rows", track)
    opens = []
    opener = routes._open_session_db_at_path

    def opened(path, **kwargs):
        opens.append(path.parent)
        return opener(path, **kwargs)

    monkeypatch.setattr(routes, "_open_session_db_at_path", opened)
    get = routes.get_profiles_projects_tree
    first = get(session_limit=50)
    assert not first["errors"]
    assert sorted(ranks) == ["left", "right"]
    ranks.clear()
    opens.clear()
    first["projects"][0]["previewSessions"].clear()
    _rename_session(worker, "right", "Latest")
    second = get(session_limit=50)
    assert ranks == ["right"]
    assert opens == [worker]
    opens.clear()
    ranks.clear()
    assert {row["title"] for p in second["projects"] for row in p["previewSessions"]} == {"left", "Latest"}
    _rename_project(root, project, "Renamed")
    remapped = get(session_limit=50)
    assert not ranks
    assert not opens
    assert any(p["label"] == "Renamed" for p in remapped["projects"])
    assert not get(preview_limit=0, session_limit=50)["errors"]
    assert not ranks
    get(session_limit=1)
    assert sorted(ranks) == ["left", "right"]
    ranks.clear()
    routes.invalidate_profile_cache()
    assert get(session_limit=50) == remapped
    assert sorted(ranks) == ["left", "right"]
    monkeypatch.setattr(routes, "_SIDEBAR_CACHE_TTL_SECONDS", 0)
    assert get(session_limit=50) == remapped


@pytest.mark.parametrize("sidebar", [False, True])
def test_group_listing_reranks_only_changed_profile_and_refills_visible_previews(
    client, profiles_on_disk, monkeypatch, sidebar,
):
    from hermes_cli.web_routers import profiles as routes
    from persistence_assembly import open_persistence, profile_scope

    first, second = profiles_on_disk["default"], profiles_on_disk["worker"]
    _seed_session(first, "older", title="Old")
    _seed_session(second, "newer", title="New")
    _seed_session(first, "latest", title="Latest")
    ranks = []
    rank = routes._listing_rows

    def ranked(store, **kwargs):
        ranks.append(store.scope.profile_dir)
        return rank(store, **kwargs)

    monkeypatch.setattr(routes, "_listing_rows", ranked)
    url = "/api/profiles/sessions" + ("/sidebar?recents_limit=2&messaging_limit=2" if sidebar else "?limit=2")
    initial = client.get(url)
    assert initial.status_code == 200
    assert set(ranks) == {first.resolve(), second.resolve()}
    ranks.clear()
    _rename_session(first, "latest", "Renamed")
    updated = client.get(url)
    assert updated.content != initial.content
    assert ranks == [first.resolve()] * (3 if sidebar else 1)
    ranks.clear()
    with open_persistence(profile_scope(home=first)) as store:
        store.sessions.set_archived("latest", True)
    from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
    invalidate_profile_cache(first)
    moved = client.get(url)
    assert ranks == [first.resolve()] * (3 if sidebar else 1)
    data = moved.json()
    visible = data["recents"]["sessions"] if sidebar else data["sessions"]
    assert {item["id"]: item["preview"] for item in visible} == {"older": "hi", "newer": "hi"}
    from hermes_cli.web_routers import profile_sessions_cache
    monkeypatch.setattr(profile_sessions_cache, "_FRESH_TTL_SECONDS", 0)
    monkeypatch.setattr(routes, "_SIDEBAR_CACHE_TTL_SECONDS", 0)
    assert moved.content == client.get(url).content


@pytest.mark.parametrize("sidebar", [True, False])
def test_newly_visible_sibling_preview_is_reused_until_its_store_changes(
    client, profiles_on_disk, monkeypatch, sidebar,
):
    from hermes_cli.web_routers import profiles as routes
    from persistence_assembly import open_persistence, profile_scope

    first, second = profiles_on_disk["default"], profiles_on_disk["worker"]
    _seed_session(second, "hidden", title="Hidden")
    _seed_session(first, "middle", title="Middle")
    _seed_session(first, "top", title="Top")
    opened = []
    real_open = routes._open_session_db_at_path

    def counting_open(path, **kwargs):
        opened.append(Path(path).parent.resolve())
        return real_open(path, **kwargs)

    monkeypatch.setattr(routes, "_open_session_db_at_path", counting_open)
    url = "/api/profiles/sessions" + ("/sidebar?recents_limit=2&messaging_limit=2" if sidebar else "?limit=2")

    def titles():
        data = client.get(url).json()
        rows = data["recents"]["sessions"] if sidebar else data["sessions"]
        return {row["title"]: row["preview"] for row in rows}

    assert titles() == {"Middle": "hi", "Top": "hi"}
    with open_persistence(profile_scope(home=first)) as store:
        store.sessions.set_archived("top", True)
    from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
    invalidate_profile_cache(first)
    assert titles() == {"Middle": "hi", "Hidden": "hi"}
    opened.clear()
    _rename_session(first, "middle", "Changed")
    assert titles() == {"Changed": "hi", "Hidden": "hi"}
    assert opened == [first.resolve()]
    _rename_session(second, "hidden", "Fresh")
    assert titles() == {"Changed": "hi", "Fresh": "hi"}


def test_projects_tree_fences_replaced_owner(profiles_on_disk, tmp_path, monkeypatch):
    from hermes_cli.web_routers import profiles as routes

    first, second = profiles_on_disk["default"], profiles_on_disk["worker"]
    for i, home in enumerate((first, second)):
        _seed_session(home, f"entry-{i}", cwd=tmp_path)
        _seed_project(home, f"Project {i}", tmp_path)
    roster = [("same", first)]
    monkeypatch.setattr(routes, "_scoped_profile_targets", lambda *args: list(roster))
    get = routes.get_profiles_projects_tree
    assert get()["scoped_session_ids"] == ["entry-0"]
    roster[:] = [("same", second)]
    assert get()["scoped_session_ids"] == ["entry-1"]


def test_sidebar_singleflight_coalesces_concurrent_requests_and_catches_mid_flight_writes(
    profiles_on_disk, monkeypatch
):
    from hermes_cli.web_routers import profiles as profiles_routes

    default_home = profiles_on_disk["default"]
    _seed_session(default_home, "parent-concurrent")

    workers = 8
    entered = threading.Event()
    release = threading.Event()
    scans = 0
    scans_lock = threading.Lock()
    real_read = profiles_routes._read_profile_db

    def gated_read(name, home, errors, fn):
        nonlocal scans
        with scans_lock:
            scans += 1
        result = real_read(name, home, errors, fn)
        entered.set()
        assert release.wait(timeout=5)
        return result

    monkeypatch.setattr(profiles_routes, "_read_profile_db", gated_read)

    results: list[dict | None] = [None] * workers
    errors: list[BaseException] = []

    def run_worker(idx: int) -> None:
        try:
            results[idx] = profiles_routes.get_profiles_sessions_sidebar(
                recents_profile="default", recents_limit=24
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()

    assert entered.wait(timeout=5)
    _wait_all_in_wrapper(
        {t.ident for t in threads if t.ident is not None},
        profiles_routes.get_profiles_sessions_sidebar,
    )
    release.set()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()

    assert errors == []
    assert scans == 1
    assert len({id(r) for r in results}) == workers
    assert all(_recent_ids(r) == {"parent-concurrent"} for r in results if r is not None)

    entered.clear()
    release.clear()
    _seed_session(default_home, "parent-inflight")

    inflight_out: list[dict] = []

    def run_inflight() -> None:
        inflight_out.append(
            profiles_routes.get_profiles_sessions_sidebar(
                recents_profile="default", recents_limit=25
            )
        )

    holder = threading.Thread(target=run_inflight)
    holder.start()
    assert entered.wait(timeout=5)

    _seed_session(default_home, "midflight-branch")
    release.set()
    holder.join(timeout=5)
    assert not holder.is_alive()
    assert _recent_ids(inflight_out[0]) == {"parent-concurrent", "parent-inflight"}

    monkeypatch.setattr(profiles_routes, "_read_profile_db", real_read)
    after = profiles_routes.get_profiles_sessions_sidebar(
        recents_profile="default", recents_limit=25
    )
    assert _recent_ids(after) == {"parent-concurrent", "parent-inflight", "midflight-branch"}


def test_projects_tree_coalesces_concurrent_requests_and_returns_copies(
    profiles_on_disk, tmp_path, monkeypatch
):
    from hermes_cli.web_routers import profiles as profiles_routes

    default_home = profiles_on_disk["default"]
    repo_dir = tmp_path / "repos" / "concurrent"
    repo_dir.mkdir(parents=True)
    _seed_session(default_home, "tree-concurrent", cwd=repo_dir)
    _seed_project(default_home, "Concurrent", repo_dir)

    workers = 8
    entered = threading.Event()
    release = threading.Event()
    scans = 0
    scans_lock = threading.Lock()
    real_read = profiles_routes._read_profile_db

    def gated_read(name, home, errors, fn):
        nonlocal scans
        with scans_lock:
            scans += 1
        result = real_read(name, home, errors, fn)
        entered.set()
        assert release.wait(timeout=5)
        return result

    monkeypatch.setattr(profiles_routes, "_read_profile_db", gated_read)

    results: list[dict | None] = [None] * workers
    errors: list[BaseException] = []

    def run_worker(idx: int) -> None:
        try:
            results[idx] = profiles_routes.get_profiles_projects_tree(
                preview_limit=3, session_limit=2002, profile="default"
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()

    assert entered.wait(timeout=5)
    _wait_all_in_wrapper(
        {t.ident for t in threads if t.ident is not None},
        profiles_routes.get_profiles_projects_tree,
    )
    release.set()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()

    assert errors == []
    assert scans == 1
    assert len({id(r) for r in results}) == workers
    assert all(r == results[0] for r in results)
