"""Contract tests for atomic OAuth/CLI provider resolution and provenance-guarded overlays."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hermes_cli.auth import AuthError, ProviderConfig
import hermes_cli.runtime_provider as rp


def test_empty_oauth_external_pool_raises_credentials_exhausted_and_walks_fallback(monkeypatch, tmp_path):
    """An explicitly requested oauth_external provider with an empty pool must raise
    AuthError(code="credentials_exhausted") so resolve_runtime_with_fallback walks
    configured fallback_providers with a notice rather than silently picking OpenRouter."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-should-not-win")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fallback-secret")

    oauth_cfg = ProviderConfig(
        id="acme-oauth",
        name="Acme OAuth",
        auth_type="oauth_external",
        inference_base_url="https://api.acme-oauth.example/v1",
    )
    monkeypatch.setitem(rp.PROVIDER_REGISTRY, "acme-oauth", oauth_cfg)
    monkeypatch.setattr(rp, "load_pool", lambda _provider: None)
    monkeypatch.setattr(rp, "_get_model_config", lambda: {"provider": "acme-oauth", "default": "acme-pro"})

    with pytest.raises(AuthError) as excinfo:
        rp.resolve_runtime_provider(requested="acme-oauth", target_model="acme-pro")
    assert excinfo.value.code == "credentials_exhausted"
    assert excinfo.value.provider == "acme-oauth"

    config = {
        "model": {"provider": "acme-oauth", "default": "acme-pro"},
        "fallback_providers": [{"provider": "anthropic", "model": "claude-sonnet-4-5"}],
    }
    runtime, fb_entry = rp.resolve_runtime_with_fallback(
        config, requested="acme-oauth", target_model="acme-pro",
    )
    assert fb_entry is not None
    assert fb_entry["provider"] == "anthropic"
    assert runtime["provider"] == "anthropic"
    assert runtime["api_key"] == "sk-ant-fallback-secret"
    assert runtime.get("provider") != "openrouter"


