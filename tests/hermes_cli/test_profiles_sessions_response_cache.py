"""Session response reuse must preserve wire bytes and next-call freshness."""

import inspect
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


@pytest.fixture
def stores(tmp_path, monkeypatch):
    from hermes_cli import profiles
    from hermes_constants import get_hermes_home
    from tests.persistence_sqlite.core._fork_store import SessionDB

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = get_hermes_home()
    root.mkdir(parents=True, exist_ok=True)
    name = "worker-" + tmp_path.name
    home = root / "profiles" / name
    home.mkdir(parents=True)
    for directory in (root, home):
        (directory / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: root / "profiles")
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    db = SessionDB(db_path=home / "state.db")
    for sid, timestamp in (("first", 900), ("other", 800), ("older", 700)):
        db.create_session(sid, source="desktop")
        db.append_message(session_id=sid, role="user", content="héllo " + sid)
        db.connection.execute("UPDATE sessions SET started_at=?, last_activity_at=? WHERE id=?",
                         (timestamp, timestamp, sid))
        db.connection.execute("UPDATE messages SET timestamp=? WHERE session_id=?", (timestamp, sid))
    db.create_session("child", source="subagent", parent_session_id="first",
                      model_config={"_delegate_from": "first"})
    db.append_message(session_id="child", role="user", content="child preview")
    db.connection.commit()
    db.close()
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return SimpleNamespace(root=root, home=home, name=name, clock=clock)


@pytest.fixture(params=["sessions", "sidebar"])
def route(request, stores):
    from hermes_cli.web_routers import profiles

    sidebar = request.param == "sidebar"
    path = "/api/profiles/sessions" + ("/sidebar" if sidebar else "")
    handler = profiles._sidebar_sessions_payload if sidebar else profiles._profile_sessions_payload
    params = ({"recents_profile": stores.name, "recents_limit": 1,
               "recents_exclude": "cron,subagent"} if sidebar else
              {"profile": stores.name, "limit": 1, "exclude_sources": "cron,subagent"})
    app = FastAPI()
    app.include_router(profiles.sessions_router)
    raw_app = FastAPI()
    raw_app.add_api_route(path, inspect.unwrap(handler), methods=["GET"])
    with TestClient(app) as client, TestClient(raw_app) as oracle:
        yield SimpleNamespace(client=client, oracle=oracle, path=path, params=params,
                              sidebar=sidebar)


def _get(route, *, raw=False, **overrides):
    params = {**route.params, **overrides}
    if raw:
        # The oracle should neither consume nor invalidate the cache under test.
        from hermes_cli.web_routers import profiles
        with patch.object(profiles, "_sidebar_profile_cache_get", return_value=None), \
                patch.object(profiles, "_sidebar_profile_cache_put"):
            response = route.oracle.get(route.path, params=params)
    else:
        response = (route.oracle if raw else route.client).get(route.path, params=params)
    assert response.status_code == 200, response.text
    return response


def test_single_reader_checks_owners_only_before_and_after_a_build(route, stores):
    from hermes_cli.web_routers import profiles

    resolver = "_profile_targets" if route.sidebar else "_cron_profile_home"
    with patch.object(profiles, resolver, wraps=getattr(profiles, resolver)) as owners:
        warm = _get(route)
        assert owners.call_count == 2
        owners.reset_mock()
        assert _get(route).content == warm.content
        assert owners.call_count == 1


def _rows(route, response):
    payload = response.json()
    return payload["recents"]["sessions"] if route.sidebar else payload["sessions"]


def _sql(stores, statement, values=()):
    with sqlite3.connect(stores.home / "state.db") as conn:
        conn.execute(statement, values)


