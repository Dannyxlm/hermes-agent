"""Changes and time cutoffs that must survive Family metadata reuse."""
from contextlib import closing
from dataclasses import asdict
import os
import sqlite3
import time

import pytest

import hermes_family as family
import hermes_family_storage as storage
from process_identity import holder_namespace_token
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.test_hermes_family import fixture_db, launch, session


@pytest.fixture(autouse=True)
def clear_caches():
    family.invalidate_profile_cache()
    yield
    family.invalidate_profile_cache()


def test_lease_renewal_expiration_and_dead_holder_are_live(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    now = time.time()
    holder = f"pid={os.getpid()}{holder_namespace_token()}:test"
    with SessionDB(path) as db:
        db.create_session("root", "cli")
        db.create_session("child", "cli")
        db.record_launch(launch_id="lane", kind="lane", launcher_profile="default",
                         launcher_session_id="root", child_profile="default")
        db.bind_launch("lane", child_session_id="child")
        db._write_sql("INSERT INTO session_turn_leases VALUES (?,?,?,?)",
                      ("child", holder, now, now + 10))
    stamp = time.time_ns() - 60_000_000_000
    os.utime(path, ns=(stamp, stamp))
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def leased(delta):
        clock[0] = now + delta
        snapshot = family.read_profile("default", path, seeds=[("default", "root")], since=now)
        return snapshot.sessions["child"]["turn_leased"]

    assert leased(0)
    assert not leased(10)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("UPDATE session_turn_leases SET expires_at=?", (now + 30,))
        assert leased(11)
        db.execute("UPDATE session_turn_leases SET expires_at=?", (now + 60,))
        assert leased(31)
        monkeypatch.setattr("process_identity.holder_process_is_dead", lambda holder: True)
        assert not leased(32)


@pytest.mark.parametrize("root", [None, ("default", "root")])
def test_cut_reuse_matches_an_uncached_read_through_each_boundary(tmp_path, monkeypatch, root):
    path = tmp_path / "state.db"
    with closing(fixture_db(path)) as db, db:
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id, role, content, tool_calls)")
        session(db, "root")
        for at in (50, 75):
            sid = f"lane-{at}"
            session(db, sid)
            launch(db, sid, kind="lane", finished=at, cause="success")
            db.execute("INSERT INTO messages(session_id,role,content) VALUES (?, 'assistant','finished')", (sid,))
    monkeypatch.setattr(family, "mtime_is_racy", lambda _: True)
    calls = []
    actual = family.read_metadata

    def counted(*args, **kwargs):
        calls.append(kwargs["since"])
        return actual(*args, **kwargs)

    monkeypatch.setattr(family, "read_metadata", counted)
    for cutoff in [40, 49, 50, 50.1, 75, 76, 80, 50, 20]:
        seeds = [root] if root else None
        kwargs = {"since": cutoff, "seeds": seeds}
        current = family.read_profile("default", path, **kwargs)
        expected = family.read_profile("default", path, trace=lambda sql: None, **kwargs)
        calls.pop()  # The traced read always bypasses reuse.
        assert asdict(current) == asdict(expected)
        current.sessions.clear()
        current.launches.clear()
    assert calls == [40, 50.1, 76, 50, 20]


def test_unrelated_launch_probes_reuse_only_the_same_revision_and_seed(tmp_path, monkeypatch):
    root = ("main", "root")
    paths = {name: tmp_path / name / "state.db" for name in ("main", "other")}
    for path in paths.values():
        path.parent.mkdir()
        with closing(fixture_db(path)) as db, db:
            session(db, "root")
            session(db, "another")
    probes = []
    run = storage.launch_probe

    def observe(conn, seeds):
        probes.append(list(seeds))
        return run(conn, seeds)

    monkeypatch.setattr(storage, "launch_probe", observe)
    def graph(seed, *, hide=False):
        def restrict(snapshot):
            if hide:
                snapshot.launches.clear()
        snapshots, failed = storage.read_graph(paths, family.read_profile, root=seed, since=0,
                                               filter_snapshot=restrict)
        assert failed == []
        return [row["launch_id"] for row in snapshots["other"].launches]

    assert graph(root) == graph(root) == []
    assert probes == [[root]]
    assert graph(("main", "another")) == []
    assert len(probes) == 2
    with closing(sqlite3.connect(paths["other"])) as db, db:
        session(db, "worker")
        launch(db, "worker", profile="other", launcher_profile="main")
    assert graph(root, hide=True) == []
    assert graph(root) == ["worker"]
    assert graph(("main", "another")) == []


