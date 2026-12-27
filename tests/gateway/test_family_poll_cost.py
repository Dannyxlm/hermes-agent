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
        assert result["root"]["child_count"] == 3
    finally:
        family.invalidate_profile_cache()


def test_descendant_pruning_compression_and_multihop_cross_profile(tmp_path):
    """Explicit regression cases for P1-1a (compression chain), P1-1b (finished x-profile hop),
    P1-1c (3-profile keep_sids propagation), P2-2 (child_count), and P2-3 (locked sibling)."""
    from contextlib import closing
    import sqlite3
    import hermes_family as family
    import hermes_family_storage as storage
    from tests.test_hermes_family import NOW, fixture_db, session

    family.invalidate_profile_cache()
    default_db = tmp_path / "default" / "state.db"
    iris_db = tmp_path / "iris" / "state.db"
    kip_db = tmp_path / "kip" / "state.db"
    for p in (default_db, iris_db, kip_db):
        p.parent.mkdir()
    cutoff = NOW - 43200
    old = cutoff - 5000

    with closing(fixture_db(default_db)) as db, db:
        session(db, "root")
        # P1-1a: finished lane bound to s1 -> compressed to s2 -> live process (no parent_launch_id).
        session(db, "s1", source="cli", ended=old)
        db.execute("UPDATE sessions SET end_reason='compression' WHERE id='s1'")
        session(db, "s2", source="cli", parent="s1")
        launch(db, "s1", kind="lane", cause="success", finished=old)
        launch(db, "live-proc", kind="process", launcher="s2", backend="live-proc")
        # P1-1b: root -> a1 (default, old finished) -> b1 (iris, old finished) -> b2 (iris, live).
        session(db, "a1", ended=old)
        launch(db, "a1", kind="lane", cause="success", finished=old)
        # P2-2: 5 old finished dead leaves directly under root (child_count must keep counting them).
        for i in range(5):
            session(db, f"dead-{i}", ended=old)
            launch(db, f"dead-{i}", kind="lane", cause="success", finished=old)
    with closing(fixture_db(iris_db)) as db, db:
        session(db, "b1", ended=old)
        launch(db, "b1", profile="iris", launcher_profile="default", launcher="a1",
               kind="lane", cause="success", finished=old)
        session(db, "b2")
        launch(db, "b2", profile="iris", launcher_profile="iris", launcher="b1", kind="lane")
        # P1-1c: root -> ib1 (iris, old finished) -> c1 (kip, live).
        session(db, "ib1", ended=old)
        launch(db, "ib1", profile="iris", launcher_profile="default", launcher="root",
               kind="lane", cause="success", finished=old)
    with closing(fixture_db(kip_db)) as db, db:
        session(db, "c1")
        launch(db, "c1", profile="kip", launcher_profile="iris", launcher="ib1", kind="lane")

    paths = {"default": default_db, "iris": iris_db, "kip": kip_db}
    try:
        pruned_profiles, failed = storage.read_graph(
            paths, family.read_profile, root=("default", "root"), since=cutoff,
        )
        assert failed == []
        pruned = family.Family(pruned_profiles, now=NOW).session_family("default", "root", since=cutoff)
        unpruned_profiles, failed2 = storage.read_graph(
            paths,
            lambda p, path, **kw: family.read_profile(p, path, seeds=kw.get("seeds"), since=kw.get("since"), keep_sids=None),
            root=("default", "root"),
            since=cutoff,
        )
        assert failed2 == []
        unpruned = family.Family(unpruned_profiles, now=NOW).session_family("default", "root", since=cutoff)
        assert pruned == unpruned
        refs = {(n["profile"], n["session_id"] or n["backend_ref"]) for n in pruned["nodes"]}
        assert ("default", "live-proc") in refs
        assert ("iris", "b2") in refs
        assert ("kip", "c1") in refs
        # root has s1, a1, 5 dead leaves, and ib1 = 8 direct children (matches unpruned exactly).
        assert pruned["root"]["child_count"] == 8
        assert "dead-0" not in pruned_profiles["default"].sessions
    finally:
        family.invalidate_profile_cache()

    # P2-3: transient sibling failure while scanning cross-profile edges disables pruning cleanly.
    orig_edges = storage._cross_profile_edges

    def fail_once(path, own_profile):
        if own_profile == "kip":
            raise sqlite3.OperationalError("database is locked")
        return orig_edges(path, own_profile)

    old_edges_fn = storage._cross_profile_edges
    storage._cross_profile_edges = fail_once
    family.invalidate_profile_cache()
    try:
        fallback_profiles, failed = storage.read_graph(
            paths, family.read_profile, root=("default", "root"), since=cutoff,
        )
        assert failed == []
        # Pruning was skipped so even dead-0 stayed in the read snapshot and no live node was lost.
        assert "dead-0" in fallback_profiles["default"].sessions
        fallback = family.Family(fallback_profiles, now=NOW).session_family("default", "root", since=cutoff)
        assert fallback == unpruned
    finally:
        storage._cross_profile_edges = old_edges_fn
        family.invalidate_profile_cache()


