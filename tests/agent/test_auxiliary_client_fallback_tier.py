"""Contract tests for route-aware auxiliary extra_body projection (service_tier stripping)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import agent.auxiliary_client as aux
from agent.auxiliary_extra_body import project_extra_body_for_destination


def _fake_completion(text: str = "summary ok"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, role="assistant", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


class _RecordingSyncClient:
    def __init__(self, *, provider: str, base_url: str, fail_exc: Exception | None = None):
        self.base_url = base_url
        self._hermes_provider = provider
        self.calls: list[dict] = []
        self._fail_exc = fail_exc
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._fail_exc is not None:
            raise self._fail_exc
        return _fake_completion()


class _RecordingAsyncClient:
    def __init__(self, *, provider: str, base_url: str, fail_exc: Exception | None = None):
        self.base_url = base_url
        self._hermes_provider = provider
        self.calls: list[dict] = []
        self._fail_exc = fail_exc
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._fail_exc is not None:
            raise self._fail_exc
        return _fake_completion()


def test_project_extra_body_strips_service_tier_only_on_cross_provider():
    raw = {"service_tier": "ultrafast", "custom_tag": "keep-me"}
    # Cross-provider: openai-codex -> anthropic strips service_tier, keeps generic keys.
    cross = project_extra_body_for_destination(
        raw, primary_provider="openai-codex", destination_provider="fallback_chain[0](anthropic)",
    )
    assert "service_tier" not in cross
    assert cross["custom_tag"] == "keep-me"

    # Same-provider fallback: openai-codex -> codex preserves service_tier.
    same = project_extra_body_for_destination(
        raw, primary_provider="openai-codex", destination_provider="fallback_chain[0](codex)",
    )
    assert same["service_tier"] == "ultrafast"
    assert same["custom_tag"] == "keep-me"

    # Explicit destination_extra_body overrides on cross-provider fallback.
    override = project_extra_body_for_destination(
        raw,
        primary_provider="openai-codex",
        destination_provider="anthropic",
        destination_extra_body={"service_tier": "standard"},
    )
    assert override["service_tier"] == "standard"


@pytest.mark.parametrize("async_mode", [False, True])
def test_prepare_aux_request_strips_service_tier_on_prerequest_cross_provider_reroute(monkeypatch, async_mode):
    """When compaction is configured for openai-codex with service_tier: ultrafast and
    primary is unavailable pre-request, rerouting onto anthropic strips service_tier on
    BOTH sync and async initial calls."""
    task_cfg = {
        "provider": "openai-codex",
        "model": "gpt-5.4-mini",
        "extra_body": {"service_tier": "ultrafast"},
        "fallback_chain": [{"provider": "anthropic", "model": "claude-haiku-4-5"}],
    }
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: dict(task_cfg))
    monkeypatch.setattr(
        aux,
        "_resolve_task_provider_model",
        lambda *_a, **_kw: ("openai-codex", "gpt-5.4-mini", None, None, None),
    )

    fb_client = _RecordingAsyncClient(provider="anthropic", base_url="https://api.anthropic.com") if async_mode else _RecordingSyncClient(provider="anthropic", base_url="https://api.anthropic.com")
    monkeypatch.setattr(aux, "_get_cached_client", lambda *_a, **_kw: (None, None))
    monkeypatch.setattr(
        aux,
        "_try_configured_fallback_for_unavailable_client",
        lambda _task, _explicit: (fb_client, "claude-haiku-4-5", "fallback_chain[0](anthropic)"),
    )
    monkeypatch.setattr(aux, "_to_async_client", lambda c, m, **_kw: (c, m))

    req = aux._prepare_aux_request(
        "compression",
        provider=None,
        model=None,
        base_url=None,
        api_key=None,
        main_runtime={},
        messages=[{"role": "user", "content": "compress this"}],
        temperature=0.0,
        max_tokens=None,
        tools=None,
        timeout=30.0,
        extra_body=None,
        reasoning_config=None,
        extra_headers=None,
        api_mode=None,
        route_info=None,
        async_mode=async_mode,
        fallback=True,
    )
    assert "service_tier" not in req.effective_extra_body
    sent_extra = req.kwargs.get("extra_body") or {}
    assert "service_tier" not in sent_extra


def test_fallback_candidate_and_rebuild_strip_service_tier_cross_provider_and_preserve_same_provider(monkeypatch):
    """Mid-request fallback onto Anthropic (and its credential-refreshed rebuild) strips
    Codex service_tier; same-provider Codex fallback preserves service_tier."""
    task_cfg = {
        "provider": "openai-codex",
        "model": "gpt-5.4-mini",
        "extra_body": {"service_tier": "ultrafast"},
        "fallback_chain": [
            {"provider": "anthropic", "model": "claude-haiku-4-5"},
            {"provider": "openai-codex", "model": "gpt-5.4"},
        ],
    }
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: dict(task_cfg))

    # 1. Cross-provider fallback (openai-codex -> anthropic) + credential-refresh rebuild
    anth_client = _RecordingSyncClient(provider="anthropic", base_url="https://api.anthropic.com")
    dest_anth, kw_anth, rebuild_anth = aux._plan_fallback_candidate(
        anth_client,
        "claude-haiku-4-5",
        "fallback_chain[0](anthropic)",
        task="compression",
        effective_timeout=30.0,
        apply_fast_lane=True,
        messages=[{"role": "user", "content": "compress"}],
        tools=None,
        temperature=0.0,
        max_tokens=None,
        effective_extra_body={"service_tier": "ultrafast"},
        reasoning_config=None,
        primary_provider="openai-codex",
    )
    assert dest_anth.provider == "anthropic"
    assert "service_tier" not in (kw_anth.get("extra_body") or {})

    _retry_dest, retry_kw = rebuild_anth("anthropic", anth_client, "claude-haiku-4-5")
    assert "service_tier" not in (retry_kw.get("extra_body") or {})

    # 2. Same-provider fallback (openai-codex -> openai-codex) preserves service_tier
    codex_client = _RecordingSyncClient(provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex")
    dest_codex, kw_codex, rebuild_codex = aux._plan_fallback_candidate(
        codex_client,
        "gpt-5.4",
        "fallback_chain[1](openai-codex)",
        task="compression",
        effective_timeout=30.0,
        apply_fast_lane=True,
        messages=[{"role": "user", "content": "compress"}],
        tools=None,
        temperature=0.0,
        max_tokens=None,
        effective_extra_body={"service_tier": "ultrafast"},
        reasoning_config=None,
        primary_provider="openai-codex",
    )
    assert dest_codex.provider == "openai-codex"
    assert (kw_codex.get("extra_body") or {}).get("service_tier") == "ultrafast"

    _retry_codex_dest, retry_codex_kw = rebuild_codex("openai-codex", codex_client, "gpt-5.4")
    assert (retry_codex_kw.get("extra_body") or {}).get("service_tier") == "ultrafast"


@pytest.mark.asyncio
async def test_async_fallback_candidate_strips_service_tier_on_cross_provider(monkeypatch):
    task_cfg = {
        "provider": "openai-codex",
        "model": "gpt-5.4-mini",
        "extra_body": {"service_tier": "ultrafast"},
        "fallback_chain": [{"provider": "anthropic", "model": "claude-haiku-4-5"}],
    }
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: dict(task_cfg))

    anth_async = _RecordingAsyncClient(provider="anthropic", base_url="https://api.anthropic.com")
    resp = await aux._call_fallback_candidate_async(
        anth_async,
        "claude-haiku-4-5",
        "fallback_chain[0](anthropic)",
        task="compression",
        messages=[{"role": "user", "content": "compress"}],
        temperature=0.0,
        max_tokens=None,
        tools=None,
        effective_timeout=30.0,
        effective_extra_body={"service_tier": "ultrafast"},
        reasoning_config=None,
        classify_as="anthropic",
        primary_provider="openai-codex",
    )
    assert resp is not None
    assert len(anth_async.calls) == 1
    assert "service_tier" not in (anth_async.calls[0].get("extra_body") or {})
