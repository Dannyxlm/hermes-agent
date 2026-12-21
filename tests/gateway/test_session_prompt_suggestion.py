"""Tests for dual publication (canonical session authority + legacy mobile sidecar) and late-attach."""

from __future__ import annotations

import threading
import types
from unittest.mock import patch

import agent.prompt_suggestion as ps
import gateway.session_prompt_suggestion as sps
from agent.side_question_request import capture_turn


class _FakeAgent:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _make_agent(turn_id="t-1", session_id="sess-mobile"):
    a = _FakeAgent(
        platform="tui",
        provider="anthropic",
        model="claude-opus-5-5",
        base_url="https://api.anthropic.com",
        api_mode="anthropic",
        reasoning_config=None,
        session_id=session_id,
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
    authority = types.SimpleNamespace(sessions={"s-canon": live})
    anchor = live.event_stream.settled_turn
    agent = _make_agent(turn_id="turn-canon-1", session_id="s-canon")
    cap = capture_turn(agent, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}], "turn-canon-1")

    ok = sps.publish_suggestion(
        authority, "s-canon", live, anchor, "Ship the PR", cap,
        user_row_id=20, final_assistant_row_id=21,
    )
    assert ok is True
    assert published_frames == [("s-canon", "prompt.suggestion", {"text": "Ship the PR", "turn_id": "turn-canon-1"})]
    assert ps.late_attach_store.get_verified("s-canon", latest_row_id=21) == {
        "text": "Ship the PR", "turn_id": "turn-canon-1", "final_assistant_row_id": 21,
    }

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

    agent = _make_agent(turn_id="turn-ios-42", session_id="stored-ios-1")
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
    }

    with patch.object(sps, "predict_with_audit", return_value=("Yes, run the simulator build", {"usage": {"cache_read_tokens": 9000}, "latency_ms": 620})):
        started = sps.offer_after_sidecar_idle(
            "ui-ios-1", session, "turn-ios-42", session["_settled_persisted_turn"], emit_fn=fake_emit,
        )
        assert started is True
        assert done.wait(timeout=3.0)

    # 1. Live mobile WS received prompt.suggestion with matching turn_id
    assert emitted == [("prompt.suggestion", "ui-ios-1", {"text": "Yes, run the simulator build", "turn_id": "turn-ios-42"})]

    # 2. Late-attach reconnect snapshot returns verified suggestion when idle & row matches
    snap = sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=101)
    assert snap == {"text": "Yes, run the simulator build", "turn_id": "turn-ios-42", "final_assistant_row_id": 101}

    # 3. Fails closed when session starts running OR newer row committed
    session["running"] = True
    assert sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=101) is None
    session["running"] = False
    assert sps.verified_late_attach_for_session("ui-ios-1", session, latest_row_id=102) is None


def test_sidecar_restricted_context_veto_blocks_offer():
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
    }
    receipt = {"complete": True, "user_row_id": 1, "final_assistant_row_id": 2, "restricted_context": True}
    assert sps.offer_after_sidecar_idle("ui-r1", session, "turn-r1", receipt, emit_fn=lambda *a: None) is False


def test_canonical_verified_late_attach_and_impression_rpc():
    ps.late_attach_store.invalidate("s-canon-late")
    ps.late_attach_store.put(
        "s-canon-late",
        text="Check the build logs",
        turn_id="turn-c9",
        final_assistant_row_id=77,
        user_row_id=76,
    )

    class FakeEventStream:
        def __init__(self):
            self.lock = threading.Lock()
            self.settled_receipt = {"complete": True, "user_row_id": 76, "final_assistant_row_id": 77}

    live = types.SimpleNamespace(event_stream=FakeEventStream(), closed_stamp=None)
    ref = types.SimpleNamespace(session_id="s-canon-late")
    store = types.SimpleNamespace(get_latest_message_row_id=lambda sid: 77)
    authority = types.SimpleNamespace(persistence=store, sessions={"s-canon-late": live})

    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=False) == {
        "text": "Check the build logs",
        "turn_id": "turn-c9",
        "final_assistant_row_id": 77,
    }
    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=True) is None

    # Newer row in persistence fails closed
    authority.persistence = types.SimpleNamespace(get_latest_message_row_id=lambda sid: 78)
    assert sps.verified_late_attach_for_canonical(authority, ref, live, running=False) is None

    # Impression RPC marks active pending offer as shown (both direct agent ref and session_id receipt)
    agent = _make_agent(turn_id="turn-c9", session_id="s-canon-late")
    cap = capture_turn(agent, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}], "turn-c9")
    ps.note_published(cap, "Check the build logs", turn_id="turn-c9", shown_immediately=False)
    assert ps.note_shown(agent, "turn-other") is False
    assert ps.note_shown(agent, "turn-c9") is True

    # Canonical session_id receipt works even without holding the legacy _sessions agent ref
    agent2 = _make_agent(turn_id="turn-c10", session_id="s-canon-rpc")
    cap2 = capture_turn(agent2, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}], "turn-c10")
    ps.note_published(cap2, "Run tests", turn_id="turn-c10", shown_immediately=False)
    assert ps.note_shown_for_session("s-canon-rpc", "turn-c10") is True
    ps.score_previous_offer(agent2, [{"role": "user", "content": "Something totally different"}])
    assert agent2._last_prompt_suggestion_outcome["outcome"] == "ignored"
    assert agent2._last_prompt_suggestion_outcome["shown"] is True