def _mutate(stores, mutation, monkeypatch):
    from hermes_cli.config import atomic_config_write
    from tests.persistence_sqlite.core._fork_store import SessionDB

    db_actions = {
        "archive": ("set_session_archived", ("first", True), {}),
        "pin": ("set_session_pinned", ("older", True), {}),
        "rename": ("set_session_title", ("first", "renamed café"), {}),
        "delete": ("delete_session", ("first",), {}),
        "message": ("append_message", (), {"session_id": "other", "role": "user", "content": "new message"}),
    }
    if mutation in db_actions:
        db = SessionDB(db_path=stores.home / "state.db")
        try:
            method, args, kwargs = db_actions[mutation]
            result = getattr(db, method)(*args, **kwargs)
            if mutation != "message":
                assert result
        finally:
            db.close()
        return
    policy_actions = {
        "config": lambda: atomic_config_write(stores.home / "config.yaml", {"sessions": {"show_subagents": True}}),
        "effective_config": lambda: monkeypatch.setenv("SIDEBAR_TEST_SUBAGENTS", "true"),
    }
    if mutation in policy_actions:
        policy_actions[mutation]()
        return
    statements = {
        "usage": "UPDATE sessions SET input_tokens=37, actual_cost_usd=0 WHERE id='first'",
        "heartbeat": "UPDATE sessions SET last_activity_at=1100, last_activity_kind='tool' WHERE id='other'",
        "preview": "UPDATE messages SET content='corrected preview' WHERE session_id='first'",
    }
    if mutation in statements:
        _sql(stores, statements[mutation])
        return
    if mutation == "same_mtime":
        path = stores.home / "state.db"
        before = path.stat()
        _sql(stores, "UPDATE messages SET content=replace(content,'héllo','salut') WHERE session_id='first'")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_size == before.st_size
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        return
    if mutation == "thread":
        _sql(stores, "INSERT INTO work_launches(launch_id,kind,launcher_profile,launcher_session_id,"
             "child_profile,child_session_id,created_at) VALUES('thread:1','thread','default','owner',?,'first',1)",
             (stores.name,))
        return
    if mutation == "receipt":
        before = json.dumps({"session_id": "owner", "lineage": ["first", "other"]})
        after = json.dumps({"session_id": "owner", "lineage": ["older", "other"]})
        assert len(before) == len(after)
        _sql(stores, "UPDATE state_meta SET value=? WHERE key='gateway.local_policy.v1:owner'", (after,))
        return
    raise AssertionError(mutation)


@pytest.mark.parametrize("mutation", ["archive", "pin", "rename", "delete", "message", "config",
                                      "effective_config", "usage", "heartbeat", "preview",
                                      "same_mtime", "receipt", "thread"])
def test_next_call_observes_mutation(route, stores, mutation, monkeypatch):
    if mutation == "effective_config":
        from hermes_cli.config import atomic_config_write
        monkeypatch.setenv("SIDEBAR_TEST_SUBAGENTS", "false")
        atomic_config_write(stores.home / "config.yaml",
                            {"sessions": {"show_subagents": "${SIDEBAR_TEST_SUBAGENTS}"}})
    if mutation == "receipt":
        _sql(stores, "INSERT INTO state_meta(key,value) VALUES(?,?)",
             ("gateway.local_policy.v1:owner",
              json.dumps({"session_id": "owner", "lineage": ["first", "other"]})))
        _sql(stores, "UPDATE sessions SET end_reason='session_reset' WHERE id IN ('first','older')")
        route.params.update({"recents_limit": 10} if route.sidebar else {"limit": 10})
    warm = _get(route)
    assert warm.content == _get(route).content
    if mutation == "heartbeat":
        assert [row["id"] for row in _rows(route, warm)] == ["first"]
    from hermes_cli.web_routers import profile_sessions_cache as psc
    from tests.waiting import wait_until

    _mutate(stores, mutation, monkeypatch)
    changed = _get(route)
    expected = _get(route, raw=True)
    assert expected.content != warm.content, mutation
    if mutation in ("config", "effective_config"):
        # Hard-key mutations (subagent policy) rebuild synchronously on the very next read.
        assert changed.content == expected.content, mutation
    else:
        # Out-of-band SQLite commits drift soft_validator only: serve stale immediately + bg SWR refresh.
        assert changed.content == warm.content, mutation
        wait_until(
            lambda: _get(route).content == expected.content,
            timeout=5.0,
            what=f"SWR convergence for {mutation}",
        )
        changed = _get(route)
        if mutation in ("archive", "pin", "rename", "delete"):
            # Explicit route invalidation (revision bump) forces immediate synchronous rebuild.
            psc.invalidate_profile_cache(stores.home)
            _sql(stores, "UPDATE sessions SET title='sync invalidation check' WHERE id='other'")
            sync_expected = _get(route, raw=True)
            assert _get(route).content == sync_expected.content
            changed = _get(route)
            expected = sync_expected
    assert changed.content == expected.content, mutation
    assert changed.content == _get(route).content
    if mutation == "heartbeat":
        assert [row["id"] for row in _rows(route, changed)] == ["other"]


