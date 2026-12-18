"""U3 tests: build_tree settledCount, project_tree_paging settled modes, mobile widget & capabilities."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import project_tree_paging, server


def _rpc(method: str, params: dict | None = None) -> dict:
    resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert resp is not None
    return resp


def _ok_rpc(method: str, params: dict | None = None) -> dict:
    resp = _rpc(method, params)
    assert "error" not in resp, resp.get("error")
    return resp["result"]


@pytest.fixture(autouse=True)
def _fast_git_probe(monkeypatch):
    from tui_gateway import git_probe

    git_probe.invalidate()
    project_tree_paging.clear_snapshots()

    def _fake_run_git(cwd, *_a):
        d = str(cwd)
        while d and d not in ("/", os.path.dirname(d)):
            if os.path.isdir(os.path.join(d, ".git")):
                return d
            d = os.path.dirname(d)
        return ""

    monkeypatch.setattr(git_probe, "run_git", _fake_run_git)
    yield
    git_probe.invalidate()
    project_tree_paging.clear_snapshots()


def _bind_profiles(monkeypatch, tmp_path: Path, homes: dict[str, Path]) -> None:
    from hermes_cli import profiles as profiles_mod

    monkeypatch.setattr(profiles_mod, "profile_exists", lambda name: name in homes)
    monkeypatch.setattr(profiles_mod, "get_profile_dir", lambda name: homes[name])
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr(profiles_mod, "get_active_profile_name", lambda: "default")


@contextlib.contextmanager
def _serve_home(home: Path):
    prev_home = server._hermes_home
    prev_db = server._db
    token = set_hermes_home_override(home)
    server._hermes_home = home
    server._db = None
    try:
        yield
    finally:
        if server._db is not None:
            server._db.close()
        server._db = prev_db
        server._hermes_home = prev_home
        reset_hermes_home_override(token)


def _seed_chat(
    home: Path,
    sid: str,
    *,
    cwd: str,
    ts: float,
    project_id: str | None = None,
    git_repo_root: str | None = None,
    settled: bool = False,
    settled_at: float | None = None,
    pinned: bool = False,
    settle_after_run: str | None = None,
) -> None:
    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, sid, "desktop", cwd=cwd)
        raw_holder(db)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET started_at=?, last_activity_at=?, title=?, "
                "project_id=?, git_repo_root=?, settled=?, settled_at=?, pinned=?, settle_after_run=? WHERE id=?",
                (
                    ts,
                    ts,
                    f"Title {sid}",
                    project_id,
                    git_repo_root,
                    1 if settled else 0,
                    settled_at,
                    1 if pinned else 0,
                    settle_after_run,
                    sid,
                ),
            )
        )
        seed_messages(db, sid, {"role": "user", "content": f"body {sid}"})
        raw_holder(db)._execute_write(
            lambda conn: conn.execute("UPDATE messages SET timestamp=? WHERE session_id=?", (ts, sid))
        )


def test_build_tree_counts_folder_inferred_and_git_root_settled_and_keeps_zero_active_nodes(
    monkeypatch, tmp_path
):
    """Folder-inferred and git-root projects with project_id=NULL get accurate settledCount,
    and projects with 0 active and N > 0 settled still render when settled='exclude'."""
    home = tmp_path / "launch"
    home.mkdir()
    folder_proj_dir = tmp_path / "folder-proj"
    folder_proj_dir.mkdir()
    git_auto_dir = tmp_path / "auto-git-repo"
    (git_auto_dir / ".git").mkdir(parents=True)
    zero_active_git_dir = tmp_path / "settled-only-repo"
    (zero_active_git_dir / ".git").mkdir(parents=True)
    _bind_profiles(monkeypatch, tmp_path, {"default": home})

    with _serve_home(home):
        pid = _ok_rpc("projects.create", {"name": "FolderProj", "folders": [str(folder_proj_dir)]})["project"]["id"]
        # Explicit project matched ONLY by folder (sessions.project_id IS NULL):
        _seed_chat(home, "fp-act", cwd=str(folder_proj_dir), ts=1_700_000_100.0)
        _seed_chat(
            home, "fp-set-1", cwd=str(folder_proj_dir), ts=1_700_000_050.0,
            settled=True, settled_at=1_700_000_500.0,
        )
        _seed_chat(
            home, "fp-set-2", cwd=str(folder_proj_dir), ts=1_700_000_040.0,
            settled=True, settled_at=1_700_000_600.0,
        )
        # Git-root auto-bucket with 1 active + 1 settled:
        _seed_chat(home, "ga-act", cwd=str(git_auto_dir), ts=1_700_000_200.0, git_repo_root=str(git_auto_dir))
        _seed_chat(
            home, "ga-set", cwd=str(git_auto_dir), ts=1_700_000_090.0,
            git_repo_root=str(git_auto_dir), settled=True, settled_at=1_700_000_700.0,
        )
        # Git-root auto-bucket with 0 active + 2 settled: MUST still render!
        _seed_chat(
            home, "zo-set-1", cwd=str(zero_active_git_dir), ts=1_700_000_030.0,
            git_repo_root=str(zero_active_git_dir), settled=True, settled_at=1_700_000_800.0,
        )
        _seed_chat(
            home, "zo-set-2", cwd=str(zero_active_git_dir), ts=1_700_000_020.0,
            git_repo_root=str(zero_active_git_dir), settled=True, settled_at=1_700_000_900.0,
        )

        # R14: omitted `settled` defaults to "include" (legacy clients see all sessions)
        tree_default = _ok_rpc("projects.tree", {"per_project_limit": 25})
        by_id_default = {p["id"]: p for p in tree_default["projects"]}
        assert by_id_default[pid]["sessionCount"] == 3
        assert by_id_default[pid]["settledCount"] == 2

        # Opt-in settled="exclude": active counts drop settled rows, settledCount stays exact,
        # and 0-active + N-settled auto-project STILL renders!
        tree_excl = _ok_rpc("projects.tree", {"per_project_limit": 25, "settled": "exclude"})
        by_id_excl = {p["id"]: p for p in tree_excl["projects"]}
        assert by_id_excl[pid]["sessionCount"] == 1
        assert by_id_excl[pid]["settledCount"] == 2
        assert [s["id"] for s in by_id_excl[pid]["previewSessions"]] == ["fp-act"]

        ga_node = next(p for p in tree_excl["projects"] if p["path"] == str(git_auto_dir))
        assert ga_node["sessionCount"] == 1
        assert ga_node["settledCount"] == 1

        zo_node = next(p for p in tree_excl["projects"] if p["path"] == str(zero_active_git_dir))
        assert zo_node["sessionCount"] == 0
        assert zo_node["settledCount"] == 2
        assert zo_node["previewSessions"] == []


def test_project_sessions_settled_only_paging_cache_isolation_and_cursor_mode_guard(
    monkeypatch, tmp_path
):
    """projects.project_sessions(settled='only') pages by (settled_at, id) DESC, disables
    pin shelf backfill, does not collide with active 5s cache, and rejects cross-mode cursors."""
    home = tmp_path / "launch"
    home.mkdir()
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    _bind_profiles(monkeypatch, tmp_path, {"default": home})

    with _serve_home(home):
        pid = _ok_rpc("projects.create", {"name": "ShelfProj", "folders": [str(proj_dir)]})["project"]["id"]
        # Seed 3 active (one pinned) and 4 settled (ordered differently by last_activity vs settled_at)
        for i in range(3):
            _seed_chat(
                home, f"act-{i}", cwd=str(proj_dir), ts=1_700_001_000.0 + i * 10,
                pinned=(i == 0), settle_after_run="adm:1:9" if i == 2 else None,
            )
        # Settled chats: intentionally invert started_at vs settled_at so settled order is distinct!
        settled_specs = [
            ("set-a", 1_700_000_400.0, 1_700_010_100.0),
            ("set-b", 1_700_000_300.0, 1_700_010_400.0),
            ("set-c", 1_700_000_200.0, 1_700_010_300.0),
            ("set-d", 1_700_000_100.0, 1_700_010_200.0),
        ]
        for sid, ts, sat in settled_specs:
            _seed_chat(home, sid, cwd=str(proj_dir), ts=ts, settled=True, settled_at=sat)

        def _lane_rows(node: dict) -> list[dict]:
            return [s for r in node.get("repos") or [] for g in r.get("groups") or [] for s in g.get("sessions") or []]

        # Warm the 5-second active cache with settled="exclude"
        excl_p1 = _ok_rpc("projects.project_sessions", {
            "project_id": pid, "limit": 2, "settled": "exclude", "pinned_ids": ["act-0"],
        })["project"]
        assert excl_p1["sessionCount"] == 3
        assert excl_p1["settledCount"] == 4
        excl_rows = _lane_rows(excl_p1)
        assert [s["id"] for s in excl_rows] == ["act-2", "act-1"]
        # Wire row exposes boolean settle_after_run, NEVER raw fence string
        assert excl_rows[0]["settle_after_run"] is True
        assert excl_rows[1]["settle_after_run"] is False
        assert excl_p1["nextCursor"]

        # Immediately call settled="only" on the same project — must NOT hit active cache!
        set_p1 = _ok_rpc("projects.project_sessions", {
            "project_id": pid, "limit": 2, "settled": "only", "pinned_ids": ["act-0"],
        })["project"]
        assert set_p1["sessionCount"] == 4
        assert set_p1["settledCount"] == 4
        assert set_p1["shelfSessions"] == []
        assert [s["id"] for s in _lane_rows(set_p1)] == ["set-b", "set-c"]
        assert set_p1["hasMore"] is True
        assert set_p1["nextCursor"]

        # Page 2 using settled="only" cursor returns remaining 2 in settled_at DESC order
        set_p2 = _ok_rpc("projects.project_sessions", {
            "project_id": pid, "limit": 2, "settled": "only", "cursor": set_p1["nextCursor"],
        })["project"]
        assert [s["id"] for s in _lane_rows(set_p2)] == ["set-d", "set-a"]
        assert set_p2["hasMore"] is False
        assert set_p2["nextCursor"] is None

        # Cross-mode cursor MUST be rejected!
        bad_cursor_resp = _rpc("projects.project_sessions", {
            "project_id": pid, "limit": 2, "settled": "only", "cursor": excl_p1["nextCursor"],
        })
        assert "error" in bad_cursor_resp


from tests.tui_gateway import test_methods_mobile as _mobile_fixtures
from tests.tui_gateway import test_methods_mobile_push as _push_fixtures

mobile_home = _mobile_fixtures.mobile_home
peer = _mobile_fixtures.peer
push_service = _push_fixtures.push_service


def test_mobile_widget_inbox_excludes_settled_and_rotates_signature(monkeypatch, request):
    """mobile_widget_inbox excludes settled=1 rows and widget_signature changes on settle."""
    _push_svc = request.getfixturevalue("push_service")
    _mhome = request.getfixturevalue("mobile_home")
    _peer = request.getfixturevalue("peer")
    from tests.tui_gateway.test_mobile_widget_inbox import register
    from tui_gateway.mobile_widget_inbox import inbox_snapshot

    monkeypatch.setattr("pathlib.Path.home", lambda: _mhome.parent)
    ops_home = _mhome / "profiles" / "ops"

    with open_persistence(profile_scope(home=ops_home)) as db:
        for sid, is_settled in (("active-unread", 0), ("settled-unread", 1)):
            seed_session(db, sid, "desktop")
            seed_messages(db, sid, {"role": "assistant", "content": f"reply {sid}"})
            raw_holder(db)._execute_write(
                lambda conn, sid=sid, is_settled=is_settled: conn.execute(
                    "UPDATE sessions SET last_read_at=0, settled=?, settled_at=? WHERE id=?",
                    (is_settled, 1_700_000_500.0 if is_settled else None, sid),
                )
            )

    params, _receipt = register(_peer)
    snap = inbox_snapshot(_push_svc.store, params["read_token"])
    ids = [item["session_id"] for item in snap["items"]]
    assert "active-unread" in ids
    assert "settled-unread" not in ids

    # Settling active-unread rotates widget_signature and removes it from snapshot
    from persistence_assembly import mobile_reads

    with open_persistence(profile_scope(home=ops_home)) as db:
        w_before = mobile_reads(db).widget_signature()
        raw_holder(db)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET settled=1, settled_at=1700000999.0 WHERE id='active-unread'"
            )
        )
        w_after = mobile_reads(db).widget_signature()
        assert w_after != w_before

    snap_after = inbox_snapshot(_push_svc.store, params["read_token"])
    assert "active-unread" not in [item["session_id"] for item in snap_after["items"]]


def test_mobile_capabilities_advertises_session_settle(monkeypatch, tmp_path):
    """mobile.capabilities advertises 'session_settle' in features and feature_versions."""
    home = tmp_path / "cap-home"
    home.mkdir()
    _bind_profiles(monkeypatch, tmp_path, {"default": home})
    with _serve_home(home):
        caps = _ok_rpc("mobile.capabilities", {})
        assert "session_settle" in caps["features"]
        assert caps["feature_versions"]["session_settle"] == 1
