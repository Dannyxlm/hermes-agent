"""A live resume races close, eviction and disconnect: it must attach atomically and never publish a closed runtime."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tui_gateway import server


class _Peer:
    """A minimal live client."""

    client = "desktop"
    _closed = False

    def write(self, _obj) -> bool:
        return True


class _DyingPeer(_Peer):
    """Reads as alive once, then closed: the socket drops between two liveness checks."""

    def __init__(self) -> None:
        self._reads = 0

    @property
    def _closed(self) -> bool:
        self._reads += 1
        return self._reads > 1


class _LockedViewers(dict):
    """A viewer map that refuses any access outside the transport lock."""

    def _check(self) -> None:
        assert server._session_transport_lock._is_owned(), "viewers touched without the transport lock"

    def pop(self, *args):
        self._check()
        return super().pop(*args)

    def __iter__(self):
        self._check()
        return super().__iter__()

    def items(self):
        self._check()
        return super().items()

    def __setitem__(self, key, value):
        self._check()
        super().__setitem__(key, value)


def _session(key: str, transport, **extra) -> dict:
    return {
        "session_key": key, "agent": None, "history": [{"role": "user", "content": f"hello from {key}"}],
        "display_history_prefix": [], "history_lock": threading.Lock(), "transport": transport,
        "created_at": time.time(), "last_active": time.time(), "running": False, "cols": 80,
        "profile_home": None, "cwd": "/tmp", **extra,
    }


def _ctx(key: str) -> SimpleNamespace:
    return SimpleNamespace(
        rid=f"r-{key}", target=key, cols=100, omit_messages=False, inline_images=True, defer_history=False,
        omit_info=True, profile=None, profile_home=None, resume_mode="cold", message_limit=None,
        messages=lambda history: [{"role": m["role"], "text": m["content"]} for m in history])


@pytest.fixture
def live(monkeypatch):
    """Register sessions; every orphan Timer armed by the test is cancelled afterwards."""
    monkeypatch.setattr(server, "_teardown_popped_session", lambda session, end_reason="": session is not None)
    monkeypatch.setattr(server, "_child_run_active", lambda *_: False)
    sids: list[str] = []

    def add(sid: str, transport=None, **extra) -> dict:
        session = _session(f"key-{sid}", transport or server._stdio_transport, **extra)
        monkeypatch.setitem(server._sessions, sid, session)
        sids.append(sid)
        return session

    yield add
    for sid in sids:
        server._cancel_ws_orphan_reap(sid)


def _close_by_rpc(sid: str) -> None:
    server._methods["session.close"]("close", {"session_id": sid})


def _evict(sid: str) -> None:
    server._close_session_by_id(sid, end_reason="idle_timeout")


def _reuse(sid: str, session: dict) -> dict:
    return server._resume_reuse_live(_ctx(session["session_key"]), sid, session)


def _unpersisted(sid: str, session: dict) -> dict:
    ctx = _ctx(session["session_key"])
    ctx.messages = lambda history: server._history_to_messages(history)
    return server._resume_live_unpersisted(ctx, sid, session)


def _activate(sid: str, _session_record: dict) -> dict:
    return server._methods["session.activate"]("activate", {"session_id": sid})


@pytest.mark.parametrize("remove", [_close_by_rpc, _evict])
@pytest.mark.parametrize("resume", [_reuse, _unpersisted, _activate])
def test_runtime_closed_during_a_slow_read_is_refused_while_others_resume(monkeypatch, live, remove, resume):
    slow, fast = live("slow"), live("fast")
    reading, release = threading.Event(), threading.Event()
    project = server._history_to_messages

    def held(history, **kwargs):
        if history and history[0]["content"].endswith("key-slow"):
            reading.set()
            assert release.wait(20)
        return project(history, **kwargs)

    monkeypatch.setattr(server, "_history_to_messages", held)
    out: dict = {}
    worker = threading.Thread(target=lambda: out.update(slow=resume("slow", slow)))
    worker.start()
    try:
        assert reading.wait(20)
        remove("slow")
        # The slow read is still held here, so finishing at all proves it blocks nobody.
        assert _reuse("fast", fast)["result"]["session_id"] == "fast"
    finally:
        release.set()
        worker.join(20)

    assert out["slow"]["error"] == {"code": 4007, "message": "session no longer live; retry resume"}


def test_a_runtime_that_changes_identity_during_the_read_is_refused(monkeypatch, live):
    session = live("rotating")
    project = server._history_to_messages

    def rotate(history, **kwargs):
        session["session_key"] = "key-after-compression"
        return project(history, **kwargs)

    monkeypatch.setattr(server, "_history_to_messages", rotate)

    assert _reuse("rotating", session)["error"]["code"] == 4007


def test_resume_handler_refuses_a_runtime_closed_after_the_payload_was_built(monkeypatch, live):
    live("late")
    monkeypatch.setattr(server, "_resume_session", lambda rid, _params, _meta=None: server._ok(
        rid, {"session_id": "late", "messages": []}))
    monkeypatch.setattr(server, "_revalidate_resume_auto_continue", lambda sid, *_: _evict(sid))

    response = server._methods["session.resume"]("r", {"session_id": "key-late", "omit_info": True})

    assert response["error"]["code"] == 4007
    assert server._methods["session.resume"]("r", {"session_id": "key-late"})["error"]["code"] == 4007


@pytest.mark.parametrize("resume", [_reuse, _unpersisted, _activate])
def test_identity_check_and_attach_exclude_every_registry_claim(monkeypatch, live, resume):
    session = live("atomic")
    attach, claimable = server._attach_session_transport, []

    def probe(record, transport):
        def try_claim():
            if acquired := server._sessions_lock.acquire(blocking=False):
                server._sessions_lock.release()
            claimable.append(acquired)
        thread = threading.Thread(target=try_claim)
        thread.start()
        thread.join(20)
        return attach(record, transport)

    monkeypatch.setattr(server, "_attach_session_transport", probe)
    monkeypatch.setattr(server, "current_transport", lambda: _Peer())

    assert "result" in resume("atomic", session)
    assert claimable == [False]


def test_unpersisted_resume_reads_history_under_its_lock_with_the_resume_lock_free(live):
    session = live("draft")
    asked = threading.Event()

    class Lock:
        """Signals when the resume asks for the history lock a turn is holding."""

        def __init__(self) -> None:
            self.lock = threading.Lock()

        def __enter__(self):
            asked.set()
            return self.lock.__enter__()

        def __exit__(self, *exc):
            return self.lock.__exit__(*exc)

    session["history_lock"] = lock = Lock()
    out: dict = {}
    with lock.lock:
        worker = threading.Thread(target=lambda: out.update(_unpersisted("draft", session)))
        worker.start()
        assert asked.wait(20)
        assert server._session_resume_lock.acquire(timeout=20)
        server._session_resume_lock.release()
        session["history"].append({"role": "assistant", "content": "settled"})
    worker.join(20)

    assert out["result"]["message_count"] == 2


@pytest.mark.parametrize("timer_armed", [True, False], ids=["timer kept", "timer rearmed"])
def test_peer_that_drops_during_attach_leaves_no_viewer_and_keeps_a_reap_timer(monkeypatch, live, timer_armed):
    session = live("orphan", server._detached_ws_transport, _ws_orphan_client="phone")
    if timer_armed:
        server._schedule_ws_orphan_reap("orphan")
    before = server._pending_ws_reaps.get("orphan")
    peer = _DyingPeer()
    monkeypatch.setattr(server, "current_transport", lambda: peer)

    _reuse("orphan", session)

    assert not session.get("viewers")
    assert session["transport"] is server._detached_ws_transport
    assert session["_ws_orphan_client"] == "phone"
    timer = server._pending_ws_reaps["orphan"]
    assert timer is before if timer_armed else before is None


def test_disconnect_parks_when_the_surviving_viewer_drops_too(live):
    leaving, viewer = _Peer(), _DyingPeer()
    session = live("handover", leaving, viewers={viewer: 1.0})

    # The first liveness read belongs to the hand-over; the attach then finds the viewer closed.
    assert server._close_sessions_for_transport(leaving) == (0, 1)

    assert session["transport"] is server._detached_ws_transport
    assert "handover" in server._pending_ws_reaps


def test_viewer_changes_hold_the_transport_lock(live):
    first, second, third = _Peer(), _Peer(), _Peer()
    session = live("watched", first)
    session["viewers"] = _LockedViewers()
    for peer in (first, second, third):
        assert server._rebind_live_transport("watched", session, peer)

    assert server._close_sessions_for_transport(first) == (0, 0)
    second._closed = third._closed = True
    server._close_sessions_for_transport(second)
    server._close_sessions_for_transport(third)

    assert session["transport"] is server._detached_ws_transport
    assert not dict.keys(session["viewers"])
    assert "watched" in server._pending_ws_reaps


def test_stdio_behind_a_live_peer_gets_the_session_back(live):
    """A live peer keeps the slot, but the process's own terminal still shows the session."""
    peer = _Peer()
    session = live("terminal", peer)

    assert not server._rebind_live_transport("terminal", session, server._stdio_transport)
    assert server._close_sessions_for_transport(peer) == (0, 0)

    assert session["transport"] is server._stdio_transport
    assert "terminal" not in server._pending_ws_reaps


