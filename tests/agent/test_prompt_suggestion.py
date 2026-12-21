"""Tests for agent.prompt_suggestion (Ava 3.31 warm-cache engine, safety gates, backoff, late-attach)."""

from __future__ import annotations

import json
import types
from unittest.mock import patch

import agent.prompt_suggestion as ps
from agent.side_question_request import _strip_trailing_cache_control, capture_turn


class _FakeAgent:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _fake_agent(
    *,
    platform: str = "tui",
    provider: str = "anthropic",
    model: str = "claude-opus-5-5",
    base_url: str = "https://api.anthropic.com",
    cache_read: int = 12000,
    output_tokens: int = 120,
    turn_id: str = "t-1",
    session_id: str = "sess-1",
):
    a = _FakeAgent(
        platform=platform,
        provider=provider,
        model=model,
        base_url=base_url,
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
        _last_turn_usage={
            "cache_read_tokens": cache_read,
            "cache_write_tokens": 0,
            "output_tokens": output_tokens,
        },
    )
    return a


def _history(*pairs):
    msgs = []
    for u, a in pairs:
        msgs.append({"role": "user", "content": u})
        msgs.append({"role": "assistant", "content": a})
    return msgs


def test_default_disabled():
    with patch("hermes_cli.config.load_config_readonly", return_value={}):
        assert ps.enabled() is False


def test_clean_suggestion_structural_and_entity_gates():
    msgs = _history(
        ("check PR 321 on reseller-os", "PR 321 is merged and deployed to https://staging.example.com."),
        ("what about build 42?", "Build 42 passed all 15 tests. Want me to cut the release?"),
    )
    # Allows concise answers to questions (does NOT skip replies ending in ?!)
    assert ps.clean_suggestion("Yes, cut build 42 now", msgs) == "Yes, cut build 42 now"
    # Allows code symbols and non-English (no English-only ASCII wall!)
    assert ps.clean_suggestion("Run `pytest tests/agent` next", msgs) == "Run `pytest tests/agent` next"
    assert ps.clean_suggestion("Oui, lance le test", msgs) == "Oui, lance le test"
    # Grounded URL passes; hallucinated URL or prefix-truncated domain rejected
    assert ps.clean_suggestion("Open https://staging.example.com", msgs) == "Open https://staging.example.com"
    assert ps.clean_suggestion("Open https://evil.example.com", msgs) is None
    assert ps.clean_suggestion("Open https://staging.example.co", msgs) is None
    # Hallucinated 2+ digit number and alphanumeric digit tokens rejected; single digit allowed
    assert ps.clean_suggestion("Ship build 99 instead", msgs) is None
    assert ps.clean_suggestion("Approve 99USD spend", msgs) is None
    assert ps.clean_suggestion("Switch to v2026 now", msgs) is None
    assert ps.clean_suggestion("Check step 2 first", msgs) == "Check step 2 first"
    # Leading slash command dropped
    assert ps.clean_suggestion("/clear", msgs) is None
    # Assistant voice dropped
    assert ps.clean_suggestion("I'll run the tests now", msgs) is None
    # Repeat of last user message dropped
    assert ps.clean_suggestion("what about build 42?", msgs) is None
    # NONE dropped
    assert ps.clean_suggestion("NONE", msgs) is None


def test_restricted_context_veto_before_capture():
    agent = _fake_agent()
    ps.mark_interactive_admission(agent, interactive=True, restricted=False)
    msgs = _history(
        ("check invoice", "Checked."),
        ("send update", "Ready."),
    )
    msgs[0]["data_use"] = "restricted"
    with patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(agent, msgs, "t-1")
    assert ps.take_capture(agent) is None


def test_non_interactive_admission_and_missing_stamp_veto():
    msgs = _history(("cron tick", "Done."), ("cron tick 2", "Done again."))
    # Explicitly False stamp rejected
    agent = _fake_agent(platform="tui")
    ps.mark_interactive_admission(agent, interactive=False, restricted=False)
    with patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(agent, msgs, "t-1")
    assert ps.take_capture(agent) is None

    # Missing admission stamp fails CLOSED on non-CLI platforms
    unstamped = _fake_agent(platform="tui")
    with patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(unstamped, msgs, "t-1")
    assert ps.take_capture(unstamped) is None