def test_auto_discovery_still_falls_through_to_openrouter_when_available(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-auto-key")
    monkeypatch.setattr(rp, "load_pool", lambda _provider: None)
    monkeypatch.setattr(rp, "resolve_provider", lambda *_a, **_kw: "openrouter")
    monkeypatch.setattr(rp, "_get_model_config", lambda: {"provider": "auto"})

    runtime = rp.resolve_runtime_provider(requested="auto")
    assert runtime["provider"] == "openrouter"
    assert runtime["api_key"] == "sk-or-auto-key"
    assert "_terminal_openrouter_fallback" not in runtime


def test_tui_agent_factory_provenance_guard_skips_foreign_overlay_on_openrouter_fallthrough(monkeypatch):
    """Mismatched terminal OpenRouter fallback must never inherit a different requested provider's
    stored base_url, api_mode, or api_key; named custom and alias resumes stay intact."""
    import tui_gateway.agent_factory as af

    # 1. Terminal OpenRouter fallthrough for a DIFFERENT requested provider -> skip stored overlays.
    monkeypatch.setattr(
        af,
        "_resolve_runtime_with_fallback",
        lambda _kw: SimpleNamespace(
            used_fallback=False,
            selected_model=None,
            runtime={
                "provider": "openrouter",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key": "sk-or-live",
                "api_mode": "chat_completions",
                "source": "env/config",
                "_terminal_openrouter_fallback": True,
            },
        ),
    )
    model, runtime = af._resolve_agent_model_runtime(
        {
            "model": "gpt-5.4",
            "provider": "openai-codex",
            "base_url": "https://chatgpt.com/backend-api/codex",
            "api_mode": "codex_responses",
            "api_key": "sk-foreign-key",
        },
        None,
    )
    assert model == "gpt-5.4"
    assert runtime["provider"] == "openrouter"
    assert runtime["base_url"] == "https://openrouter.ai/api/v1"
    assert runtime["api_mode"] == "chat_completions"
    assert runtime["api_key"] == "sk-or-live"

    # 2. Named custom provider resume (resolved provider == "custom") -> preserves stored base_url!
    monkeypatch.setattr(
        af,
        "_resolve_runtime_with_fallback",
        lambda _kw: SimpleNamespace(
            used_fallback=False,
            selected_model=None,
            runtime={
                "provider": "custom",
                "base_url": "https://default.custom.example/v1",
                "api_key": "sk-custom-live",
                "api_mode": "chat_completions",
                "source": "custom-provider",
            },
        ),
    )
    model2, runtime2 = af._resolve_agent_model_runtime(
        {
            "model": "custom-model",
            "provider": "custom:mybox",
            "base_url": "https://mybox.internal/v1",
            "api_mode": "chat_completions",
        },
        None,
    )
    assert model2 == "custom-model"
    assert runtime2["provider"] == "custom"
    assert runtime2["base_url"] == "https://mybox.internal/v1"

    # 3. Direct alias resume ("openai" -> resolved provider "custom") -> preserves stored route!
    monkeypatch.setattr(
        af,
        "_resolve_runtime_with_fallback",
        lambda _kw: SimpleNamespace(
            used_fallback=False,
            selected_model=None,
            runtime={
                "provider": "custom",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-openai-live",
                "api_mode": "chat_completions",
                "source": "env/config",
            },
        ),
    )
    model3, runtime3 = af._resolve_agent_model_runtime(
        {
            "model": "gpt-5",
            "provider": "openai",
            "base_url": "https://proxy.openai.internal/v1",
            "api_mode": "chat_completions",
        },
        None,
    )
    assert model3 == "gpt-5"
    assert runtime3["base_url"] == "https://proxy.openai.internal/v1"


def test_cli_restore_session_model_atomic_on_credential_failure_and_switch_error(monkeypatch):
    """CLI _restore_session_model must resolve the full tuple atomically before switch_model;
    on credential failure or switch failure, leave the prior active tuple intact and never send
    ambient credentials to the new target."""
    import cli as cli_mod

    switch_calls = []

    class _RecordingAgent:
        def __init__(self, *, fail: bool = False):
            self._fail = fail

        def switch_model(self, **kwargs):
            switch_calls.append(kwargs)
            if self._fail:
                raise RuntimeError("switch exploded")
            return True

    def _make_cli(agent):
        stub = object.__new__(cli_mod.HermesCLI)
        stub.model = "claude-opus-4"
        stub.provider = "anthropic"
        stub.requested_provider = "anthropic"
        stub.base_url = "https://api.anthropic.com"
        stub.api_mode = "anthropic_messages"
        stub.api_key = "sk-ant-ambient-secret"
        stub._credential_pool = "anthropic-pool"
        stub._explicit_api_key = None
        stub._explicit_base_url = None
        stub.agent = agent
        stub._console_print = lambda _s: None
        return stub

    session_meta = {
        "model": "gpt-5.4",
        "model_config": json.dumps({
            "gateway_runtime": {
                "provider": "openai-codex",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "api_mode": "codex_responses",
            }
        }),
    }

    # Case A: resolve_runtime_provider raises AuthError -> abort cleanly, prior active tuple intact.
    monkeypatch.setattr(
        rp,
        "resolve_runtime_provider",
        lambda **_kw: (_ for _ in ()).throw(AuthError("expired", provider="openai-codex", code="credentials_exhausted")),
    )
    cli_a = _make_cli(_RecordingAgent())
    cli_a._restore_session_model(session_meta, quiet=True)
    assert switch_calls == []
    assert cli_a.model == "claude-opus-4"
    assert cli_a.provider == "anthropic"
    assert cli_a.base_url == "https://api.anthropic.com"
    assert cli_a.api_mode == "anthropic_messages"
    assert cli_a.api_key == "sk-ant-ambient-secret"
    assert cli_a._credential_pool == "anthropic-pool"

    # Case B: resolve_runtime_provider returns mismatched terminal OpenRouter -> abort cleanly.
    monkeypatch.setattr(
        rp,
        "resolve_runtime_provider",
        lambda **_kw: {
            "provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-leaked",
            "api_mode": "chat_completions",
            "source": "env/config",
            "_terminal_openrouter_fallback": True,
        },
    )
    cli_b = _make_cli(_RecordingAgent())
    cli_b._restore_session_model(session_meta, quiet=True)
    assert switch_calls == []
    assert cli_b.provider == "anthropic"
    assert cli_b.api_key == "sk-ant-ambient-secret"

    # Case C: resolve succeeds with new credentials, but agent.switch_model raises -> prior tuple intact.
    monkeypatch.setattr(
        rp,
        "resolve_runtime_provider",
        lambda **_kw: {
            "provider": "openai-codex",
            "base_url": "https://chatgpt.com/backend-api/codex",
            "api_key": "codex-fresh-token",
            "api_mode": "codex_responses",
            "credential_pool": "codex-pool",
        },
    )
    cli_c = _make_cli(_RecordingAgent(fail=True))
    cli_c._restore_session_model(session_meta, quiet=True)
    assert len(switch_calls) == 1
    assert switch_calls[0]["api_key"] == "codex-fresh-token"
    assert cli_c.model == "claude-opus-4"
    assert cli_c.provider == "anthropic"
    assert cli_c.api_key == "sk-ant-ambient-secret"
    assert cli_c._credential_pool == "anthropic-pool"

    # Case D: startup --resume (agent is None) on resolution failure -> ambient credentials cleared, never leaked.
    monkeypatch.setattr(
        rp,
        "resolve_runtime_provider",
        lambda **_kw: (_ for _ in ()).throw(AuthError("expired", provider="openai-codex", code="credentials_exhausted")),
    )
    cli_d = _make_cli(None)
    cli_d._restore_session_model(session_meta, quiet=True)
    assert cli_d.provider == "openai-codex"
    assert cli_d.api_key == ""
    assert cli_d._credential_pool is None