def test_descendant_pruning_randomized_parity_including_child_count(tmp_path):
    """Fuzz 120 random 3-profile graphs with compression chains, parent_launch_id, and dead leaves;
    assert pruned output is byte-for-byte identical to unpruned including child_count."""
    import random
    import hermes_family as family
    import hermes_family_storage as storage
    from tests.test_hermes_family import NOW, fixture_db, session

    rng = random.Random(20261227)
    cutoff = NOW - 43200
    profs = ("default", "iris", "kip")
    causes = ("success", "error", "user_stop", "parent_stop", "owner_restart", None)

    for trial in range(120):
        family.invalidate_profile_cache()
        root_dir = tmp_path / f"g{trial}"
        paths = {}
        conns = {}
        for p in profs:
            d = root_dir / p
            d.mkdir(parents=True)
            paths[p] = d / "state.db"
            conns[p] = fixture_db(paths[p])
        try:
            session(conns["default"], "root")
            nodes = [("default", "root", None)]  # (profile, sid, launch_id)
            next_id = 0
            for _ in range(rng.randint(6, 16)):
                lprof, lsid, plid = rng.choice(nodes)
                cprof = rng.choice(profs) if rng.random() < 0.45 else lprof
                next_id += 1
                kind = rng.choice(("lane", "lane", "helper", "process"))
                cause = rng.choice(causes)
                if cause in ("success", "error", "user_stop", "parent_stop"):
                    finished = cutoff - rng.randint(100, 10000) if rng.random() < 0.7 else NOW - rng.randint(1, 1000)
                elif cause == "owner_restart":
                    finished = cutoff - rng.randint(100, 10000)
                else:
                    finished = None
                lid = f"thread:t{next_id}" if (kind == "lane" and rng.random() < 0.12) else f"l{next_id}"
                use_plid = plid if (plid and cprof == lprof and rng.random() < 0.4) else None
                if kind == "process":
                    launch(conns[cprof], lid, profile=cprof, launcher_profile=lprof, launcher=lsid,
                           kind="process", backend=f"p{next_id}",
                           cause=cause, finished=finished, parent_launch=use_plid)
                else:
                    csid = f"s{next_id}"
                    deleted = rng.random() < 0.08
                    if not deleted:
                        session(conns[cprof], csid, ended=finished)
                    conns[cprof].execute(
                        "INSERT INTO work_launches (launch_id,kind,launcher_profile,launcher_session_id,"
                        "parent_launch_id,child_profile,child_session_id,backend_ref,batch_id,batch_name,title,"
                        "created_at,finished_at,terminal_cause,next_run_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (lid, kind, lprof, lsid, use_plid, cprof, csid, None, None, None, lid,
                         NOW - 4000, finished, cause, None),
                    )
                    if not deleted:
                        tip = csid
                        if rng.random() < 0.25:
                            # Relaunch the same child_session_id with a second launch (including owner_restart vs finished).
                            next_id += 1
                            re_cause = rng.choice(causes)
                            re_fin = (cutoff - rng.randint(100, 10000) if rng.random() < 0.7 else NOW - rng.randint(1, 1000)) if re_cause in ("success", "error", "user_stop", "parent_stop") else (cutoff - rng.randint(100, 10000) if re_cause == "owner_restart" else None)
                            re_lid = f"l{next_id}"
                            conns[cprof].execute(
                                "INSERT INTO work_launches (launch_id,kind,launcher_profile,launcher_session_id,"
                                "parent_launch_id,child_profile,child_session_id,backend_ref,batch_id,batch_name,title,"
                                "created_at,finished_at,terminal_cause,next_run_at) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (re_lid, kind, lprof, lsid, use_plid, cprof, csid, None, None, None, re_lid,
                                 NOW - 3500, re_fin, re_cause, None),
                            )
                            nodes.append((cprof, csid, re_lid))
                        if rng.random() < 0.3:
                            conns[cprof].execute("UPDATE sessions SET end_reason='compression' WHERE id=?", (csid,))
                            tip = f"{csid}_c1"
                            session(conns[cprof], tip, source="cli", parent=csid, ended=finished)
                            nodes.append((cprof, tip, None))
                        nodes.append((cprof, csid, lid))
            for conn in conns.values():
                conn.commit()
        finally:
            for conn in conns.values():
                conn.close()

        pruned_p, f1 = storage.read_graph(paths, family.read_profile, root=("default", "root"), since=cutoff)
        unpruned_p, f2 = storage.read_graph(
            paths,
            lambda p, path, **kw: family.read_profile(p, path, seeds=kw.get("seeds"), since=kw.get("since"), keep_sids=None),
            root=("default", "root"),
            since=cutoff,
        )
        assert f1 == [] and f2 == []
        got = family.Family(pruned_p, now=NOW).session_family("default", "root", since=cutoff)
        exp = family.Family(unpruned_p, now=NOW).session_family("default", "root", since=cutoff)
        assert got == exp, f"mismatch on trial {trial}"
    family.invalidate_profile_cache()