def _rotate(sid: str) -> None:
    server._sessions[sid]["session_key"] = "key-after-compression"


def _replace(sid: str) -> None:
    server._sessions[sid] = dict(server._sessions[sid])


@pytest.mark.parametrize("swap", [_rotate, _replace, None])
@pytest.mark.parametrize("kind", ["draft", "live", "cold"])
@pytest.mark.parametrize("moment", ["before completion", "during completion"])
def test_resume_handler_refuses_a_runtime_swapped_after_the_payload_was_built(
        monkeypatch, tmp_path, live, swap, kind, moment):
    from hermes_state import SessionDB
    profile = tmp_path / ".hermes" / "profiles" / "ops"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(server, "_schedule_agent_build", lambda *_a, **_k: None)
    if kind != "cold":
        live("outer", profile_home=str(profile))
    if kind != "draft":
        with SessionDB(db_path=profile / "state.db") as db:
            db.create_session("key-outer", "desktop")
            db.append_message("key-outer", "user", "hello")
    before = set(server._sessions)
    build, swapped = server._resume_session, []

    def interfere(sid: str) -> None:
        if swap is not None and not swapped:
            swapped.append(sid)
            swap(sid)

    def built(rid, params, _meta=None):
        response = build(rid, params, _meta=_meta)
        if moment == "before completion":
            interfere(response["result"]["session_id"])
        return response

    monkeypatch.setattr(server, "_resume_session", built)
    monkeypatch.setattr(server, "_revalidate_resume_auto_continue", lambda sid, *_: interfere(sid))
    try:
        response = server._methods["session.resume"](
            "r", {"session_id": "key-outer", "profile": "ops", "omit_info": True})
    finally:
        for sid in set(server._sessions) - before:
            server._cancel_ws_orphan_reap(sid)
            server._sessions.pop(sid)

    if swap is None:
        assert "error" not in response, response
    else:
        assert response["error"] == {"code": 4007, "message": "session no longer live; retry resume"}