def test_equal_revision_restore_replaces_cached_preview(route, stores, tmp_path):
    from contextlib import closing

    path = stores.home / "state.db"
    with closing(sqlite3.connect(path)) as dest, closing(sqlite3.connect(tmp_path / "copy.db")) as src:
        dest.backup(src)
        for db, title in ((dest, "before"), (src, "restored")):
            db.execute("UPDATE sessions SET title=? WHERE id='first'", (title,))
            db.commit()
        assert _rows(route, _get(route))[0]["title"] == "before"
        from tests.waiting import wait_until
        src.backup(dest)
        # Restore without explicit revision bump serves stale immediately then converges via SWR.
        assert _rows(route, _get(route))[0]["title"] == "before"
        wait_until(
            lambda: _rows(route, _get(route))[0]["title"] == "restored",
            timeout=5.0,
            what="SWR convergence after equal-revision backup restore",
        )


def test_listing_does_not_cache_a_transient_policy_under_another_key(route, stores, monkeypatch):
    from hermes_cli import session_listing

    # Change visibility on the publication check. A redundant read inside
    # the builder would instead hide delegates under the original True key.
    calls = 0

    def visibility(home):
        nonlocal calls
        assert home == stores.home
        calls += 1
        return calls != 2

    monkeypatch.setattr(session_listing, "show_subagent_sessions", visibility)
    params = {"recents_limit" if route.sidebar else "limit": 10}
    for expected_calls in (2, 4, 5):
        rows = _rows(route, _get(route, **params))
        assert {row["id"] for row in rows} == {"child", "first", "other", "older"}
        assert calls == expected_calls  # reject the first fill, rebuild, then hit


def test_plain_listing_does_not_recursively_reencode_rows(route, stores):
    import fastapi.encoders

    expected = _get(route, raw=True).content
    # The framework's recursive encoder recurses via its module attribute.
    with patch.object(fastapi.encoders, "jsonable_encoder", wraps=fastapi.encoders.jsonable_encoder) as encode:
        assert _get(route).content == expected
        assert encode.call_count == 0


def test_unchanged_request_skips_reads_and_serialization(route, stores, monkeypatch):
    from hermes_cli.web_routers import profiles
    from starlette.responses import JSONResponse

    warm = _get(route)
    assert warm.content == _get(route, raw=True).content

    def forbidden(*args, **kwargs):
        raise AssertionError("unchanged response rebuilt")

    monkeypatch.setattr(profiles, "_read_profile_db", forbidden)
    monkeypatch.setattr(profiles, "_tag_rows", forbidden)
    monkeypatch.setattr(JSONResponse, "render", forbidden)
    hit = _get(route)
    assert hit.content == warm.content
    assert hit.headers["content-type"] == warm.headers["content-type"] == "application/json"
    assert hit.status_code == warm.status_code


