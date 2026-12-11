"""``_try_refresh_anthropic_client_credentials`` must keep failure attribution on the account
that is actually on the wire.

The pre-request refresh once swapped ``_anthropic_api_key`` to whatever the global resolver
returned (another pooled account, an env token) while ``api_key`` and ``_credential_pool_entry_id``
stayed on the old account, so the next 4xx was blamed on -- and benched -- the wrong credential.
A pool-bound agent now renews only its own row (upstream's bound-pool refresh), so the resolver's
other accounts never reach the wire; when the bound row's token does change, key and attribution
move together. An unbound agent still follows the resolver.
"""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from agent.credential_pool import CredentialPool, PooledCredential
from run_agent import AIAgent

PRIMARY = "fixture-token-primary-max"
SECONDARY = "fixture-token-secondary-pro"


def _pool():
    entries = [
        PooledCredential.from_dict("anthropic", dict(
            id="primary1", label="PRIMARY-ANT", source="manual:hermes_pkce", auth_type="oauth",
            access_token=PRIMARY, refresh_token="r-primary", priority=0)),
        PooledCredential.from_dict("anthropic", dict(
            id="secondary0001", label="SECONDARY-ANT", source="manual:hermes_pkce", auth_type="oauth",
            access_token=SECONDARY, refresh_token="r-secondary", priority=1)),
    ]
    return CredentialPool("anthropic", entries)


@pytest.fixture
def agent():
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        a.client = MagicMock()
    a.api_mode = "anthropic_messages"
    a.provider = "anthropic"
    a._anthropic_base_url = "https://api.anthropic.com"
    a._anthropic_client = MagicMock()
    a._is_anthropic_oauth = True
    pool = _pool()
    pool.set_current("primary1")
    a._credential_pool = pool
    a._credential_pool_entry_id = "primary1"
    a.api_key = a._anthropic_api_key = PRIMARY
    return a


def test_resolver_answer_for_another_account_leaves_a_bound_agent_on_its_row(agent):
    """A pool-bound agent renews only its own row (upstream's bound-pool refresh): the global resolver's
    answer for another pooled account never goes on the wire, so wire key and attribution stay together."""
    resolver = MagicMock(return_value=SECONDARY)
    with (
        patch("agent.anthropic_credentials.resolve_anthropic_token", resolver),
        patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()),
    ):
        assert agent._try_refresh_anthropic_client_credentials() is False

    resolver.assert_not_called()
    assert agent._anthropic_api_key == agent.api_key == PRIMARY
    assert agent._credential_pool_entry_id == "primary1"
    assert agent._credential_pool.current().id == "primary1"


def test_bound_row_renewed_in_the_pool_moves_wire_key_and_attribution_together(agent):
    """The bound row's token rotated in the pool: the refresh adopts it, and ``api_key`` and the entry id
    follow the wire token, so the next 4xx is attributed to (and benches) the account that sent it."""
    pool = agent._credential_pool
    renewed = "fixture-token-primary-max-v2"
    pool._replace_entry(pool.entries()[0], replace(pool.entries()[0], access_token=renewed))
    with patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()):
        assert agent._try_refresh_anthropic_client_credentials() is True

    assert agent._anthropic_api_key == agent.api_key == renewed
    assert agent._credential_pool_entry_id == "primary1"


def test_failed_entry_identity_names_the_wire_account(agent):
    """End-to-end: after the resolver offered another account, the pool attributes a 429 to the account
    still on the wire, never to the one the resolver named."""
    with (
        patch("agent.anthropic_credentials.resolve_anthropic_token", return_value=SECONDARY),
        patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()),
    ):
        agent._try_refresh_anthropic_client_credentials()
    from agent.agent_runtime_helpers import _failed_credential_identity
    api_key_hint, credential_id = _failed_credential_identity(agent, agent._credential_pool)
    assert api_key_hint == agent._anthropic_api_key == PRIMARY and credential_id == "primary1"
    entry = agent._credential_pool.identify_failed_entry(credential_id, api_key_hint)
    assert entry is not None and entry.label == "PRIMARY-ANT"


def test_same_token_is_noop(agent):
    with patch("agent.anthropic_credentials.resolve_anthropic_token", return_value=PRIMARY):
        assert agent._try_refresh_anthropic_client_credentials() is False
    assert agent._credential_pool_entry_id == "primary1"
    assert agent.api_key == PRIMARY


def test_token_outside_pool_never_replaces_the_bound_row(agent):
    """A token the pool does not know (env override) never goes on the wire of a bound agent, so a
    failure is never attributed to a pool row that did not send it."""
    with (
        patch("agent.anthropic_credentials.resolve_anthropic_token", return_value="fixture-env-token"),
        patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()),
    ):
        assert agent._try_refresh_anthropic_client_credentials() is False
    assert agent._anthropic_api_key == agent.api_key == PRIMARY
    assert agent._credential_pool_entry_id == "primary1"
    assert agent._credential_pool.current().id == "primary1"


def test_no_pool_bound_is_safe(agent):
    agent._credential_pool = None
    agent._credential_pool_entry_id = None
    with (
        patch("agent.anthropic_credentials.resolve_anthropic_token", return_value=SECONDARY),
        patch("agent.anthropic_adapter.build_anthropic_client", return_value=MagicMock()),
    ):
        assert agent._try_refresh_anthropic_client_credentials() is True
    assert agent.api_key == SECONDARY and agent._credential_pool_entry_id is None
