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
    monkeypatch.setattr("agent.allowance.anthropic.anthropic_usage_token", lambda: current_token[0])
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


def test_fast_mode_skips_cross_session_cache_when_credential_identity_missing(tmp_path, monkeypatch):
    """Without credential_id or api_key, credit refusal keeps per-agent fallback without caching across accounts."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    fast_mode.clear_fast_mode_credit_refusal_cache()

    anon1 = _make_agent(api_key="", cred_id="")
    kwargs = {"model": anon1.model, "extra_body": {"speed": "fast"}}
    retry, _ = recover_before_classification(
        anon1, _FastCredits429(), messages=[], api_messages=[], api_kwargs=kwargs, active_system_prompt="sys"
    )
    assert retry is True
    assert fast_mode.effective_request_overrides(anon1) == {}

    # A second anonymous agent instance is NOT suppressed across sessions.
    anon2 = _make_agent(api_key="", cred_id="")
    assert fast_mode.effective_request_overrides(anon2) == {"speed": "fast"}


def test_account_usage_readonly_backoff_never_calls_pool_select_and_isolates_identities(tmp_path, monkeypatch):
    """401 backoff inspects credential pools strictly via entries() (never select()) and keeps
    distinct identity_id slots independent."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    account_usage.clear_account_usage_auth_backoff()

    entry_a = SimpleNamespace(id="acct-a", runtime_api_key="sk-ant-oat01-aaa", last_status="active")
    entry_b = SimpleNamespace(id="acct-b", runtime_api_key="sk-ant-oat01-bbb", last_status="active")

    class _ReadOnlyPool:
        _current_id = "acct-a"

        def entries(self):
            return [entry_a, entry_b]

        def select(self, *args, **kwargs):
            raise AssertionError("pool.select() must never be called by usage backoff inspection")

    from agent import credential_pool
    monkeypatch.setattr(credential_pool, "load_pool", lambda _provider: _ReadOnlyPool())
    monkeypatch.setattr(account_usage, "_read_codex_tokens", lambda *a, **k: (_ for _ in ()).throw(
        account_usage.AuthError("no singleton", provider="openai-codex", code="missing")
    ))

    calls: list[tuple[str, str | None]] = []

    def _fake_codex_ro(base_url, api_key, _attempt=None):
        token = api_key or entry_a.runtime_api_key
        calls.append(("codex", token))
        if token == entry_a.runtime_api_key:
            req = httpx.Request("GET", "https://chatgpt.com/backend-api/wham/usage")
            resp = httpx.Response(401, request=req)
            raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)
        return account_usage.AccountUsageSnapshot(
            provider="openai-codex",
            source="usage_api",
            fetched_at=account_usage._utc_now(),
            windows=(account_usage.AccountUsageWindow(label="Session", used_percent=12.0),),
        )

    monkeypatch.setitem(account_usage._READ_ONLY_USAGE_FETCHERS, "openai-codex", _fake_codex_ro)

    # 1) acct-a hits 401 -> halted on subsequent poll without touching pool.select().
    assert account_usage.fetch_account_usage("openai-codex", read_only=True, identity_id="acct-a") is None
    assert account_usage.fetch_account_usage("openai-codex", read_only=True, identity_id="acct-a") is None
    assert len(calls) == 1

    # 2) acct-b has an independent identity_id slot and fingerprint -> still polls normally!
    snap_b = account_usage.fetch_account_usage(
        "openai-codex", api_key=entry_b.runtime_api_key, read_only=True, identity_id="acct-b"
    )
    assert snap_b is not None and snap_b.windows[0].used_percent == 12.0
    assert len(calls) == 2


def test_account_usage_token_refreshed_during_failed_fetch_is_not_halted(tmp_path, monkeypatch):
    """If a credential refreshes during a fetch that still returns 401, the newly refreshed token
    is NOT falsely placed in 401 backoff."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    account_usage.clear_account_usage_auth_backoff()

    current_token = ["sk-ant-oat01-old"]
    attempts: list[str] = []

    monkeypatch.setattr(account_usage, "resolve_anthropic_token", lambda: current_token[0])
    monkeypatch.setattr(account_usage, "_refresh_anthropic_usage_token", lambda _stale: None)

    def _fake_payload(token: str) -> dict:
        attempts.append(token)
        if len(attempts) == 1:
            # Simulate a refresh updating the stored token while this attempt failed with 401.
            current_token[0] = "sk-ant-oat01-fresh"
            req = httpx.Request("GET", "https://api.anthropic.com/api/oauth/usage")
            resp = httpx.Response(401, request=req)
            raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)
        return {"five_hour": {"utilization": 0.15, "resets_at": "2026-12-20T00:00:00Z"}}

    monkeypatch.setattr(account_usage, "_get_anthropic_usage_payload", _fake_payload)

    assert account_usage.fetch_account_usage("anthropic") is None
    # Next poll with the freshly refreshed token MUST run (not halted!).
    snap = account_usage.fetch_account_usage("anthropic")
    assert snap is not None and snap.windows[0].used_percent == 15.0
    assert attempts == ["sk-ant-oat01-old", "sk-ant-oat01-fresh"]