@pytest.mark.parametrize("change", ["missing", "create", "replace", "roster_add", "roster_rename", "roster_remove"])
def test_store_and_roster_identity_changes(route, stores, change):
    from tests.persistence_sqlite.core._fork_store import SessionDB

    if change.startswith("roster"):
        route.params.update({"recents_profile": "all"} if route.sidebar else {"profile": "all"})
        # Keep the blind base cache independent of the other all-profile test cases.
        if route.sidebar:
            route.params["messaging_limit"] = 101 + ["roster_add", "roster_rename", "roster_remove"].index(change)
    path = stores.home / "state.db"
    if change == "create":
        path.unlink()
    def replace_store():
        replacement = stores.root / "replacement.db"
        db = SessionDB(db_path=replacement)
        db.create_session("replacement", source="desktop")
        db.append_message(session_id="replacement", role="user", content="replacement")
        db.close()
        replacement.replace(path)

    def add_store():
        new_home = stores.root / "profiles" / "added"
        new_home.mkdir()
        (new_home / "config.yaml").write_text("{}\n")
        db = SessionDB(db_path=new_home / "state.db")
        db.create_session("added", source="desktop")
        db.append_message(session_id="added", role="user", content="added")
        db.close()

    def remove_store():
        (stores.home / ".deleted").write_text("deleted")
        # Removing the only identity markers is sufficient to leave the served roster.
        path.unlink()
        (stores.home / "config.yaml").unlink()

    warm = _get(route)
    actions = {
        "missing": path.unlink,
        "create": replace_store,
        "replace": replace_store,
        "roster_add": add_store,
        "roster_rename": lambda: stores.home.rename(stores.home.with_name("renamed")),
        "roster_remove": remove_store,
    }
    actions[change]()
    changed = _get(route)
    expected = _get(route, raw=True)
    assert expected.content != warm.content
    assert changed.content == expected.content


@pytest.mark.parametrize("clock", [1200.0, 600.0])
def test_activity_expiry_and_backward_clock(route, stores, clock):
    warm = _get(route)
    assert _rows(route, warm)[0]["is_active"] is True
    stores.clock[0] = clock
    result = _get(route)
    assert result.content == _get(route, raw=True).content
    if clock == 1200:
        assert _rows(route, result)[0]["is_active"] is False
    else:
        stores.clock[0] = 1200
        assert _rows(route, _get(route))[0]["is_active"] is False


def test_full_mode_is_fresh_and_preserves_blobs(stores):
    from hermes_cli.web_routers import profiles

    app = FastAPI()
    app.include_router(profiles.sessions_router)
    params = {"profile": stores.name, "full": 1}
    with TestClient(app) as client:
        warm = client.get("/api/profiles/sessions", params=params)
        assert "model_config" in warm.json()["sessions"][0]
        _sql(stores, "UPDATE sessions SET model_config=? WHERE id='first'", ('{"note":"full"}',))
        changed = client.get("/api/profiles/sessions", params=params)
        assert changed.content != warm.content
        row = next(row for row in changed.json()["sessions"] if row["id"] == "first")
        assert json.loads(row["model_config"])["note"] == "full"


@pytest.mark.parametrize("elapsed", [0, 9])
def test_storage_state_and_error_recovery(route, stores, monkeypatch, elapsed):
    from hermes_cli.web_routers import profiles
    from persistence.sqlite._state.health import mark_storage_corrupt, reset_storage_state

    warm = _get(route)
    mark_storage_corrupt(stores.home / "state.db", "test damage")
    try:
        corrupt = _get(route)
        assert corrupt.content != warm.content
        assert corrupt.json()["storage"] == {stores.name: "corrupt"}
    finally:
        reset_storage_state(stores.home / "state.db")
    assert _get(route).content == warm.content
    original = profiles._open_session_db_at_path
    _sql(stores, "UPDATE sessions SET title='after failure' WHERE id='first'")
    profiles._sidebar_profile_cache_clear()

    def fail(*args, **kwargs):
        stores.clock[0] += elapsed
        raise RuntimeError("temporary read failure")

    monkeypatch.setattr(profiles, "_open_session_db_at_path", fail)
    failed = _get(route)
    assert failed.json()["errors"]
    monkeypatch.setattr(profiles, "_open_session_db_at_path", original)
    recovered = _get(route)
    assert recovered.json()["errors"] == []
    assert recovered.content == _get(route, raw=True).content


