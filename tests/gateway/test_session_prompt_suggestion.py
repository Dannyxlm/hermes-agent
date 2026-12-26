"""Tests for gateway.session_prompt_suggestion: dual publication (canonical session authority +
legacy mobile sidecar), profile isolation, real active_watermark verification, compute-host bridge,
canonical RPC, AND upstream #169338 authority FIFO/race/settlement-window coverage."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import types
from types import SimpleNamespace
from unittest.mock import patch
import weakref

import pytest

import agent.prompt_suggestion as ps
from agent.persisted_turn_receipt import persisted_turn_receipt
from agent.side_question_request import capture_turn
from gateway import session_prompt_suggestion
import gateway.session_prompt_suggestion as sps
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.execution_frames_capture import Peer


# ── Fork PR #324 dual-publication, late-attach, watermark & compute-host tests ─


class _FakeAgent:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _make_agent(turn_id="t-1", session_id="sess-mobile", profile_id="prof-a"):
    a = _FakeAgent(
        platform="tui",
        provider="anthropic",
        model="claude-opus-5-5",
        base_url="https://api.anthropic.com",
        api_mode="anthropic",
        reasoning_config=None,
        session_id=session_id,
        _prompt_suggestion_profile_id=profile_id,
        _current_turn_id=turn_id,
        _cached_system_prompt="sys",
        _cached_system_prompt_static="sys",
        tools=[],
        _persist_disabled=False,
        _delegate_depth=0,
        _parent_session_id="",
        is_subagent=False,
        _chat_type=None,
        _last_turn_usage={"cache_read_tokens": 8000, "cache_write_tokens": 0, "output_tokens": 100},
    )
    ps.mark_interactive_admission(a, interactive=True, restricted=False)
    return a


def _interactive_store(session_id: str, latest_row_id: int = 101, tip_id: str | None = None):
    tip = tip_id or session_id
    rows = {
        session_id: {"source": "tui", "created_source": "tui", "user_id": "danny"},
        tip: {"source": "tui", "created_source": "tui", "user_id": "danny"},
    }
    chain = [session_id] if tip == session_id else [session_id, tip]
    return types.SimpleNamespace(
        sessions=types.SimpleNamespace(get=lambda sid: rows.get(sid)),
        lineage=types.SimpleNamespace(
            lineage=lambda sid: chain if sid in rows else [],
            tip=lambda sid: tip if sid in rows else None,
        ),
        messages=types.SimpleNamespace(
            active_watermark=lambda sid: types.SimpleNamespace(last_active=latest_row_id),
        ),
    )


def test_canonical_publish_and_stale_turn_drop():
    ps.late_attach_store.invalidate("s-canon")
    published_frames = []

    class FakeEventStream:
        def __init__(self):
            self.lock = threading.Lock()
            self.settled_turn = (1, types.SimpleNamespace(turn_id="turn-canon-1"))

        def publish(self, sid, payload, event_type=None):
            published_frames.append((sid, event_type, payload))
            return True

    live = types.SimpleNamespace(event_stream=FakeEventStream())
    authority = types.SimpleNamespace(sessions={"s-canon": live}, profile_id="prof-a")
    anchor = live.event_stream.settled_turn
    agent = _make_agent(turn_id="turn-canon-1", session_id="s-canon", profile_id="prof-a")
    cap = capture_turn(agent, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}], "turn-canon-1")

    ok = sps.publish_suggestion(
        authority, "s-canon", live, anchor, "Ship the PR", cap,
        user_row_id=20, final_assistant_row_id=21,
    )
    assert ok is True
    assert published_frames == [("s-canon", "prompt.suggestion", {"text": "Ship the PR", "turn_id": "turn-canon-1"})]
    assert ps.late_attach_store.get_verified("s-canon", latest_row_id=21, profile_id="prof-a") == {
        "text": "Ship the PR", "turn_id": "turn-canon-1", "final_assistant_row_id": 21,
    }
    # Different profile cannot read it
    assert ps.late_attach_store.get_verified("s-canon", latest_row_id=21, profile_id="prof-b") is None

    # New claim clears settled_turn -> stale prediction is refused
    live.event_stream.settled_turn = None
    assert sps.publish_suggestion(authority, "s-canon", live, anchor, "Stale", cap) is False


def test_legacy_mobile_sidecar_live_delivery_and_late_attach_snapshot():
    ps.late_attach_store.invalidate("ui-ios-1")
    ps.late_attach_store.invalidate("stored-ios-1")
    emitted = []
    done = threading.Event()

    def fake_emit(event, sid, payload):
        emitted.append((event, sid, payload))
        done.set()

    agent = _make_agent(turn_id="turn-ios-42", session_id="stored-ios-1", profile_id="/tmp/prof-ios")
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "ready for 3.31?"},
        {"role": "assistant", "content": "All tests green. Want me to build the simulator?"},
    ]
    with patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(agent, msgs, "turn-ios-42")

    session = {
        "agent": agent,
        "session_key": "stored-ios-1",
        "profile_home": "/tmp/prof-ios",
        "source": "local",
        "running": False,
        "_closing": False,
        "history_lock": threading.Lock(),
        "_settled_turn_id": "turn-ios-42",
        "_settled_persisted_turn": {
            "complete": True,
            "user_row_id": 100,
            "final_assistant_row_id": 101,
        },
        "_settled_restricted": False,
    }
    persistence = _interactive_store("stored-ios-1", latest_row_id=101)

    with patch.object(sps, "predict_with_audit", return_value=("Yes, run the simulator build", {"usage": {"cache_read_tokens": 9000}, "latency_ms": 620})):
        started = sps.offer_after_sidecar_idle(
            "ui-ios-1", session, "turn-ios-42", session["_settled_persisted_turn"],
            emit_fn=fake_emit, persistence=persistence,
        )
        assert started is True
        assert done.wait(timeout=3.0)

    # 1. Live mobile WS received prompt.suggestion with matching turn_id
    assert emitted == [("prompt.suggestion", "ui-ios-1", {"text": "Yes, run the simulator build", "turn_id": "turn-ios-42"})]

    # 2. Late-attach reconnect snapshot returns verified suggestion when idle & row matches
    snap = sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=101)
    assert snap == {"text": "Yes, run the simulator build", "turn_id": "turn-ios-42", "final_assistant_row_id": 101}

    # 3. Fails closed when latest_row_id is missing (never falls back to self-compare!)
    assert sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=None) is None

    # 4. Fails closed when session starts running OR newer row committed
    session["running"] = True
    assert sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=101) is None
    session["running"] = False
    assert sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=102) is None


def test_sidecar_restricted_and_missing_persistence_veto_blocks_offer():
    agent = _make_agent(turn_id="turn-r1", session_id="stored-r1")
    msgs = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
        {"role": "assistant", "content": "four"},
    ]
    with patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(agent, msgs, "turn-r1")

    session = {
        "agent": agent,
        "session_key": "stored-r1",
        "source": "local",
        "running": False,
        "history_lock": threading.Lock(),
        "_settled_turn_id": "turn-r1",
        "_settled_restricted": True,
    }
    receipt = {"complete": True, "user_row_id": 1, "final_assistant_row_id": 2}
    # Missing persistence fails CLOSED
    assert sps.offer_after_sidecar_idle("ui-r1", session, "turn-r1", receipt, emit_fn=lambda *a: None, persistence=None) is False
    # Restricted flag fails CLOSED even with valid persistence
    persistence = _interactive_store("stored-r1", latest_row_id=2)
    assert sps.offer_after_sidecar_idle("ui-r1", session, "turn-r1", receipt, emit_fn=lambda *a: None, persistence=persistence) is False


def test_canonical_verified_late_attach_watermark_and_rpc():
    ps.late_attach_store.invalidate("s-canon-late")
    ps.late_attach_store.put(
        "s-canon-late",
        text="Check the build logs",
        turn_id="turn-c9",
        final_assistant_row_id=77,
        user_row_id=76,
        profile_id="prof-c",
    )

    class FakeEventStream:
        def __init__(self):
            self.lock = threading.Lock()
            self.settled_receipt = {"complete": True, "user_row_id": 76, "final_assistant_row_id": 77}

    live = types.SimpleNamespace(event_stream=FakeEventStream(), closed_stamp=None)
    ref = types.SimpleNamespace(session_id="s-canon-late")
    store = _interactive_store("s-canon-late", latest_row_id=77, tip_id="s-canon-tip")
    authority = types.SimpleNamespace(
        persistence=store,
        sessions={"s-canon-late": live},
        profile_id="prof-c",
        physical_target=lambda r: "s-canon-tip",
    )

    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=False) == {
        "text": "Check the build logs",
        "turn_id": "turn-c9",
        "final_assistant_row_id": 77,
    }
    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=True) is None

    # Missing persistence fails CLOSED (never self-compares cached receipt)
    authority_no_store = types.SimpleNamespace(persistence=None, sessions={"s-canon-late": live}, profile_id="prof-c")
    assert sps.verified_late_attach_for_canonical(authority_no_store, ref, live, running=False) is None

    # Newer active_watermark row fails CLOSED and evicts
    authority.persistence = _interactive_store("s-canon-late", latest_row_id=78, tip_id="s-canon-tip")
    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=False) is None

    # Canonical AuthorityConnection registers prompt.suggestion.shown and enforces subscription
    from gateway.session_controls import AuthorityConnection
    agent = _make_agent(turn_id="turn-c10", session_id="s-canon-rpc", profile_id="prof-c")
    cap = capture_turn(agent, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}], "turn-c10")
    ps.note_published(cap, "Run tests", turn_id="turn-c10", shown_immediately=False)

    fake_auth = types.SimpleNamespace(
        sessions={"s-canon-rpc": live},
        profile_id="prof-c",
        agent=lambda r: agent,
    )
    conn = AuthorityConnection.__new__(AuthorityConnection)
    conn.authority = fake_auth
    conn.subscriptions = {"s-canon-rpc": "sub-1"}
    res = asyncio.run(conn.prompt_suggestion_shown(types.SimpleNamespace(session_id="s-canon-rpc"), {"session_id": "s-canon-rpc", "turn_id": "turn-c10"}))
    assert res == {"recorded": True}
    ps.score_previous_offer(agent, [{"role": "user", "content": "Something totally different"}])
    assert agent._last_prompt_suggestion_outcome["outcome"] == "ignored"
    assert agent._last_prompt_suggestion_outcome["shown"] is True


def test_persisted_turn_receipt_strict_schema_and_compute_host_mirror():
    from tui_gateway.contracts.events import PersistedTurn
    from agent.context_compressor import _DB_PERSISTED_MARKER

    msgs = [
        {"role": "user", "content": "hi", "_row_id": 10, _DB_PERSISTED_MARKER: True, "data_use": "restricted"},
        {"role": "assistant", "content": "hello", "_row_id": 11, _DB_PERSISTED_MARKER: True},
    ]
    receipt = persisted_turn_receipt(
        msgs, 0, [], "hello", "complete",
        compression_unchanged=True, prefix_row_matches=lambda a, b: True,
    )
    assert receipt is not None
    # Strict Pydantic schema must accept persisted_turn_receipt without extra_forbidden
    validated = PersistedTurn.model_validate(receipt)
    assert validated.complete is True
    assert validated.final_assistant_row_id == 11

    # Compute-host child emits compute_host.prompt_suggestion mirror to parent transport
    mirrored = []
    fake_transport = types.SimpleNamespace(write=mirrored.append)
    agent = _make_agent(turn_id="turn-ch-1", session_id="stored-ch-1", profile_id="/tmp/prof-ch")
    session = {
        "agent": agent,
        "session_key": "stored-ch-1",
        "profile_home": "/tmp/prof-ch",
        "running": False,
        "_closing": False,
        "history_lock": threading.Lock(),
        "_settled_turn_id": "turn-ch-1",
        "_compute_host_transport": fake_transport,
    }
    ok = sps.publish_sidecar_suggestion(
        "ui-ch-1", session, "turn-ch-1", "Run the deploy check",
        emit_fn=lambda *a: None, user_row_id=50, final_assistant_row_id=51,
    )
    assert ok is True
    assert len(mirrored) == 1
    assert mirrored[0]["method"] == "compute_host.prompt_suggestion"
    assert mirrored[0]["params"]["final_assistant_row_id"] == 51


def test_real_wiring_canonical_handler_and_compute_host_relay():
    import inspect
    from gateway.session_controls import AuthorityConnection
    from tui_gateway import compute_host_bridge, prompt_turn

    # 1. _run_prompt_submit accepts explicit interactive_submit (default False) independent of auto_continue
    sig = inspect.signature(prompt_turn._run_prompt_submit)
    assert "interactive_submit" in sig.parameters
    assert sig.parameters["interactive_submit"].default is False

    # 2. AuthorityConnection registers prompt.suggestion.shown natively
    conn = AuthorityConnection.__new__(AuthorityConnection)
    conn.authority = types.SimpleNamespace()
    assert "prompt.suggestion.shown" in conn._handlers

    # 3. compute_host_bridge._relay_compute_host_rpc mirrors child suggestion onto parent store when idle
    ps.late_attach_store.invalidate("stored-relay-1")
    parent_session = {
        "session_key": "stored-relay-1",
        "profile_home": "/tmp/prof-relay",
        "running": False,
        "_closing": False,
        "history_lock": threading.Lock(),
    }
    orig_sessions = getattr(compute_host_bridge, "_sessions", None)
    try:
        compute_host_bridge._sessions = {"ui-relay-1": parent_session}
        handled = compute_host_bridge._relay_compute_host_rpc({
            "jsonrpc": "2.0",
            "method": "compute_host.prompt_suggestion",
            "params": {
                "session_id": "ui-relay-1",
                "session_key": "stored-relay-1",
                "profile_id": "/tmp/prof-relay",
                "text": "Push the tag",
                "turn_id": "turn-relay-1",
                "final_assistant_row_id": 88,
                "user_row_id": 87,
            },
        })
        assert handled is True
        got = sps.verified_late_attach_for_session("ui-relay-1", parent_session, latest_row_id=88)
        assert got == {"text": "Push the tag", "turn_id": "turn-relay-1", "final_assistant_row_id": 88}
    finally:
        if orig_sessions is not None:
            compute_host_bridge._sessions = orig_sessions

    # 4. ComputeHost control route handles forwarded prompt.suggestion.shown on the child agent
    from tui_gateway.compute_host import ComputeHost
    from tui_gateway.host_supervisor import MUTATOR_ROUTE_TABLE
    assert MUTATOR_ROUTE_TABLE["prompt.suggestion.shown"] == "run-concurrent"
    child_agent = _make_agent(turn_id="turn-ch-shown", session_id="stored-ch-shown", profile_id="/tmp/prof-ch")
    cap = capture_turn(child_agent, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}], "turn-ch-shown")
    ps.note_published(cap, "Run build", turn_id="turn-ch-shown", shown_immediately=False)
    host = ComputeHost.__new__(ComputeHost)
    ack = host._control_ack(
        types.SimpleNamespace(),
        {"sid": "ui-ch", "route_name": "prompt.suggestion.shown", "turn_id": "turn-ch-shown"},
        {"agent": child_agent, "session_key": "stored-ch-shown", "profile_home": "/tmp/prof-ch"},
    )
    assert ack == {"recorded": True}
    ps.score_previous_offer(child_agent, [{"role": "user", "content": "Something else"}])
    assert child_agent._last_prompt_suggestion_outcome["outcome"] == "ignored"
    assert child_agent._last_prompt_suggestion_outcome["shown"] is True


# ── Upstream #169338 canonical authority FIFO, race & settlement-window tests ─


class _Agent:
    def __init__(self):
        self._current_turn_id = None
        self._prompt_suggestion_capture = None


def _capture_for(agent, text):
    agent._current_turn_id = f"turn-{text}"
    agent._prompt_suggestion_capture = SimpleNamespace(
        turn_id=agent._current_turn_id, context=contextvars.copy_context(), messages=[], text=text,
        parent_ref=weakref.ref(agent))


async def _authority(tmp_path, agent, handle):
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore
    from gateway.session_authority import LiveSession, initialize_session_authority
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection

    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    # Interactive composer session so is_direct_interactive_session allows suggestion publication.
    seed_session(store.persistence, "shared", "tui", model="claude-opus-5-5")
    from gateway.session_local import LocalSessionAdapter

    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False,
                             _handle_message=handle, _adapter_for_source=lambda s: None,
                             _resident_agent_for=lambda key: agent, adapters={})
    authority = await initialize_session_authority(runner, profile_id="p", instance_id="owner")
    runner.adapters[Platform.LOCAL] = LocalSessionAdapter(authority)
    peer = Peer()
    ref = SessionRef("p", "shared")
    conn = AuthorityConnection(authority, peer, {"user_id": "viewer"})
    authority._native_legacy_transports = {conn.actor.transport_id: conn.actor}
    await conn.resume(ref, {})
    return store, authority, conn, peer, ref


def _join_predictions():
    """Wait for every prediction thread to finish (they are daemon threads off the drain)."""
    for thread in [t for t in threading.enumerate() if t.name.startswith("prompt-suggestion-")]:
        thread.join(10)
        assert not thread.is_alive()


def _queued_kinds(peer):
    kinds = []
    while not peer.frames.empty():
        kinds.append(peer.frames.get_nowait()["params"]["type"])
    return kinds


def _frames_until(peer, kind):
    return [(f["params"]["type"], f["params"]["payload"]) for f in peer.drain(kind)]


@pytest.mark.asyncio
async def test_the_suggestion_follows_its_turns_completion_with_its_turn_id(tmp_path, monkeypatch):
    from gateway.session_contract import Submission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = _Agent()
    monkeypatch.setattr(session_prompt_suggestion, "predict_with_audit", lambda capture: (capture.text, {}))

    async def handle(event):
        _capture_for(agent, "run the tests")
        return "done: " + event.text

    store, authority, conn, peer, ref = await _authority(tmp_path, agent, handle)
    try:
        await authority.submit(conn.actor, Submission("one", ref, {"text": "one"}, "queue"))
        await authority.sessions["shared"].task
        frames = _frames_until(peer, "prompt.suggestion")
        kinds = [kind for kind, _ in frames]
        start = next(payload for kind, payload in frames if kind == "message.start")
        assert kinds.index("message.start") < kinds.index("message.complete") < kinds.index("prompt.suggestion")
        assert frames[-1][1] == {"text": "run the tests", "turn_id": start["turn_id"]}
        _join_predictions()
        assert vars(agent)["_prompt_suggestion_backoff"].offered == "run the tests", "scored on the next turn"
    finally:
        await conn.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_turn_that_left_no_capture_publishes_nothing(tmp_path, monkeypatch):
    from gateway.session_contract import Submission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = _Agent()
    called = []
    monkeypatch.setattr(session_prompt_suggestion, "predict_with_audit", lambda capture: (called.append(capture) or "x", {}))

    async def handle(event):
        return "done"

    store, authority, conn, peer, ref = await _authority(tmp_path, agent, handle)
    try:
        await authority.submit(conn.actor, Submission("one", ref, {"text": "one"}, "queue"))
        await authority.sessions["shared"].task
        peer.drain("message.complete")
        _join_predictions()
        assert called == [] and "prompt.suggestion" not in _queued_kinds(peer)
    finally:
        await conn.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_prediction_overtaken_by_a_newer_turn_is_never_published(tmp_path, monkeypatch):
    """The model's race: the prediction for turn 1 finishes only after turn 2 was claimed. The
    publish check runs under the lock that stamps turn 2's ``message.start``, so turn 1's text
    never reaches the wire; turn 2's own suggestion still does."""
    from gateway.session_contract import Submission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = _Agent()
    release_first = threading.Event()
    first_started = threading.Event()

    def predict(capture):
        if capture.text == "first":
            first_started.set()
            release_first.wait(10)
        return capture.text, {}

    monkeypatch.setattr(session_prompt_suggestion, "predict_with_audit", predict)
    texts = iter(["first", "second"])

    async def handle(event):
        _capture_for(agent, next(texts))
        return "done"

    store, authority, conn, peer, ref = await _authority(tmp_path, agent, handle)
    try:
        await authority.submit(conn.actor, Submission("one", ref, {"text": "one"}, "queue"))
        await authority.sessions["shared"].task
        assert await asyncio.to_thread(first_started.wait, 5)
        first = _frames_until(peer, "message.complete")
        await authority.submit(conn.actor, Submission("two", ref, {"text": "two"}, "queue"))
        await authority.sessions["shared"].task
        release_first.set()
        second = _frames_until(peer, "prompt.suggestion")
        turn2 = next(payload for kind, payload in second if kind == "message.start")["turn_id"]
        suggestions = [payload for kind, payload in first + second if kind == "prompt.suggestion"]
        assert suggestions == [{"text": "second", "turn_id": turn2}]
        # The overtaken thread has finished and published nothing after turn 2's suggestion.
        _join_predictions()
        assert "prompt.suggestion" not in _queued_kinds(peer)
    finally:
        release_first.set()
        await conn.close()
        store.close_all_db_handles()