def test_cached_family_graph_preserves_and_expires_merged_read_leases(tmp_path, monkeypatch):
    """P1-2: leases arriving only via merge_snapshot must neither stay stale nor vanish on cache hit."""
    import os
    import hermes_family as family
    import hermes_family_storage as storage
    from process_identity import holder_namespace_token
    from tests.persistence_sqlite.core._fork_store import SessionDB

    family.invalidate_profile_cache()
    default_db = tmp_path / "default" / "state.db"
    iris_db = tmp_path / "iris" / "state.db"
    default_db.parent.mkdir()
    iris_db.parent.mkdir()
    now = 1_700_000_000.0
    holder = f"pid={os.getpid()}{holder_namespace_token()}:merged-lease"
    with SessionDB(default_db) as db:
        db.create_session("root", "cli")
        db.create_session("mid", "cli")
        db.record_launch(launch_id="l-mid", kind="lane", launcher_profile="default",
                         launcher_session_id="root", child_profile="default")
        db.bind_launch("l-mid", child_session_id="mid")
    with SessionDB(iris_db) as db:
        db.create_session("iris-first", "cli")
        db.create_session("iris-merged", "cli")
        db.record_launch(launch_id="l-first", kind="lane", launcher_profile="default",
                         launcher_session_id="root", child_profile="iris")
        db.bind_launch("l-first", child_session_id="iris-first")
        db.record_launch(launch_id="l-merged", kind="lane", launcher_profile="default",
                         launcher_session_id="mid", child_profile="iris")
        db.bind_launch("l-merged", child_session_id="iris-merged")
        # Both initial read (iris-first) AND merged read (iris-merged) have leases with different expiries.
        db._write_sql("INSERT INTO session_turn_leases VALUES (?,?,?,?)", ("iris-first", holder, now, now + 10))
        db._write_sql("INSERT INTO session_turn_leases VALUES (?,?,?,?)", ("iris-merged", holder, now, now + 40))

    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    builds = []
    paths = {"default": default_db, "iris": iris_db}

    def run_cached():
        return family.cached_family_graph(
            ("session.family", "test", ("default", "root"), now - 100),
            ("v1",),
            cacheable=True,
            build=lambda: (builds.append(1) or storage.read_graph(
                paths, family.read_profile, root=("default", "root"), since=now - 100,
            )),
        )

    try:
        p1, _ = run_cached()
        assert p1["iris"].sessions["iris-first"]["turn_leased"] is True
        assert p1["iris"].sessions["iris-merged"]["turn_leased"] is True
        assert len(builds) == 1

        # Cache hit at now + 20: iris-first expired, iris-merged MUST stay True (not cleared!).
        clock[0] = now + 20
        p2, _ = run_cached()
        assert len(builds) == 1
        assert p2["iris"].sessions["iris-first"]["turn_leased"] is False
        assert p2["iris"].sessions["iris-merged"]["turn_leased"] is True

        # Cache hit at now + 45: iris-merged MUST expire to False (not stay stale!).
        clock[0] = now + 45
        p3, _ = run_cached()
        assert len(builds) == 1
        assert p3["iris"].sessions["iris-merged"]["turn_leased"] is False
    finally:
        family.invalidate_profile_cache()


