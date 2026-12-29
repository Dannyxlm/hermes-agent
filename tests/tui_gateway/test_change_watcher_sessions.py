from __future__ import annotations

import sqlite3
import time
from contextlib import closing

from tui_gateway import server


def _seed_store(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT,
            last_activity_at REAL,
            message_count INTEGER,
            archived INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0
        );
        CREATE TABLE gateway_heartbeats (
            backend_id TEXT PRIMARY KEY,
            last_heartbeat REAL
        );
        INSERT INTO sessions(id, title, last_activity_at, message_count)
        VALUES ('session-1', 'Original', 100, 1);
        INSERT INTO gateway_heartbeats(backend_id, last_heartbeat)
        VALUES ('backend-1', 100);
        """
    )
    conn.commit()
    conn.close()


def test_sessions_signature_ignores_gateway_heartbeat_only_writes(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _seed_store(db_path)
    monkeypatch.setattr(server, "_watcher_home", lambda: tmp_path)
    monkeypatch.setattr(server, "_served_profile_homes", [])

    before = server._sessions_sig()
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE gateway_heartbeats SET last_heartbeat = 200")
    conn.commit()
    conn.close()

    assert server._sessions_sig() == before


def test_live_watch_expires_the_changed_chat_owner_and_every_reader_of_the_shared_projects(tmp_path, monkeypatch):
    from hermes_cli.web_routers import profile_sessions_cache as cache
    from tui_gateway.mobile_history_cache import history_pages

    homes = {"default": tmp_path, "worker": tmp_path / "profiles" / "worker"}
    homes["worker"].mkdir(parents=True)
    for path in (tmp_path / "projects.db", *(home / "state.db" for home in homes.values())):
        _seed_store(path)
    monkeypatch.setattr(server, "_watched_profile_homes", lambda: dict(homes))
    for attr in ("_change_sigs", "_change_checked_at", "_change_broadcast_at", "_change_backoff"):
        monkeypatch.setattr(server, attr, {})
    invalidations = []
    monkeypatch.setattr(history_pages, "invalidate", invalidations.append)
    t = 0

    def tick(event):
        nonlocal t
        t += 3
        server._process_watch_event(event, *server._CHANGE_WATCHES[event], clock=lambda: t, publish=False)

    def change(database):
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE sessions SET title = 'Renamed with a longer label'")
            db.commit()

    def revisions(home):
        return cache.profile_revision(home), cache.projects_tree_revision((home,))

    tick("sessions.changed")
    tick("projects.changed")
    initial = revisions(tmp_path)
    old_sessions, old_projects = revisions(homes["worker"])
    change(tmp_path / "projects.db")
    tick("projects.changed")
    current_sessions, current_projects = revisions(homes["worker"])
    assert old_sessions == current_sessions and old_projects != current_projects
    # One store serves every profile of the host, so the launch profile's tree expires too.
    assert initial[0] == revisions(tmp_path)[0] and initial[1] != revisions(tmp_path)[1]
    assert not invalidations
    initial = revisions(tmp_path)
    change(homes["worker"] / "state.db")
    tick("sessions.changed")
    new_sessions, new_projects = revisions(homes["worker"])
    assert old_sessions != new_sessions and current_projects != new_projects
    assert initial == revisions(tmp_path)
    assert invalidations == [homes["worker"]]

    homes.pop("worker")
    tick("sessions.changed")
    assert initial != revisions(tmp_path)
    assert invalidations[-1] is None


def test_sessions_signature_changes_for_session_metadata_updates(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _seed_store(db_path)
    monkeypatch.setattr(server, "_watcher_home", lambda: tmp_path)
    monkeypatch.setattr(server, "_served_profile_homes", [])

    before = server._sessions_sig()
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE sessions SET title = 'Renamed' WHERE id = 'session-1'")
    conn.commit()
    conn.close()

    assert server._sessions_sig() != before


def test_sessions_signature_sees_a_commit_inside_the_same_mtime_tick(tmp_path, monkeypatch):
    """Filesystem timestamps tick coarsely (~4 ms; whole seconds on some filesystems), and SQLite
    commits in place: a commit in the tick of the previous read leaves the DB/WAL mtime unchanged."""
    db_path = tmp_path / "state.db"
    _seed_store(db_path)
    monkeypatch.setattr(server, "_watcher_home", lambda: tmp_path)
    monkeypatch.setattr(server, "_served_profile_homes", [])
    frozen_mtime = time.time_ns()
    monkeypatch.setattr(server, "_newest_mtime_ns", lambda _paths: frozen_mtime)

    before = server._sessions_sig()
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE sessions SET title = 'Renamed' WHERE id = 'session-1'")
    conn.commit()
    conn.close()

    assert server._sessions_sig() != before


def test_current_store_notifies_on_committed_list_changes_without_scanning_history(tmp_path, monkeypatch):
    from persistence_assembly import open_persistence, profile_scope
    from persistence.sqlite.housekeeping.maintenance import SQLiteSessionMaintenance

    def count_digest(self, **kwargs):
        digests.append(True)
        return original_digest(self, **kwargs)

    original_digest = SQLiteSessionMaintenance.session_projection_digest
    digests = []
    monkeypatch.setattr(SQLiteSessionMaintenance, "session_projection_digest", count_digest)
    monkeypatch.setattr(server, "_watcher_home", lambda: tmp_path)
    monkeypatch.setattr(server, "_served_profile_homes", [])
    with open_persistence(profile_scope(home=tmp_path), eager=True):
        before = server._sessions_sig()
        with closing(sqlite3.connect(tmp_path / "state.db")) as writer:
            writer.execute("INSERT INTO sessions (id, source, started_at) VALUES ('session-1', 'cli', 1)")
            writer.rollback()
            assert server._sessions_sig() == before
            writer.execute("INSERT INTO sessions (id, source, started_at) VALUES ('session-1', 'cli', 1)")
            writer.commit()
            added = server._sessions_sig()
            assert added != before
            writer.execute("UPDATE sessions SET last_activity_at = 200 WHERE id = 'session-1'")
            writer.commit()
            assert server._sessions_sig() == added
            writer.execute("UPDATE sessions SET title = 'Renamed' WHERE id = 'session-1'")
            writer.commit()
            renamed = server._sessions_sig()
            assert renamed != added
            writer.execute("UPDATE sessions SET project_id = 'p_1' WHERE id = 'session-1'")
            writer.commit()
            moved = server._sessions_sig()
            assert moved != renamed, 'a move to another project was not noticed'
            writer.execute("DELETE FROM sessions WHERE id = 'session-1'")
            writer.commit()
            assert server._sessions_sig() != moved
    assert not digests, 'watcher scanned the full session projection on a current schema'


def test_project_watcher_detects_same_tick_wal_reuse_in_the_shared_store(tmp_path, monkeypatch):
    from hermes_cli import projects_db
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    from tui_gateway import change_watcher

    sibling = tmp_path / "profiles" / "worker"
    sibling.mkdir(parents=True)
    monkeypatch.setattr(change_watcher, "_watched_profile_homes", lambda: {"default": tmp_path, "worker": sibling})
    # Preserve actual sizes and paths, model a filesystem returning the same timestamp.
    files = change_watcher._files_sig
    monkeypatch.setattr(change_watcher, "_files_sig", lambda paths: tuple((p, 1, size) for p, _, size in files(paths)))
    target = tmp_path / "projects.db"
    try:
        with projects_db.connect_closing(target) as writer:
            projects_db.create_project(writer, name="Local")
            pid = projects_db.create_project(writer, name="Alpha", profile="worker")
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            projects_db.update_project(writer, pid, name="Bravo", profile="worker")
            writer.execute("PRAGMA wal_checkpoint(RESTART)")
            before = change_watcher._projects_sig()
            projects_db.update_project(writer, pid, name="Delta", profile="worker")
            after = change_watcher._projects_sig()
            payload = change_watcher._projects_changed_payload(before, after)
            assert payload and payload["profiles"] == ["default", "worker"]
            assert change_watcher._changed_listing_homes("projects.changed", before, after) == [None]
            close_data_version_probes(target)
            assert change_watcher._projects_sig() == after
    finally:
        close_data_version_probes(target)


def test_project_watcher_ignores_a_timestamp_change_without_a_commit(tmp_path, monkeypatch):
    from hermes_cli import projects_db
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    from tui_gateway import change_watcher

    monkeypatch.setattr(change_watcher, "_watched_profile_homes", lambda: {"default": tmp_path})
    path = tmp_path / "projects.db"
    try:
        with projects_db.connect_closing(path) as writer:
            projects_db.create_project(writer, name="Local")
            before = change_watcher._projects_sig()
            files = change_watcher._files_sig
            monkeypatch.setattr(change_watcher, "_files_sig", lambda paths: tuple((p, t + 1, s) for p, t, s in files(paths)))
            assert change_watcher._projects_sig() == before
    finally:
        close_data_version_probes(path)
