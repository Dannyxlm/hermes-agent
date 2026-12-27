"""A Family poll reads the current graph and current controls, independently of fleet size."""
import asyncio
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.session_authority import LiveSession
from tests.test_hermes_family import launch

pytest_plugins = ["tests.gateway.test_family_review"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session.family", "family.overview"])
async def test_small_graph_does_not_authorize_unrelated_history(reader, monkeypatch, method):
    db, authority, connection = reader
    db.create_session("lane", "tool")
    launch(db.connection, "lane", kind="lane")
    db.connection.commit()
    for sid in ["root", "lane", *(f"cold-{i}" for i in range(100))]:
        authority.sessions[sid] = LiveSession(None, "history:" + sid)
    calls = []
    bindings = authority.persistence.bindings
    batch = type(bindings).history_bindings
    loop_thread = threading.get_ident()

    def read_batch(self, ids):
        assert threading.get_ident() != loop_thread
        calls.append(set(ids))
        return batch(self, ids)

    def no_single(*args):
        pytest.fail("synchronous history binding lookup")

    monkeypatch.setattr(type(bindings), "history_binding", no_single)
    monkeypatch.setattr(type(bindings), "history_bindings", read_batch)
    authority._native_legacy_transports = {connection.actor.transport_id: connection.actor}
    params = {"profile": "default", "session_id": "root"} if method == "session.family" else {}
    try:
        request = {"id": 1, "method": method, "params": params}
        assert "result" in await connection.dispatch(request)
        assert calls == [{"root", "lane"}]
        if method == "session.family":
            authority._native_legacy_transports.clear()
            assert (await connection.dispatch(request))["error"]["message"] == "not_found"
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_stop_keeps_off_graph_owner_without_per_owner_path_work(reader, monkeypatch):
    db, authority, connection = reader
    entries, agents = {}, {}
    for i in range(32):
        sid, route = f"owner-{i}", f"route-{i}"
        authority.sessions[sid] = LiveSession(None, route)
        entries[route] = agents[route] = SimpleNamespace(session_id=sid)
    authority.runner.session_store = SimpleNamespace(_lock=threading.Lock(), _entries=entries)
    authority.runner._resident_agent_for = agents.get
    registry = SimpleNamespace(_lock=threading.Lock(), _running={}, _finished={})
    monkeypatch.setitem(sys.modules, "terminal_backends.process_registry", SimpleNamespace(process_registry=registry))
    monkeypatch.delitem(sys.modules, "agent.subagents.registry", raising=False)
    resolves = []
    resolve = Path.resolve

    def counted(path, *args, **kwargs):
        if registry._lock.locked():
            resolves.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    for pid, owner in [("match", "owner-31"), ("wrong", "owner-30")]:
        launch(db.connection, pid, kind="process", backend=pid)
        registry._running[pid] = SimpleNamespace(id=pid, owner_profile_home=authority.profile_id,
            session_key="route-31", owner_task_id=owner, task_id=owner, exited=False, detached=False,
            _scope_stop_pending=False, exit_code=None, command="fixture", exited_at=None, _heartbeat_last=0)
    db.connection.commit()
    try:
        result = await connection.dispatch({"id": 1, "method": "session.family",
                                            "params": {"profile": "default", "session_id": "root"}})
        actions = {node["backend_ref"]: node["actions"] for node in result["result"]["nodes"]}
        assert "stop" in actions["match"] and "stop" not in actions["wrong"]
        assert len(resolves) <= 2 * len(registry._running)
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_overview_does_not_replay_expired_lease(reader, monkeypatch):
    db, _, connection = reader
    db.create_session("lane", "tool")
    launch(db.connection, "lane", kind="lane")
    now = time.time()
    db.connection.execute("INSERT INTO session_turn_leases VALUES (?,?,?,?)", ("lane", "holder", now, now + 5))
    db.connection.commit()
    monkeypatch.setattr("process_identity.holder_process_is_dead", lambda holder: False)
    request = {"id": 1, "method": "family.overview", "params": {"since": 0}}
    try:
        assert (await connection.dispatch(request))["result"]["roots"]
        monkeypatch.setattr(time, "time", lambda: now + 6)
        assert not (await connection.dispatch(request))["result"]["roots"]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_history_root_evicted_while_reading_bindings_fails_closed(reader, monkeypatch):
    _, authority, connection = reader
    authority.sessions["root"] = LiveSession(None, "history:root")
    loop = asyncio.get_running_loop()
    bindings = type(authority.persistence.bindings)
    batch = bindings.history_bindings

    def evict(self, ids):
        result = batch(self, ids)
        loop.call_soon_threadsafe(authority.sessions.pop, "root")
        return result

    monkeypatch.setattr(bindings, "history_bindings", evict)
    try:
        response = await connection.dispatch({"id": 1, "method": "session.family",
                                              "params": {"profile": "default", "session_id": "root"}})
        assert response["error"]["message"] == "not_found"
        assert not authority.sessions
    finally:
        await connection.close()


def test_read_profile_caches_with_active_lease_and_respects_expiry_and_dead_holder(tmp_path, monkeypatch):
    import os
    import hermes_family as family
    from process_identity import holder_namespace_token
    from tests.persistence_sqlite.core._fork_store import SessionDB

    family.invalidate_profile_cache()
    path = tmp_path / "state.db"
    now = 1_700_000_000.0
    holder = f"pid={os.getpid()}{holder_namespace_token()}:cache-lease-test"
    with SessionDB(path) as db:
        db.create_session("root", "cli")
        db.create_session("child", "cli")
        db.record_launch(launch_id="lane", kind="lane", launcher_profile="default",
                         launcher_session_id="root", child_profile="default")
        db.bind_launch("lane", child_session_id="child")
        db._write_sql("INSERT INTO session_turn_leases VALUES (?,?,?,?)", ("child", holder, now, now + 30))
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    calls = []
    real_meta = family._DEFAULT_READ_METADATA

    def spy_meta(*args, **kwargs):
        calls.append(1)
        return real_meta(*args, **kwargs)

    monkeypatch.setattr(family, "read_metadata", spy_meta)
    monkeypatch.setattr(family, "_DEFAULT_READ_METADATA", spy_meta)
    try:
        first = family.read_profile("default", path, seeds=[("default", "root")], since=now - 10)
        second = family.read_profile("default", path, seeds=[("default", "root")], since=now - 10)
        assert first.sessions["child"]["turn_leased"] is True
        assert second.sessions["child"]["turn_leased"] is True
        assert len(calls) == 1, "active lease should still hit _READ_PROFILE_CACHE"
        # Expiry is reflected on cache hit without a DB write or cache miss.
        clock[0] = now + 31
        expired = family.read_profile("default", path, seeds=[("default", "root")], since=now - 10)
        assert expired.sessions["child"]["turn_leased"] is False
        assert len(calls) == 1
        # Dead holder is reflected on cache hit without a DB write.
        clock[0] = now + 5
        monkeypatch.setattr("process_identity.holder_process_is_dead", lambda h: True)
        dead = family.read_profile("default", path, seeds=[("default", "root")], since=now - 10)
        assert dead.sessions["child"]["turn_leased"] is False
        assert len(calls) == 1
    finally:
        family.invalidate_profile_cache()


def test_descendant_pruning_skips_dead_leaves_but_keeps_recent_children_and_cross_profile(tmp_path):
    from contextlib import closing
    import sqlite3
    import hermes_family as family
    import hermes_family_storage as storage
    from tests.test_hermes_family import NOW, fixture_db, session

    family.invalidate_profile_cache()
    default_db = tmp_path / "default" / "state.db"
    iris_db = tmp_path / "iris" / "state.db"
    default_db.parent.mkdir()
    iris_db.parent.mkdir()
    cutoff = NOW - 43200
    with closing(fixture_db(default_db)) as db, db:
        session(db, "root")
        session(db, "dead-leaf", ended=cutoff - 5000)
        launch(db, "dead-leaf", kind="lane", cause="success", finished=cutoff - 5000)
        session(db, "old-mid", ended=cutoff - 5000)
        launch(db, "old-mid", kind="lane", cause="success", finished=cutoff - 5000)
        session(db, "recent-grandchild", ended=NOW - 10)
        launch(db, "recent-grandchild", kind="lane", launcher="old-mid", cause="success", finished=NOW - 10)
        session(db, "old-xprof-parent", ended=cutoff - 5000)
        launch(db, "old-xprof-parent", kind="lane", cause="success", finished=cutoff - 5000)
    with closing(fixture_db(iris_db)) as db, db:
        session(db, "iris-child", ended=NOW - 5)
        launch(db, "iris-child", profile="iris", launcher_profile="default",
               launcher="old-xprof-parent", kind="lane", cause="success", finished=NOW - 5)
    try:
        profiles, failed = storage.read_graph(
            {"default": default_db, "iris": iris_db},
            family.read_profile,
            root=("default", "root"),
            since=cutoff,
        )
        assert failed == []
        # Dead leaf was pruned from default metadata; ancestor of recent grandchild & cross-profile parent survived.
        assert "dead-leaf" not in profiles["default"].sessions
        assert "recent-grandchild" in profiles["default"].sessions
        assert "old-xprof-parent" in profiles["default"].sessions
        assert "iris-child" in profiles["iris"].sessions
        result = family.Family(profiles, now=NOW).session_family("default", "root", since=cutoff)
        sids = {n["session_id"] for n in result["nodes"]}
        assert sids == {"recent-grandchild", "iris-child"}
    finally:
        family.invalidate_profile_cache()
