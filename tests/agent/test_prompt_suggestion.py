"""Tests for agent.prompt_suggestion (Ava 3.31 warm-cache engine, safety gates, backoff, late-attach,
plus upstream #169338 cache-parity fork and prefix extension coverage)."""

from __future__ import annotations

import json
import types
from unittest.mock import patch

import pytest

from agent import background_review, prompt_suggestion
import agent.prompt_suggestion as ps
from agent.prompt_suggestion import (
    PROMPT, capture_after_turn, clean_suggestion, note_published, predict, take_capture,
)
from agent.side_question_request import _strip_trailing_cache_control, capture_turn
from tests.agent.test_side_question_request import (
    _canon, _make_parent, _response, _run_parent_turn, _tool_call, _usage,
)

pytest_plugins = ["tests.agent.test_side_question_request"]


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
    return _FakeAgent(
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


def _history(*pairs):
    msgs = []
    for u, a in pairs:
        msgs.append({"role": "user", "content": u})
        msgs.append({"role": "assistant", "content": a})
    return msgs


def _local_parent(**kwargs):
    return _make_parent(platform="cli", **kwargs)


# ── Fork PR #324 safety gates, impression receipts, and late-attach store ──────


def test_default_disabled():
    with patch("hermes_cli.config.load_config_readonly", return_value={}):
        assert ps.enabled() is False


def test_the_setting_defaults_off_and_reads_the_real_file():
    from hermes_cli.config import get_config_path

    assert prompt_suggestion.enabled() is False
    get_config_path().write_text("display:\n  prompt_suggestions: true\n", encoding="utf-8")
    assert prompt_suggestion.enabled() is True
    get_config_path().write_text("display:\n  prompt_suggestions: false\n", encoding="utf-8")
    assert prompt_suggestion.enabled() is False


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


# ── Upstream #169338 cache-parity fork & live AIAgent integration tests ───────


def test_a_finished_local_turn_leaves_a_capture_and_the_prediction_extends_its_prefix(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent(model="anthropic/claude-sonnet-4")
    _run_parent_turn(parent, provider)
    parent_last = provider.requests[-1]
    capture = take_capture(parent)
    assert capture is not None and capture.turn_id == parent._current_turn_id
    assert take_capture(parent) is None, "a capture is spent once"

    provider.replies.append(_response("now write the tests", usage=_usage()))
    assert predict(capture) == "now write the tests"

    side = provider.requests[-1]
    assert _canon({k: v for k, v in side.items() if k != "messages"}) == \
        _canon({k: v for k, v in parent_last.items() if k != "messages"}), "tools, reasoning, max_tokens changed"
    parent_msgs, side_msgs = _canon(parent_last["messages"]), _canon(side["messages"])
    assert side_msgs[:len(parent_msgs)] == parent_msgs
    assert side_msgs[-1] == {"role": "user", "content": PROMPT}
    assert len(side_msgs) == len(parent_msgs) + 2


def test_the_prediction_is_billed_as_its_own_task(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    billed = []
    original = background_review.release_cache_parity_fork

    def spy(parent, fork, **kwargs):
        billed.append(kwargs.get("task"))
        return original(parent, fork, **kwargs)

    monkeypatch.setattr(background_review, "release_cache_parity_fork", spy)
    parent = _local_parent()
    _run_parent_turn(parent, provider)
    provider.replies.append(_response("ship it", usage=_usage()))
    assert predict(take_capture(parent)) == "ship it"
    assert billed == ["prompt_suggestion"]


@pytest.mark.parametrize("surface", ["cli", "tui", "desktop"])
def test_every_composer_surface_gets_a_capture(provider, monkeypatch, surface):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _make_parent(platform=surface)
    if surface != "cli":
        ps.mark_interactive_admission(parent, interactive=True, restricted=False)
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is not None


@pytest.mark.parametrize("why, tweak", [
    ("messaging platform: no composer", lambda a: setattr(a, "platform", "telegram")),
    ("delegated child", lambda a: setattr(a, "_delegate_depth", 1)),
    ("cron run", lambda a: setattr(a, "platform", "cron")),
])
def test_turns_without_a_person_at_a_composer_leave_no_capture(provider, monkeypatch, why, tweak):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    tweak(parent)
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is None, why


def test_the_setting_turns_it_off(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: False)
    parent = _local_parent()
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is None


def test_a_first_turn_without_tool_rounds_is_not_worth_a_request(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    _run_parent_turn(parent, provider, tool_round=False)
    assert take_capture(parent) is None, "one assistant reply in the whole conversation"


def test_a_provider_that_reports_no_cache_gets_no_request(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    provider.replies += [
        _response(tool_calls=[_tool_call()], finish_reason="tool_calls", usage=_usage(cached=0)),
        _response("Found it: the answer is 42.", usage=_usage(cached=0)),
    ]
    with patch("tools.calls.handle_function_call", return_value=json.dumps({"result": "42"})):
        parent.run_conversation("look this up")
    assert take_capture(parent) is None, "the prediction would replay the whole transcript uncached"


@pytest.mark.parametrize("base_url", [
    "http://127.0.0.1:18434/v1", "http://192.168.1.20:8000/v1", "http://ollama:11434/v1",
])
def test_a_model_on_a_local_server_gets_no_request(provider, monkeypatch, base_url):
    """A local server answers a conversation from one slot or queue. The prediction would hold it
    for up to its timeout, and a message sent meanwhile is read again from the start."""
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    parent.base_url = base_url
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is None


def test_a_provider_that_declares_its_cache_keeps_the_request_on_a_local_address(provider, monkeypatch):
    """An external process is addressed locally while the cache behind it is the hosted API's."""
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    monkeypatch.setattr(prompt_suggestion, "declared_cache_spec", lambda provider, base_url="": "anthropic_spec")
    parent = _local_parent()
    parent.base_url = "http://127.0.0.1:18434/v1"
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is not None


def test_a_later_turn_voids_the_earlier_capture(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    _run_parent_turn(parent, provider)
    stale = parent._prompt_suggestion_capture
    parent._current_turn_id = "a-newer-turn"
    assert stale is not None and take_capture(parent) is None


def test_capture_after_turn_clears_the_previous_turns_capture():
    agent = type("A", (), {"_persist_disabled": True, "_prompt_suggestion_capture": object()})()
    capture_after_turn(agent, [], "t")
    assert agent._prompt_suggestion_capture is None


def _next_turn(parent, user_text, n):
    """One more finished turn whose prompt was ``user_text``; its capture, or None (not predicted)."""
    parent._current_turn_id = f"turn-{n}"
    messages = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "ok"},
                {"role": "user", "content": user_text}, {"role": "assistant", "content": "done"}]
    capture_after_turn(parent, messages, parent._current_turn_id)
    return take_capture(parent)


def test_unused_suggestions_back_off_to_one_turn_in_ten_until_one_is_taken(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    _run_parent_turn(parent, provider)  # a real turn's usage: the cache is warm
    predicted = []
    for n in range(40):
        capture = _next_turn(parent, f"something else {n}", n)
        predicted.append(capture is not None)
        if capture is not None:
            note_published(capture, "run the tests", shown_immediately=True)
    assert predicted == [True] * 20 + ([False] * 9 + [True]) * 2

    assert _next_turn(parent, "Run the tests and the linter", 40) is not None, "taken (extended) resets it"
    assert _next_turn(parent, "something else", 41) is not None


def test_word_prefix_collision_does_not_count_as_taken(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    _run_parent_turn(parent, provider)
    for n in range(20):
        capture = _next_turn(parent, "yesterday's build failed", n)
        if capture is not None:
            note_published(capture, "yes", shown_immediately=True)
    assert _next_turn(parent, "yesterday's build failed", 20) is None, "'yes' is not a prefix of 'yesterday'"


def test_finite_oneshot_turn_leaves_no_capture(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    _run_parent_turn(parent, provider)
    assert take_capture(parent) is None


def test_a_suggestion_that_was_never_published_is_not_a_miss(provider, monkeypatch):
    monkeypatch.setattr(prompt_suggestion, "enabled", lambda: True)
    parent = _local_parent()
    _run_parent_turn(parent, provider)
    assert all(_next_turn(parent, f"other {n}", n) is not None for n in range(30)), "nothing was offered"


_FORK = {"api_mode": "codex_responses", "base_url": "https://api.openai.com/v1"}


@pytest.mark.parametrize("why, fork, kwargs, lowered", [
    ("api.openai.com Responses, a GPT-6 model that reasoned harder", {}, {}, True),
    ("no effort chosen: the model's default is above low", {}, {"reasoning": {"summary": "auto"}}, True),
    ("chat completions: no cache-safe way", {"api_mode": "chat_completions"}, {}, False),
    ("a Responses proxy, not api.openai.com", {"base_url": "https://openrouter.ai/api/v1"}, {}, False),
    ("GPT-5.5 takes no configuration_update", {}, {"model": "gpt-5.5"}, False),
    ("already low", {}, {"reasoning": {"effort": "low"}}, False),
    ("reasoning off", {}, {"reasoning": None}, False),
])
def test_the_prediction_lowers_effort_only_where_the_cached_prefix_survives(why, fork, kwargs, lowered):
    from types import SimpleNamespace

    from agent.side_question_request import _append_effort_update

    prefix = [{"role": "user", "content": "look this up"}, {"role": "user", "content": PROMPT}]
    api_kwargs = {"model": "gpt-6.1-sol", "input": list(prefix), "reasoning": {"effort": "high", "summary": "auto"},
                  **kwargs}
    reasoning_before = api_kwargs["reasoning"]
    assert _append_effort_update(SimpleNamespace(**{**_FORK, **fork}), api_kwargs, "low") is lowered, why
    assert api_kwargs["input"][:2] == prefix and api_kwargs["reasoning"] == reasoning_before, "prefix untouched"
    assert api_kwargs["input"][2:] == ([{"type": "configuration_update", "reasoning": {"effort": "low"}}]
                                       if lowered else [])


def test_skip_cache_write_drops_only_the_trailing_prediction_breakpoint():
    prefix_msg = {"role": "assistant", "content": [{"type": "text", "text": "done", "cache_control": {"type": "ephemeral"}}]}
    tail_msg = {"role": "user", "content": [{"type": "text", "text": PROMPT, "cache_control": {"type": "ephemeral"}}]}
    api_kwargs = {"messages": [prefix_msg, tail_msg]}

    assert _strip_trailing_cache_control(api_kwargs) is True
    assert "cache_control" in api_kwargs["messages"][0]["content"][0], "prefix cache marker preserved"
    assert "cache_control" not in api_kwargs["messages"][1]["content"][0], "throwaway tail unmarked"


@pytest.mark.parametrize("raw, expected", [
    ("run the tests", "run the tests"),
    ('"commit and push it"', "commit and push it"),
    ("Suggestion: open a PR", "open a PR"),
    ("yes", "yes"),
    ("/compress", None),  # fork rejects leading slash commands
    ("  NONE ", None),
    ("None.", None),
    ("", None),
    (None, None),
    ("line one\nline two", None),
    ("x " * 20, None),
    ("a" * 121, None),
    ("I'll run the tests now", None),
    ("Let me check the logs", None),
    ("Here's the diff", None),
    ("You can run pytest", None),
    ("[Background process 12 finished]", None),
    ("**run the tests**", None),
    ("look this up", None),  # the user's last message again
    ("LOOK THIS UP", None),
])
def test_clean_suggestion(raw, expected):
    messages = [{"role": "user", "content": "look this up"}, {"role": "assistant", "content": "Found it."}]
    assert clean_suggestion(raw, messages) == expected
