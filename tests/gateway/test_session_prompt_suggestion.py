"""Tests for dual publication (canonical session authority + legacy mobile sidecar),
profile isolation, real active_watermark verification, compute-host bridge, and canonical RPC."""

from __future__ import annotations

import asyncio
import threading
import types
from unittest.mock import patch

import agent.prompt_suggestion as ps
import gateway.session_prompt_suggestion as sps
from agent.persisted_turn_receipt import persisted_turn_receipt
from agent.side_question_request import capture_turn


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