def test_publish_refuses_a_session_that_moved_on_or_retired():
    from gateway.session_events import SessionEvents
    from tui_gateway.stream_segments import TurnSegments

    events = SessionEvents()
    live = SimpleNamespace(event_stream=events)
    anchor = (1, TurnSegments())
    authority = SimpleNamespace(sessions={"s": live})

    events.settled_turn = None  # the next claim voided it
    assert not session_prompt_suggestion.publish_suggestion(authority, "s", live, anchor, "x")
    events.settled_turn = (2, TurnSegments())  # ... and that turn settled too
    assert not session_prompt_suggestion.publish_suggestion(authority, "s", live, anchor, "x")
    events.settled_turn = anchor
    authority.sessions["s"] = SimpleNamespace(event_stream=events)
    assert not session_prompt_suggestion.publish_suggestion(authority, "s", live, anchor, "x")
    assert events.sequence == 0, "nothing was published"


def test_the_idle_exit_offers_after_an_outlived_close_but_not_after_a_retirement(monkeypatch):
    """A close that a later turn outlived (its stamp no longer matches the execution) does not retire
    the session, so it still gets suggestions."""
    from gateway import session_retirement
    from gateway.config import Platform

    offered = []
    monkeypatch.setattr(session_prompt_suggestion, "offer_after_idle", lambda authority, ref, live: offered.append(live))
    live = SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL), closed_stamp=({},),
                           event_stream=SimpleNamespace(execution={}))
    ref = SimpleNamespace(session_id="s")
    session_prompt_suggestion.retire_or_offer_at_idle(SimpleNamespace(), ref, live)
    assert offered == [live]

    monkeypatch.setattr(session_retirement, "retire_at_idle", lambda authority, ref, live: True)
    session_prompt_suggestion.retire_or_offer_at_idle(SimpleNamespace(), ref, live)
    assert offered == [live], "a retired session is offered nothing"


