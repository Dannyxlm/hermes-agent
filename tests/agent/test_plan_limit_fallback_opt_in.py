"""Opt-in ``fallback.on_plan_limit``: a subscription plan's spent allowance (a non-retryable
rate-limit/billing verdict whose provider hook declined fallback, e.g. the Google AI Ultra plan's
monthly third-party allowance 429, or its lapsed-plan 403) walks the user's configured
``fallback_providers`` chain instead of ending the turn. Off by default, the hook's opt-out stays binding; deterministic failures a hook
declined (format errors) stay vetoed even when the key is on."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest

import providers
from providers.base import ProviderProfile

from agent.error_classifier import FailoverReason, classify_api_error

ULTRA_MSG = (
    "You've reached your monthly Google AI Ultra allowance in third-party apps. "
    "Use a Gemini API key (https://aistudio.google.com/apikey) or wait for it to reset."
)


def _plan_hook(error, *, status_code, error_code, message, body, model):
    # The verdict shape the google plugin's ``classify_profile_api_error`` returns for kind=allowance_limit.
    if status_code == 429:
        return {"reason": "rate_limit", "retryable": False, "should_rotate_credential": False,
                "should_fallback": False,
                "error_context": {"google_error_kind": "allowance_limit", "pool": "google-ai-ultra-monthly"}}
    if status_code == 403:
        # The plugin's plan-not-eligible verdict (a lapsed plan): billing, opted out of fallback.
        return {"reason": "billing", "retryable": False, "should_fallback": False,
                "error_context": {"google_error_kind": "not_entitled"}}
    if status_code == 400:
        return {"reason": "format_error", "retryable": False, "should_fallback": False}
    return None


@pytest.fixture
def plan_provider():
    providers.register_provider(ProviderProfile(name="example-plan", auth_type="oauth_external",
                                                base_url="https://example.invalid/v1", classify_api_error=_plan_hook))
    yield "example-plan"
    providers._REGISTRY.pop("example-plan", None)
    providers._PROVIDER_LIST_CACHE = None


def _error(status: int, message: str) -> openai.APIStatusError:
    body = {"error": {"message": message, "code": status}}
    resp = httpx.Response(status, json=body, request=httpx.Request("POST", "https://example.invalid/v1/chat"))
    return openai.APIStatusError(message, response=resp, body=body)


class _Agent:
    log_prefix = ""
    verbose = False
    provider = "example-plan"
    model = "plan-model"
    base_url = "https://example.invalid/v1"
    _fallback_chain = [object()]
    _fallback_index = 0
    _credential_pool = None

    def __init__(self):
        self.activated: list[object] = []

    def _has_pending_fallback(self):
        return True

    def _try_activate_fallback(self, **kwargs):
        self.activated.append(kwargs.get("reason"))
        return True

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def _settle(provider: str, status: int, message: str, config: dict):
    from agent.turn_api_error import settle_unrecovered_error

    agent = _Agent()
    err = _error(status, message)
    classified = classify_api_error(err, provider=provider, model=agent.model)
    retry = SimpleNamespace(image_shrink_retry_attempted=False, reasoning_mandatory_retry_visit=None,
                            provider_stale_refresh_attempted=True, primary_recovery_attempted=False,
                            restart_with_redirected_messages=False)
    terminal = {"final_response": None, "terminal": True}
    with patch("hermes_cli.config.load_config", lambda *a, **k: config), patch(
        "hermes_cli.config.load_config_readonly", lambda *a, **k: config
    ), patch("agent.conversation_loop._credential_refresh_profile", lambda a: None), patch(
        "agent.conversation_loop._arm_fallback_restart", lambda agent, msgs, prompt, retry: prompt
    ), patch("agent.turn_api_error.settle_delivered_partial", lambda *a, **k: False), patch(
        "agent.turn_api_error.nonretryable_client_error_result", lambda *a, **k: terminal
    ), patch("agent.fallback_cooldown._mark_entitlement_rejected_model", lambda *a, **k: None):
        verdict = settle_unrecovered_error(
            agent, api_error=err, classified=classified, _retry=retry, status_code=status, error_msg=str(err),
            is_context_length_error=False, is_rate_limited=classified.reason == FailoverReason.rate_limit,
            _is_zai_coding_overload=False, _provider=provider, _base=agent.base_url, _model=agent.model,
            messages=[], api_messages=[], api_kwargs={}, active_system_prompt="", conversation_history=None,
            approx_tokens=10, retry_count=0, max_retries=3, compression_attempts=0, api_call_count=1,
        )
    return agent, classified, verdict


def test_spent_plan_allowance_walks_the_chain_when_opted_in(plan_provider):
    agent, classified, verdict = _settle(plan_provider, 429, ULTRA_MSG, {"fallback": {"on_plan_limit": True}})
    assert (classified.reason, classified.retryable, classified.should_fallback) == (FailoverReason.rate_limit, False, False)
    assert agent.activated == [FailoverReason.rate_limit]
    assert verdict.action == "break"


@pytest.mark.parametrize("config", [{}, {"fallback": {"on_plan_limit": False}}])
def test_plan_hook_opt_out_stays_binding_by_default(plan_provider, config):
    agent, _, verdict = _settle(plan_provider, 429, ULTRA_MSG, config)
    assert agent.activated == []
    assert verdict.action == "return"


def test_lapsed_plan_billing_verdict_walks_the_chain_when_opted_in(plan_provider):
    agent, classified, verdict = _settle(plan_provider, 403, "plan not eligible", {"fallback": {"on_plan_limit": True}})
    assert (classified.reason, classified.should_fallback) == (FailoverReason.billing, False)
    assert agent.activated == [FailoverReason.billing]
    assert verdict.action == "break"


def test_opt_in_does_not_override_a_hook_declined_deterministic_failure(plan_provider):
    agent, classified, verdict = _settle(plan_provider, 400, "bad argument", {"fallback": {"on_plan_limit": True}})
    assert classified.reason == FailoverReason.format_error
    assert agent.activated == []
    assert verdict.action == "return"
