"""Tests for bounded-TTL Anthropic fast-mode credit refusal cache and 401 account_usage poll halt."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx

from agent import account_usage, account_usage_cache, fast_mode
from agent.turn_recovery import recover_before_classification


class _FastCredits429(Exception):
    def __init__(self, message: str = "Usage credits are required for fast mode."):
        super().__init__(f"HTTP 429: {message}")
        self.status_code = 429
        self.body = {"type": "error", "error": {"type": "rate_limit_error", "message": message}}
        self.response = SimpleNamespace(headers={"retry-after": "0"})


def _make_agent(*, model="claude-opus-5-5", api_key="sk-ant-oat01-aaa", cred_id="acct-a"):
    return SimpleNamespace(
        model=model,
        provider="anthropic",
        api_mode="anthropic_messages",
        base_url="https://api.anthropic.com",
        _anthropic_base_url="https://api.anthropic.com",
        api_key=api_key,
        _active_credential_id=cred_id,
        service_tier="priority",
        request_overrides={"speed": "fast"},
        log_prefix="",
        _fast_mode_unavailable_models=set(),
        _vprint=lambda *a, **k: None,
        _emit_warning=lambda _msg: None,
    )


def test_fast_mode_credit_refusal_suppresses_repeat_429s_within_ttl_and_resumes_after_expiry(tmp_path, monkeypatch):
    """Scoped credit-refusal cache strips speed for new sessions within TTL, isolates other
    credentials/models, expires after TTL, and keeps the original agent's per-session fallback."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    fast_mode.clear_fast_mode_credit_refusal_cache()
    clock = [1000.0]
    monkeypatch.setattr(fast_mode.time, "monotonic", lambda: clock[0])

    agent1 = _make_agent(cred_id="acct-a")
    kwargs = {"model": agent1.model, "extra_body": {"speed": "fast"}}
    retry, prompt = recover_before_classification(
        agent1, _FastCredits429(), messages=[], api_messages=[], api_kwargs=kwargs, active_system_prompt="sys"
    )
    assert (retry, prompt) == (True, "sys")
    assert fast_mode.effective_request_overrides(agent1) == {}

    # New agent instance on the SAME account + model within TTL skips fast speed (no repeat 429).
    agent2 = _make_agent(cred_id="acct-a")
    assert fast_mode.effective_request_overrides(agent2) == {}

    # Different credential or different model is NOT suppressed.
    other_cred_agent = _make_agent(cred_id="acct-b", api_key="sk-ant-oat01-bbb")
    assert fast_mode.effective_request_overrides(other_cred_agent) == {"speed": "fast"}
    other_model_agent = _make_agent(model="claude-sonnet-5", cred_id="acct-a")
    assert fast_mode.effective_request_overrides(other_model_agent) == {"speed": "fast"}

    # Advance past TTL: fresh sessions re-probe fast mode, while agent1 keeps its session fallback.
    clock[0] += fast_mode.FAST_MODE_CREDIT_REFUSAL_TTL_SECONDS + 1.0
    agent3 = _make_agent(cred_id="acct-a")
    assert fast_mode.effective_request_overrides(agent3) == {"speed": "fast"}
    assert fast_mode.effective_request_overrides(agent1) == {}
    fast_mode.clear_fast_mode_credit_refusal_cache()


def test_account_usage_halts_repeated_401_polls_until_credential_refresh_while_retaining_cache(
    tmp_path, monkeypatch, caplog
):
    """After HTTP 401 on an unchanged credential, fetch_account_usage stops polling the upstream
    endpoint and retains the stale cached snapshot until the credential refreshes."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    account_usage.clear_account_usage_auth_backoff()

    current_token = ["sk-ant-oat01-token-v1"]
    calls: list[str] = []

    monkeypatch.setattr(account_usage, "resolve_anthropic_token", lambda: current_token[0])
    monkeypatch.setattr(account_usage, "_refresh_anthropic_usage_token", lambda _stale: None)

    def _fake_get_payload(token: str) -> dict:
        calls.append(token)
        if token == "sk-ant-oat01-token-v1" and len(calls) == 1:
            return {"five_hour": {"utilization": 0.25, "resets_at": "2026-12-20T00:00:00Z"}}
        if token == "sk-ant-oat01-token-v1":
            req = httpx.Request("GET", "https://api.anthropic.com/api/oauth/usage")
            resp = httpx.Response(401, request=req)
            raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)
        return {"five_hour": {"utilization": 0.10, "resets_at": "2026-12-20T05:00:00Z"}}

    monkeypatch.setattr(account_usage, "_get_anthropic_usage_payload", _fake_get_payload)

    # 1) Initial healthy fetch populates cache.
    snap1 = account_usage.fetch_account_usage("anthropic")
    assert snap1 is not None and snap1.windows[0].used_percent == 25.0
    assert len(calls) == 1

    # 2) Credential expires -> HTTP 401 recorded once; stale cache remains intact.
    with caplog.at_level(logging.WARNING, logger="agent.account_usage"):
        snap2 = account_usage.fetch_account_usage("anthropic")
    assert snap2 is None
    assert len(calls) == 2
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert account_usage_cache.cached_account_usage("anthropic") is snap1

    # 3) Repeated polls with the SAME unchanged credential make ZERO HTTP calls and retain stale display.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agent.account_usage"):
        snap3 = account_usage.fetch_account_usage("anthropic")
        snap4 = account_usage.fetch_account_usage("anthropic")
    assert len(calls) == 2, "Repeated 401 polls must be halted until credential refresh"
    assert snap3 is snap1 and snap4 is snap1
    assert account_usage_cache.cached_account_usage("anthropic") is snap1
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

    # 4) Credential refreshes -> polling immediately resumes and updates cache.
    current_token[0] = "sk-ant-oat01-token-v2"
    snap5 = account_usage.fetch_account_usage("anthropic")
    assert len(calls) == 3 and calls[-1] == "sk-ant-oat01-token-v2"
    assert snap5 is not None and snap5.windows[0].used_percent == 10.0
    assert account_usage_cache.cached_account_usage("anthropic") is snap5