@pytest.mark.asyncio
async def test_a_prediction_finishing_between_a_newer_turns_execution_and_settlement_is_dropped(tmp_path, monkeypatch):
    """The window the ``executing`` check alone misses: turn 2's execution has returned (the stamp
    is gone) but its settlement has not published yet. The claim of turn 2 voided turn 1's anchor."""
    from gateway import session_settlement_recovery
    from gateway.session_contract import Submission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = _Agent()
    release_first, first_started = threading.Event(), threading.Event()

    def predict(capture):
        if capture.text == "first":
            first_started.set()
            release_first.wait(10)
        return capture.text, {}

    monkeypatch.setattr(session_prompt_suggestion, "predict_with_audit", predict)
    texts = iter(["first", "second"])

    async def handle(event):
        _capture_for(agent, next(texts))
        return "done"

    real_settle = session_settlement_recovery.settle_with_retry
    in_window = asyncio.Event()
    settled_calls = []

    async def settle(authority, live, ref, row, *args):
        settled_calls.append(row["admission_id"])
        if len(settled_calls) == 2:
            assert ref.session_id not in authority.executing, "the window: execution returned, not settled"
            release_first.set()
            await asyncio.to_thread(_join_first_prediction)
            in_window.set()
        return await real_settle(authority, live, ref, row, *args)

    def _join_first_prediction():
        for thread in [t for t in threading.enumerate() if t.name.startswith("prompt-suggestion-")]:
            thread.join(10)

    monkeypatch.setattr(session_settlement_recovery, "settle_with_retry", settle)
    store, authority, conn, peer, ref = await _authority(tmp_path, agent, handle)
    try:
        await authority.submit(conn.actor, Submission("one", ref, {"text": "one"}, "queue"))
        await authority.sessions["shared"].task
        assert await asyncio.to_thread(first_started.wait, 5)
        await authority.submit(conn.actor, Submission("two", ref, {"text": "two"}, "queue"))
        await authority.sessions["shared"].task
        assert in_window.is_set()
        frames = _frames_until(peer, "prompt.suggestion")
        assert [payload["text"] for kind, payload in frames if kind == "prompt.suggestion"] == ["second"]
        _join_predictions()
        assert "prompt.suggestion" not in _queued_kinds(peer)
    finally:
        release_first.set()
        await conn.close()
        store.close_all_db_handles()