@pytest.mark.asyncio
async def test_finished_process_does_not_authorize_unrelated_residents(reader, monkeypatch):
    """P2-4: finished helper/process launches must not trigger full resident authorization."""
    db, authority, connection = reader
    launch(db.connection, "done-proc", kind="process", backend="done-proc", cause="success", finished=time.time() - 5)
    db.connection.commit()
    for sid in ["root", *(f"cold-{i}" for i in range(60))]:
        authority.sessions[sid] = LiveSession(None, "history:" + sid)
    authority.runner._resident_agent_for = lambda route: None
    calls = []
    bindings = authority.persistence.bindings
    batch = type(bindings).history_bindings

    def spy_batch(self, ids):
        calls.append(set(ids))
        return batch(self, ids)

    monkeypatch.setattr(type(bindings), "history_bindings", spy_batch)
    authority._native_legacy_transports = {connection.actor.transport_id: connection.actor}
    try:
        res = await connection.dispatch({"id": 1, "method": "session.family",
                                         "params": {"profile": "default", "session_id": "root"}})
        assert "result" in res
        assert calls == [{"root"}]
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session.family", "family.overview"])
async def test_retiring_sibling_returns_unavailable_not_runtime_retired(reader, monkeypatch, method):
    """P2-1 & P2-5: a sibling retiring mid-read degrades to unavailable_profiles instead of failing the RPC."""
    import gateway.session_family as sf

    _db, _authority, connection = reader
    sibling_authority = SimpleNamespace(
        profile_id="/tmp/sibling-retiring",
        sessions={"sib-1": LiveSession(None, "history:sib-1")},
        retiring=False,
        retired=False,
        runner=SimpleNamespace(session_store=None),
    )
    sibling_conn = SimpleNamespace(authority=sibling_authority, actor=connection.actor)

    orig_conns = sf._connections

    def with_sibling(conn):
        allowed, unavailable = orig_conns(conn)
        allowed["iris"] = sibling_conn
        unavailable = [u for u in unavailable if u != "iris"]
        return allowed, unavailable

    orig_read_profiles = sf._read_profiles

    def retire_sibling_after_read(connections, *, root, since):
        profiles, failed = orig_read_profiles({"default": connections["default"]}, root=root, since=since)
        from hermes_family import Profile
        profiles["iris"] = Profile("iris", {"sib-1": {"id": "sib-1"}}, [])
        # Simulate sibling retiring between graph read and resident authorization.
        sibling_authority.retired = True
        return profiles, failed

    monkeypatch.setattr(sf, "_connections", with_sibling)
    monkeypatch.setattr(sf, "_read_profiles", retire_sibling_after_read)
    params = {"profile": "default", "session_id": "root"} if method == "session.family" else {}
    try:
        response = await connection.dispatch({"id": 1, "method": method, "params": params})
        assert "result" in response, response
        assert "iris" in response["result"]["unavailable_profiles"]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_non_operator_child_count_excludes_other_users_old_children(reader):
    """P2: non-operator callers must not count other principals' old finished children in child_count."""
    db, _authority, connection = reader
    old = time.time() - 86400
    subject = connection.actor.subject
    db.connection.execute("UPDATE sessions SET source='local', user_id=? WHERE id='root'", (subject,))
    db.create_session("mine-old", "local", user_id=subject)
    db.create_session("other-old", "local", user_id="someone-else")
    launch(db.connection, "mine-old", kind="lane", cause="success", finished=old)
    launch(db.connection, "other-old", kind="lane", cause="success", finished=old)
    db.connection.commit()
    connection.actor = SimpleNamespace(
        **{**connection.actor.__dict__, "capabilities": frozenset({"session:read"})}
    )
    try:
        response = await connection.dispatch({"id": 1, "method": "session.family",
                                              "params": {"profile": "default", "session_id": "root"}})
        assert "result" in response, response
        assert response["result"]["root"]["child_count"] == 1
    finally:
        await connection.close()