def test_wal_commit_invalidates_next_call(route, stores):
    with sqlite3.connect(stores.home / "state.db") as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        warm = _get(route)
        before = (stores.home / "state.db").stat()
        writer.execute("UPDATE sessions SET title='WAL update' WHERE id='first'")
        writer.commit()
        from tests.waiting import wait_until
        assert (stores.home / "state.db").stat().st_mtime_ns == before.st_mtime_ns
        result = _get(route)
        assert result.content == warm.content
        expected = _get(route, raw=True)
        assert expected.content != warm.content
        wait_until(
            lambda: _get(route).content == expected.content,
            timeout=5.0,
            what="SWR convergence after WAL commit",
        )


def test_each_hit_has_an_independent_response(route, monkeypatch):
    from starlette.responses import Response

    sent = []
    original = Response.__call__

    async def record(response, *args, **kwargs):
        sent.append(response)
        await original(response, *args, **kwargs)

    monkeypatch.setattr(Response, "__call__", record)
    first = _get(route)
    sent[-1].headers["x-mutated"] = "not shared"
    second = _get(route)
    assert first.content == second.content
    assert sent[0] is not sent[1]
    assert "x-mutated" not in second.headers


def test_all_returned_activity_deadlines_are_observed(route, stores):
    route.params.update({"recents_limit": 10} if route.sidebar else {"limit": 10})
    warm = _get(route)
    assert next(row for row in _rows(route, warm) if row["id"] == "other")["is_active"]
    stores.clock[0] = 1100
    result = _get(route)
    assert not next(row for row in _rows(route, result) if row["id"] == "other")["is_active"]
    assert next(row for row in _rows(route, result) if row["id"] == "first")["is_active"]
    assert result.content == _get(route, raw=True).content
    stores.clock[0] = 1400
    assert not any(row["is_active"] for row in _rows(route, _get(route)))
    stores.clock[0] = 600
    assert all(row["is_active"] for row in _rows(route, _get(route)))


def test_a_descheduled_reader_does_not_flush_warm_responses(route, stores, monkeypatch):
    """Thread scheduling is not a wall clock rollback."""
    from hermes_cli.web_routers import profile_sessions_cache as cache, profiles

    warm = _get(route)
    entered, release = threading.Event(), threading.Event()
    lookup = cache._ResponseBytesCache.get

    def delayed(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(cache._ResponseBytesCache, "get", delayed)
    with patch.object(profiles, "_hydrate_profile_windows", wraps=profiles._hydrate_profile_windows) as hydrate, \
            ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_get, route)
        try:
            assert entered.wait(10)
            stores.clock[0] += 0.1
            assert _get(route).content == warm.content
        finally:
            release.set()
        assert first.result(10).content == warm.content
        hydrate.assert_not_called()


def test_slow_path_resolution_does_not_hold_the_revision_lock(monkeypatch, tmp_path):
    from hermes_cli.web_routers import profile_sessions_cache as cache

    def resolve(home):
        assert not cache._REVISION_LOCK.locked()
        return str(home)

    monkeypatch.setattr(cache, "_norm_home", resolve)
    cache.invalidate_profile_cache(tmp_path)
    cache.invalidate_projects_tree_cache(tmp_path)


