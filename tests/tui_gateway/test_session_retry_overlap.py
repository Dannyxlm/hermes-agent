"""Overlapping first attempts and lost replies share a single legacy session child."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import server


_SEED = [{"role": "user", "content": "synthetic turn"}]
_CREATE = ("session.create", {"source": "desktop"})
_SEEDED = ("session.create", {"source": "desktop", "parent_session_id": "parent", "messages": _SEED})
_STORED = ("session.branch_stored", {"source": "desktop", "parent_session_id": "parent"})
_LIVE = ("session.branch", {"session_id": "live"})
_WHOLE = ("session.branch_whole", {"session_id": "live"})


@pytest.fixture
def store(tmp_path, monkeypatch):
    db = open_persistence(profile_scope(home=tmp_path), eager=True)
    seed_session(db, "parent", "desktop", title="Synthetic")
    seed_messages(db, "parent", *_SEED)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_idempotency_keys", {})
    parent = {"session_key": "parent", "source": "desktop", "history": list(_SEED),
              "history_lock": threading.Lock(), "cwd": str(tmp_path)}
    monkeypatch.setattr(server, "_sessions", {"live": parent})
    monkeypatch.setattr(server, "_session_default_route", lambda _: ("test-model", ""))
    for name in ("_schedule_agent_build", "_schedule_session_cap_enforcement", "_register_session_cwd",
                 "_enable_gateway_prompts", "_invalidate_gateway_caches"):
        monkeypatch.setattr(server, name, lambda *a, **kw: None)
    for name in ("_session_create_info", "_session_info", "_fallback_session_info"):
        monkeypatch.setattr(server, name, lambda *_: {})

    # Exercise real branch registration and persistence without starting any external services.
    monkeypatch.setattr(server, "_make_agent_in_context", lambda *a, **kw: SimpleNamespace(model="test-model"))
    for name in ("_wire_session_agent", "_start_session_services", "_emit", "_schedule_mcp_late_refresh"):
        monkeypatch.setattr(server, name, lambda *a, **kw: None)
    try:
        yield db
    finally:
        db.close()


def _frame(route, rid, key="same"):
    method, params = route
    return {"id": rid, "method": method, "params": {**params, "idempotency_key": key}}


def _call(route, rid, key="same"):
    reply = server.dispatch(_frame(route, rid, key), on_caller_thread=True)
    assert reply is not None
    assert reply["id"] == rid and "result" in reply, reply
    return reply["result"]


def _failure(route, rid):
    reply = server.dispatch(_frame(route, rid), on_caller_thread=True)
    assert reply is not None and reply["id"] == rid and "result" not in reply
    return reply["error"]


@pytest.mark.parametrize(("first", "retry", "pause"), [
    (_CREATE, _CREATE, "_new_session_key"),
    (_SEEDED, _SEEDED, "_new_session_key"),
    (_STORED, _SEEDED, "_new_session_key"),
    (_LIVE, _LIVE, "_new_session_key"),
    (_WHOLE, _LIVE, "_new_session_key"),
    (_STORED, _STORED, "_seed_branch_row"),
])
def test_concurrent_retry_waits_for_its_own_child_only(store, monkeypatch, tmp_path, first, retry, pause):
    entered, release, competing = threading.Event(), threading.Event(), threading.Event()
    target, retry_key = getattr(server, pause), vars(server)["_session_retry_key"]
    worker = tmp_path / "profiles" / "worker"
    worker.mkdir(parents=True)
    monkeypatch.setattr(server, "_profile_home", lambda profile: worker if profile == "worker" else None)

    def pause_first(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return target(*args, **kwargs)

    def observe(params, *args):
        key = retry_key(params, *args)
        if entered.is_set() and params.get("idempotency_key") == "same":
            competing.set()
        return key

    monkeypatch.setattr(server, pause, pause_first)
    monkeypatch.setattr(server, "_session_retry_key", observe)
    with ThreadPoolExecutor(max_workers=3) as pool:
        leader = pool.submit(_call, first, "a")
        try:
            assert entered.wait(5)
            follower = pool.submit(_call, retry, "b")
            assert competing.wait(5)
            # Hold parent identity constant. A different caller key or home must make progress.
            sibling = {} if first == _CREATE else {"parent_session_id": "parent"}
            pool.submit(_call, ("session.create", sibling), "other", "other").result(timeout=5)
            pool.submit(_call, ("session.create", {**sibling, "profile": "worker"}), "worker").result(timeout=5)
            assert server._sessions["live"]["history_lock"].acquire(blocking=False)
            server._sessions["live"]["history_lock"].release()
            assert not follower.done()
        finally:
            release.set()
        initial, repeated = leader.result(timeout=5), follower.result(timeout=5)
    for field in ("session_id", "stored_session_id"):
        assert initial[field] == repeated[field]
    assert len(server._sessions) == 4  # parent, one child, two independent drafts
    if first != _CREATE:
        assert store.sessions.get(initial["stored_session_id"]).parent_session_id == "parent"
    assert ("messages" in repeated) == (retry != _STORED)


def test_cancel_before_mint_allows_retry_without_a_phantom_child(store, monkeypatch):
    def cancel():
        raise asyncio.CancelledError

    with monkeypatch.context() as m:
        m.setattr(server, "_new_session_key", cancel)
        with pytest.raises(asyncio.CancelledError):
            _call(_STORED, "first")
    assert not server._idempotency_keys
    created = _call(_STORED, "retry")
    assert store.sessions.get(created["stored_session_id"]).parent_session_id == "parent"
    assert len(server._sessions) == 2


def test_unknown_outcome_after_seed_reuses_the_saved_child(store, monkeypatch):
    def lose_reply(*_):
        raise ConnectionError("reply lost")

    with monkeypatch.context() as m:
        m.setattr(server, "_session_create_info", lose_reply)
        with pytest.raises(ConnectionError):
            _call(_STORED, "first")
    sid, = set(server._sessions) - {"live"}
    key = server._sessions[sid]["session_key"]
    assert store.sessions.get(key).parent_session_id == "parent"
    retry = _call(_SEEDED, "retry")
    assert (retry["session_id"], retry["stored_session_id"]) == (sid, key)
    assert len(server._sessions) == 2


def test_disconnected_pool_writer_retries_the_committed_live_child(store):
    queued, lost = [], []
    transport = SimpleNamespace(closed=True, write=lambda reply: lost.append(reply) or False)
    assert server.dispatch(_frame(_LIVE, "lost"), transport, on_queued=queued.append) is None
    queued[0].result(timeout=5)
    result = _call(_WHOLE, "reconnect")
    assert result["messages_omitted"] and "messages" not in result
    assert result["session_id"] == lost[0]["result"]["session_id"]
    assert result["stored_session_id"] == lost[0]["result"]["stored_session_id"]
    assert store.sessions.get(result["stored_session_id"]).parent_session_id == "parent"
    assert len(server._sessions) == 2


@pytest.mark.parametrize("cancel", [False, True])
def test_committed_branch_cannot_be_reported_ready_or_copied_again_after_build_failure(
        store, monkeypatch, tmp_path, cancel):
    committed = []

    def fail_after_copy(_session, _sid, key, _history, _source):
        committed.append(key)
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("synthetic agent build failure")

    with monkeypatch.context() as m:
        m.setattr(server, "_build_branch_agent", fail_after_copy)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                _call(_LIVE, "first")
        else:
            error = _failure(_LIVE, "first")
            assert error["code"] == 5000
            assert error["data"]["stored_session_id"] == committed[0]

    saved, = committed
    assert store.sessions.get(saved).parent_session_id == "parent"
    for route in (_LIVE, _WHOLE, _STORED, _SEEDED):
        error = _failure(route, "retry")
        assert error["code"] == 5000
        assert error["data"] == {"stored_session_id": saved}
    assert list(server._sessions) == ["live"]
    # The receipt is per home and parent, even for the same client key.
    worker = tmp_path / "profiles" / "worker"
    worker.mkdir(parents=True)
    monkeypatch.setattr(server, "_profile_home", lambda name: worker if name == "worker" else None)
    sibling = _call(("session.create", {"profile": "worker", "parent_session_id": "parent"}), "sibling")
    assert sibling["stored_session_id"] != saved


def test_branch_failure_before_copy_is_retryable(store, monkeypatch):
    def fail_before_copy(*args, **kwargs):
        raise OSError("synthetic write error")

    with monkeypatch.context() as m:
        m.setattr(server, "_persist_branch", fail_before_copy)
        error = _failure(_LIVE, "first")
    assert error["code"] == 5008 and "data" not in error
    assert not server._idempotency_keys
    child = _call(_LIVE, "retry")
    assert store.sessions.get(child["stored_session_id"]).parent_session_id == "parent"


def test_startup_failure_cannot_leave_a_partial_runtime_for_resume(store, monkeypatch):
    stop, closed = threading.Event(), threading.Event()

    def fail_after_registration(_sid, _key, record):
        record["_notif_stop"] = stop
        raise RuntimeError("synthetic setup hook failure")

    monkeypatch.setattr(server, "_start_session_services", fail_after_registration)
    monkeypatch.setattr(server, "_make_agent_in_context", lambda *a, **kw: SimpleNamespace(close=closed.set))
    error = _failure(_LIVE, "failed")
    saved = error["data"]["stored_session_id"]
    assert store.sessions.get(saved).parent_session_id == "parent"
    assert list(server._sessions) == ["live"]
    assert closed.is_set() and stop.is_set()
    assert _failure(_STORED, "retry")["data"]["stored_session_id"] == saved


@pytest.mark.parametrize("preserve", ["replacement", "running", "lease"])
def test_failed_startup_cannot_drop_a_replacement_or_active_branch(monkeypatch, preserve):
    stop, closed = threading.Event(), threading.Event()
    agent = SimpleNamespace(close=closed.set)
    child = {"agent": object() if preserve == "replacement" else agent, "session_key": "saved",
             "running": preserve == "running", "active_session_lease": object() if preserve == "lease" else None,
             "_notif_stop": stop}
    monkeypatch.setattr(server, "_sessions", {"sid": child})
    vars(server)["_rollback_branch_registration"]("sid", "saved", agent)
    assert server._sessions["sid"] is child
    assert not stop.is_set() and not closed.is_set()