def test_session_data_use_and_runtime_fallback_veto_before_capture():
    from tools.connectors.data_use import bind_session_data_use

    msgs = _history(("check invoice", "Checked."), ("send update", "Ready."))
    agent = _fake_agent()
    ps.mark_interactive_admission(agent, interactive=True, restricted=False)
    with bind_session_data_use({"restricted"}), patch.object(ps, "enabled", return_value=True):
        ps.capture_after_turn(agent, msgs, "t-1")
    assert ps.take_capture(agent) is None

    for flag in ("_voice_turn_pending", "_voice_turn_unrouted", "_provider_fallback_active", "_fallback_activated"):
        a2 = _fake_agent()
        ps.mark_interactive_admission(a2, interactive=True, restricted=False)
        setattr(a2, flag, True)
        with patch.object(ps, "enabled", return_value=True):
            ps.capture_after_turn(a2, msgs, "t-1")
        assert ps.take_capture(a2) is None, f"expected {flag} to veto capture"


def test_cross_profile_isolation_and_compressed_lineage():
    store = ps.LateAttachSuggestionStore(max_sessions=8, ttl_seconds=60.0)
    store.put("same-id", text="Profile A secret", turn_id="t1", final_assistant_row_id=5, profile_id="profile-a")
    assert store.get_verified("same-id", latest_row_id=5, profile_id="profile-a")["text"] == "Profile A secret"
    assert store.get_verified("same-id", latest_row_id=5, profile_id="profile-b") is None

    # Compressed lineage (root -> tip2) must succeed when queried by logical root OR physical tip
    rows = {
        "root-1": {"source": "tui", "created_source": "tui", "user_id": "danny"},
        "tip-2": {"source": "tui", "created_source": "tui", "user_id": "danny"},
    }
    fake_store = types.SimpleNamespace(
        sessions=types.SimpleNamespace(get=lambda sid: rows.get(sid)),
        lineage=types.SimpleNamespace(
            lineage=lambda sid: ["root-1", "tip-2"] if sid in rows else [],
            tip=lambda sid: "tip-2" if sid in rows else None,
        ),
    )
    assert ps.is_eligible_session_lineage(fake_store, "root-1") is True
    assert ps.is_eligible_session_lineage(fake_store, "tip-2") is True

    # If root was cron, child tip must fail
    rows["root-1"] = {"source": "cron", "created_source": "cron", "user_id": "cron-owner"}
    assert ps.is_eligible_session_lineage(fake_store, "tip-2") is False


def test_is_direct_interactive_session_rejects_automated_and_rooms():
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

    assert ps.is_direct_interactive_session({"source": "tui", "created_source": "tui", "user_id": "danny"}) is True
    assert ps.is_direct_interactive_session({"source": "local", "created_source": "cron", "user_id": "danny"}) is False
    assert ps.is_direct_interactive_session({"source": "tui", "created_source": "tui", "user_id": CRON_PRINCIPAL_ID}) is False
    assert ps.is_direct_interactive_session({"source": "subagent", "created_source": "subagent"}) is False
    assert ps.is_direct_interactive_session({"source": "webhook", "created_source": "webhook"}) is False
    assert ps.is_direct_interactive_session({"source": "oneshot", "created_source": "oneshot"}) is False
    assert ps.is_direct_interactive_session({"source": "tui", "created_source": "tui", "chat_type": "group"}) is False
    assert ps.is_direct_interactive_session({"source": "tui", "created_source": "tui", "model_config": {"room_plumbing": True}}) is False
    assert ps.is_direct_interactive_session({"source": "tui", "created_source": "tui", "model_config": {"_delegate_from": "parent"}}) is False