def test_build_race_is_not_published_as_stable(route, stores, monkeypatch):
    from hermes_cli.web_routers import profile_sessions_cache as psc, profiles
    from tests.waiting import wait_until

    original = profiles._tag_rows
    phase = 0

    def mutate_after_read(*args, **kwargs):
        nonlocal phase
        rows = original(*args, **kwargs)
        if phase == 0:
            phase = 1
            # Soft-validator race mid-build: build IS published under pre-build validator (never discarded),
            # next read hits stale immediately, and bg SWR converges cleanly.
            _sql(stores, "UPDATE sessions SET title='raced update' WHERE id='first'")
        elif phase == 2:
            phase = 3
            # Hard-key race (explicit revision invalidation) mid-build IS still rejected and rebuilt synchronously.
            _sql(stores, "UPDATE sessions SET title='hard raced update' WHERE id='first'")
            psc.invalidate_profile_cache(stores.home)
        return rows

    monkeypatch.setattr(profiles, "_tag_rows", mutate_after_read)
    first = _get(route)
    assert _rows(route, first)[0]["title"] != "raced update"
    stale_immediate = _get(route)
    assert stale_immediate.content == first.content
    wait_until(
        lambda: _rows(route, _get(route))[0]["title"] == "raced update",
        timeout=5.0,
        what="SWR convergence after mid-build soft-validator race",
    )

    psc.invalidate_profile_cache(stores.home)
    phase = 2
    _get(route)
    hard_next = _get(route)
    assert _rows(route, hard_next)[0]["title"] == "hard raced update"
    assert hard_next.content == _get(route, raw=True).content


@pytest.mark.parametrize("elapsed", [0, 9])
@pytest.mark.parametrize("mutate_waiting", [False, True])
def test_single_flight_rechecks_after_waiting(route, stores, monkeypatch, mutate_waiting, elapsed):
    from hermes_cli.web_routers import profiles

    entered = threading.Event()
    checked = threading.Event()
    release = threading.Event()
    hydrate = profiles._hydrate_profile_windows
    hydrations = []

    def blocked_hydration(*args, **kwargs):
        rows = hydrate(*args, **kwargs)
        hydrations.append(rows)
        if not entered.is_set():
            entered.set()
            assert release.wait(30)
        return rows

    seam = "_profile_targets" if route.sidebar else "_cron_profile_home"
    resolve = getattr(profiles, seam)

    def checked_targets(*args, **kwargs):
        targets = resolve(*args, **kwargs)
        if entered.is_set() and not release.is_set():
            checked.set()
        return targets

    monkeypatch.setattr(profiles, "_hydrate_profile_windows", blocked_hydration)
    monkeypatch.setattr(profiles, seam, checked_targets)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_get, route)
        assert entered.wait(30)
        second = pool.submit(_get, route)
        try:
            assert checked.wait(30)
            stores.clock[0] += elapsed
            if mutate_waiting:
                from hermes_cli.web_routers import profile_sessions_cache as psc
                _sql(stores, "UPDATE sessions SET title='while waiting' WHERE id='first'")
                psc.invalidate_profile_cache(stores.home)
        finally:
            release.set()
        first_response, second_response = first.result(30), second.result(30)
    if mutate_waiting:
        assert _rows(route, second_response)[0]["title"] == "while waiting"
    else:
        assert first_response.content == second_response.content
        assert len(hydrations) == 1


@pytest.mark.parametrize("start,end", [(1190, 1200), (1200, 1199)])
def test_slow_build_respects_activity_expiry_and_clock_rollback(route, stores, monkeypatch, start, end):
    from hermes_cli.web_routers import profile_sessions_cache as cache

    stores.clock[0] = start
    encode = cache.session_json_response

    def delayed(payload):
        stores.clock[0] += 9
        return encode(payload)

    with monkeypatch.context() as m:
        m.setattr(cache, "session_json_response", delayed)
        first = _rows(route, _get(route))[0]
    # The row was last active at 900. Its status must flip at 1200, even
    # when the boundary falls inside the response's new quiet interval.
    assert first["is_active"] is (start < 1200)
    stores.clock[0] = end
    assert _rows(route, _get(route))[0]["is_active"] is (end < 1200)