def test_folder_failure_cannot_cache_a_missing_project(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with SessionDB(path) as db:
        db.create_session("root", "cli", cwd=str(tmp_path))
    projects = tmp_path / "projects.db"
    with closing(sqlite3.connect(projects)) as db, db:
        db.execute("CREATE TABLE projects(id, archived)")
        db.execute("INSERT INTO projects VALUES ('project', 0)")
        db.execute("CREATE TABLE project_folders(path, project_id)")
        db.execute("INSERT INTO project_folders VALUES (?, 'project')", (str(tmp_path),))
    monkeypatch.setattr(family, "mtime_is_racy", lambda _: False)
    connect = sqlite3.connect
    fail = True

    def transient(database, *args, **kwargs):
        nonlocal fail
        if "projects.db" in str(database) and fail:
            fail = False
            raise sqlite3.OperationalError("busy")
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", transient)
    assert family.read_profile("main", path).sessions["root"]["projectId"] is None
    assert family.read_profile("main", path).sessions["root"]["projectId"] == "project"


def test_snapshots_of_an_older_store_are_not_kept(tmp_path, monkeypatch):
    """Overview seeds move with the graph: each write brings keys that are asked for once and never again."""
    monkeypatch.setattr(family, "mtime_is_racy", lambda _: False)
    paths = {name: tmp_path / name / "state.db" for name in ("default", "other")}
    for path in paths.values():
        path.parent.mkdir()
        with closing(fixture_db(path)) as db, db:
            session(db, "root")
    family.read_profile("other", paths["other"], seeds=[("other", "root")])
    for number in range(5):
        with closing(sqlite3.connect(paths["default"])) as db, db:
            session(db, f"chat-{number}")
        for walk in ("descendants", "ancestors"):
            seen = family.read_profile("default", paths["default"], seeds=[("default", f"chat-{number}")], walk=walk)
            assert list(seen.sessions) == [f"chat-{number}"]
    kept = [(key[0], key[2]) for key in family._READ_PROFILE_CACHE]
    assert sorted(kept) == [("default", (("default", "chat-4"),))] * 2 + [("other", (("other", "root"),))]


def test_a_slow_reader_does_not_drop_a_newer_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with closing(fixture_db(path)) as db, db:
        session(db, "root")
        session(db, "other")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")  # as the real store: a write does not wait for the reader
    root, other = [("default", "root")], [("default", "other")]
    actual, reads = family.read_metadata, []

    def overtaken(*args, **kwargs):
        reads.append(kwargs["seeds"])
        found = actual(*args, **kwargs)
        if kwargs["seeds"] == root:  # while it reads, the store moves on and someone else caches the new state
            with closing(sqlite3.connect(path)) as db, db:
                session(db, "newer")
            family.read_profile("default", path, seeds=other)
        return found

    monkeypatch.setattr(family, "read_metadata", overtaken)
    family.read_profile("default", path, seeds=root)
    family.read_profile("default", path, seeds=other)
    assert reads == [root, other], "the newer snapshot was still there"


def test_graphs_at_older_versions_are_not_kept():
    def read(home, since, version):
        family.cached_family_graph(("family.overview", home, None, since), (("default", "path", version),),
                                   cacheable=True, build=lambda: ({"default": family.Profile("default", {}, [])}, []))

    read("other-home", 0, 1)
    for version in range(5):
        read("home", version, version)
        read("home", version + 0.5, version)
    assert [key[1:] for key in family._FAMILY_GRAPH_CACHE] == [
        ("other-home", None, 0), ("home", None, 4), ("home", None, 4.5)]