def test_not_shown_never_poisons_backoff_and_records_outcome(tmp_path):
    log_file = tmp_path / "ps.jsonl"
    cfg = {"display": {"prompt_suggestions_log": str(log_file)}}
    agent = _fake_agent()
    ps.mark_interactive_admission(agent, interactive=True)
    msgs = _history(("first", "ok"), ("second", "ready"))
    cap = capture_turn(agent, msgs, "t-1")

    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        # Published but NEVER shown (e.g. phone locked, late-attach unread)
        ps.note_published(cap, "Ship it now", turn_id="t-1", shown_immediately=False, audit_info={"usage": {"cache_read_tokens": 5000}, "latency_ms": 840})
        next_msgs = msgs + [{"role": "user", "content": "Actually check logs"}, {"role": "assistant", "content": "Checked."}]
        ps.score_previous_offer(agent, next_msgs)

        state = ps._backoff(agent)
        assert state.misses == 0
        assert getattr(agent, ps._OUTCOME_ATTR)["outcome"] == "not_shown"
        assert getattr(agent, ps._OUTCOME_ATTR)["taken"] is False

        # Now published AND shown via client impression receipt -> ignored increments misses
        ps.note_published(cap, "Ship it now", turn_id="t-2", shown_immediately=False)
        assert ps.note_shown(agent, "t-2") is True
        ps.score_previous_offer(agent, next_msgs)
        assert state.misses == 1
        assert getattr(agent, ps._OUTCOME_ATTR)["outcome"] == "ignored"

        # Now accepted (edited extension) -> resets misses to 0 and tags taken=True
        ps.note_published(cap, "Ship it now", turn_id="t-3", shown_immediately=False)
        assert ps.note_shown(agent, "t-3") is True
        taken_msgs = msgs + [{"role": "user", "content": "Ship it now please"}, {"role": "assistant", "content": "Shipped."}]
        ps.score_previous_offer(agent, taken_msgs)
        assert state.misses == 0
        assert getattr(agent, ps._OUTCOME_ATTR)["outcome"] == "accepted_edited"
        assert getattr(agent, ps._OUTCOME_ATTR)["taken"] is True

    lines = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["outcome"] for r in lines] == ["not_shown", "ignored", "accepted_edited"]
    assert lines[0]["cache_read_tokens"] == 5000


def test_late_attach_store_lru_and_fail_closed_receipt():
    store = ps.LateAttachSuggestionStore(max_sessions=2, ttl_seconds=60.0)
    store.put("s1", text="Merge it", turn_id="t1", final_assistant_row_id=10, user_row_id=9)
    # Matching row succeeds
    assert store.get_verified("s1", latest_row_id=10) == {"text": "Merge it", "turn_id": "t1", "final_assistant_row_id": 10}
    # Missing latest_row_id fails closed
    assert store.get_verified("s1", latest_row_id=None) is None
    # Newer row id invalidates and fails closed
    assert store.get_verified("s1", latest_row_id=12) is None
    assert store.get_verified("s1", latest_row_id=10) is None

    # LRU eviction at max_sessions=2
    store.put("a", text="One", turn_id="ta", final_assistant_row_id=1)
    store.put("b", text="Two", turn_id="tb", final_assistant_row_id=2)
    store.put("c", text="Three", turn_id="tc", final_assistant_row_id=3)
    assert store.get_verified("a", latest_row_id=1) is None
    assert store.get_verified("b", latest_row_id=2)["text"] == "Two"
    assert store.get_verified("c", latest_row_id=3)["text"] == "Three"


def test_strip_trailing_cache_control():
    api_kwargs = {
        "messages": [
            {"role": "user", "content": "hello", "cache_control": {"type": "ephemeral"}},
            {"role": "user", "content": [{"type": "text", "text": "predict", "cache_control": {"type": "ephemeral"}}]},
        ]
    }
    assert _strip_trailing_cache_control(api_kwargs) is True
    assert "cache_control" in api_kwargs["messages"][0]
    assert "cache_control" not in api_kwargs["messages"][1]["content"][0]