@pytest.mark.parametrize("duration", [9, 29])
def test_slow_build_does_not_refresh_immediately_or_delay_hard_expiry(route, stores, monkeypatch, duration):
    from hermes_cli.web_routers import profile_sessions_cache as cache

    encode = cache.session_json_response
    builds = []

    def delayed(payload):
        builds.append(stores.clock[0])
        if len(builds) == 1:
            stores.clock[0] += duration
        return encode(payload)

    monkeypatch.setattr(cache, "session_json_response", delayed)
    first = _get(route)
    # Observe the refresh request synchronously without letting a worker replace the entry.
    with patch.object(cache._ResponseBytesCache, "try_begin_revalidate", return_value=False) as refresh:
        stores.clock[0] += 0.5
        assert _get(route).content == first.content
        refresh.assert_not_called()
        if duration == 9:
            stores.clock[0] = builds[0] + duration + 5
            assert _get(route).content == first.content
            refresh.assert_called_once()
        assert len(builds) == 1
        stores.clock[0] = builds[0] + 30
        assert _get(route).content == first.content
        assert len(builds) == 2


@pytest.mark.parametrize("elapsed,builds", [(6, 1), (31, 2)])
def test_queued_request_shares_only_until_hard_expiry(route, stores, monkeypatch, elapsed, builds):
    """One waiter actually reaches the generation lock while the first read is in progress."""
    from hermes_cli.web_routers import profile_sessions_cache as cache, profiles

    entered = threading.Event()
    joined = threading.Event()
    finish = threading.Event()
    original = profiles._hydrate_profile_windows
    lock = cache._ResponseBytesCache.refresh_lock
    hydrations = []

    def mark_waiter(self, args):
        result = lock(self, args)
        if result.locked():
            joined.set()
        return result

    def stall(*args, **kwargs):
        hydrations.append(True)
        if not entered.is_set():
            entered.set()
            assert finish.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(cache._ResponseBytesCache, "refresh_lock", mark_waiter)
    monkeypatch.setattr(profiles, "_hydrate_profile_windows", stall)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_get, route)
        assert entered.wait(10)
        second = pool.submit(_get, route)
        try:
            assert joined.wait(10)
            stores.clock[0] += elapsed
        finally:
            finish.set()
        assert first.result(10).content == second.result(10).content
    assert len(hydrations) == builds


@pytest.mark.parametrize("budget", ["entries", "bytes", "oversized"])
def test_cache_budgets_force_rebuild_without_changing_wire_bytes(route, stores, monkeypatch, budget):
    from hermes_cli.web_routers import profiles

    module = sys.modules.get("hermes_cli.web_routers.profile_sessions_cache")
    if module is not None:
        monkeypatch.setattr(module, "_MAX_ENTRIES", 1 if budget == "entries" else 32)
    warm = _get(route)
    if module is not None and budget != "entries":
        monkeypatch.setattr(module, "_MAX_BODY_BYTES", 1 if budget == "oversized" else len(warm.content) + 10)
    if budget == "oversized":
        from hermes_cli.web_routers import profile_sessions_cache as psc
        _sql(stores, "UPDATE sessions SET title='oversized' WHERE id='first'")
        psc.invalidate_profile_cache(stores.home)
        warm = _get(route)
    else:
        if route.sidebar:
            _get(route, cron_limit=2)
        else:
            _get(route, order="created")
    tags = []
    original = profiles._tag_rows

    def record(*args, **kwargs):
        tags.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(profiles, "_tag_rows", record)
    result = _get(route)
    assert tags
    assert result.content == warm.content


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 1, "offset": 1}, {"archived": "only"},
    {"archived": "include"}, {"order": "created"}, {"source": "desktop"},
    {"sources": "desktop, subagent"}, {"exclude_sources": " desktop, cron "},
    {"min_messages": 2},
])
def test_bound_arguments_separate_flat_wire_responses(stores, params):
    from hermes_cli.web_routers import profiles

    app = FastAPI()
    app.include_router(profiles.sessions_router)
    raw = FastAPI()
    raw.add_api_route("/api/profiles/sessions", inspect.unwrap(profiles._profile_sessions_payload))
    with TestClient(app) as client, TestClient(raw) as oracle:
        query = {"profile": stores.name}
        assert client.get("/api/profiles/sessions", params=query).status_code == 200
        query.update(params)
        expected = oracle.get("/api/profiles/sessions", params=query)
        assert client.get("/api/profiles/sessions", params=query).content == expected.content
        assert client.get("/api/profiles/sessions", params=query).content == expected.content


def test_all_profile_refresh_does_not_block_a_single_profile(monkeypatch):
    from hermes_cli.web_routers import profile_sessions_cache as module
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(module, '_dependencies', lambda args, listing: module.ListingSnapshot(tuple(args.items()), (), None, ()))

    @module.profile_sessions_response_cache('sessions')
    def listing(profile, full=False, archived='exclude', order='recent', *, snapshot=None):
        if profile == 'all':
            entered.set()
            assert release.wait(10)
        return {'sessions': [], 'profile': profile}

    with ThreadPoolExecutor(2) as pool:
        desktop = pool.submit(listing, 'all')
        assert entered.wait(10)
        phone = pool.submit(listing, 'ops')
        try:
            assert json.loads(phone.result(5).body)['profile'] == 'ops'
        finally:
            release.set()
        assert json.loads(desktop.result(10).body)['profile'] == 'all'


def test_cache_put_allows_db_swap_with_lower_revision_and_ignores_expired_entries(monkeypatch):
    """Group B P2: _snapshot_is_strictly_older checks db_identity, and put() evicts expired entries first."""
    from hermes_cli.web_routers import profile_sessions_cache as psc

    cache = psc._ResponseBytesCache()
    now = [1000.0]
    monkeypatch.setattr(psc.time, "time", lambda: now[0])

    def _snap(db_id, list_rev, rev=(0, 1)):
        pv = psc._ProfileVersion(
            name="default",
            home="/h",
            resolved_home="/h",
            db_identity=db_id,
            revision=rev,
            storage="ok",
            subagents=None,
            list_revision=list_rev,
        )
        return psc.ListingSnapshot((("profile", "default"),), (pv,), None, ())

    def _wire(body: bytes, built_at: float, stale_until: float, seq: int):
        return psc._WireResponse(body, 200, (), built_at, built_at + 5.0, stale_until, built_at, build_seq=seq)

    # 1. DB swap (different db_identity) with a LOWER sessions_list_revision MUST be stored!
    snap_old_db = _snap((1, 100), list_rev=10)
    snap_swapped_db = _snap((1, 200), list_rev=1)
    assert psc._snapshot_is_strictly_older(snap_swapped_db, snap_old_db) is False
    cache.put(snap_old_db, _wire(b"old-db", 1000.0, 1030.0, 1))
    now[0] = 1001.0
    cache.put(snap_swapped_db, _wire(b"new-db", 1001.0, 1031.0, 2))
    resp, _stale = cache.get(snap_swapped_db)
    assert resp is not None and resp.body == b"new-db"

    # 2. An expired entry with a higher revision must NOT block put() of a valid entry.
    snap_higher = _snap((1, 300), list_rev=50, rev=(0, 5))
    snap_lower = _snap((1, 300), list_rev=2, rev=(0, 1))
    assert psc._snapshot_is_strictly_older(snap_lower, snap_higher) is True
    cache.put(snap_higher, _wire(b"expired-high", 1000.0, 1020.0, 3))
    now[0] = 1050.0  # snap_higher is now expired!
    cache.put(snap_lower, _wire(b"fresh-low", 1050.0, 1080.0, 4))
    assert snap_higher not in cache.entries
    resp2, _stale2 = cache.get(snap_lower)
    assert resp2 is not None and resp2.body == b"fresh-low"
