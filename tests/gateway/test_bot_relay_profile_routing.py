"""Regression tests for Bug 1: bot_relay.{roster.sync,outbox.drain,reply} profile routing."""
from __future__ import annotations

import pytest

from gateway.session_controls import AuthorityConnection
pytest_plugins = ["tests.gateway.test_local_producer_admission"]


def _conn(authority, *, host_scoped: bool = True, capabilities=("session:read", "session:submit", "session:control", "session:create")):
    identity = {
        "user_id": "uid:1000",
        "provider": "local",
        "profile_id": authority.profile_id,
        "instance_id": authority.instance_id,
        "capabilities": list(capabilities),
        "profile_scope": "host" if host_scoped else "profile",
    }
    return AuthorityConnection(authority, object(), identity)


@pytest.mark.asyncio
async def test_bot_relay_control_verbs_accept_own_sibling_and_empty_profile(gateway):
    primary_conn = _conn(gateway.primary, host_scoped=True)
    gateway.connections.append(primary_conn)

    # Own profile named explicitly (default): previously rejected with invalid_params!
    roster_default = await primary_conn.dispatch({
        "id": 1, "method": "bot_relay.roster.sync",
        "params": {"profile": "default", "agents": []},
    })
    assert roster_default.get("result") == {"count": 0}, roster_default

    # Empty / None profile also strips cleanly for closed bot_relay verbs.
    for rid, prof in ((2, None), (3, "")):
        drained = await primary_conn.dispatch({
            "id": rid, "method": "bot_relay.outbox.drain",
            "params": {"profile": prof},
        })
        assert drained.get("result") == {"envelopes": []}, drained

    # Host-scoped sibling routing forwards profile="beta" to secondary and strips before relay_operation.
    roster_beta = await primary_conn.dispatch({
        "id": 4, "method": "bot_relay.roster.sync",
        "params": {"profile": "beta", "agents": []},
    })
    assert roster_beta.get("result") == {"count": 0}, roster_beta

    drained_beta = await primary_conn.dispatch({
        "id": 5, "method": "bot_relay.outbox.drain",
        "params": {"profile": "beta"},
    })
    assert drained_beta.get("result") == {"envelopes": []}, drained_beta

    # bot_relay.reply routes through the same closed-field contract (unknown envelope -> admission_conflict, never invalid_params).
    reply_missing = await primary_conn.dispatch({
        "id": 6, "method": "bot_relay.reply",
        "params": {"profile": "default", "id": "missing-env", "reply": "ok"},
    })
    assert reply_missing.get("error", {}).get("data", {}).get("reason") == "admission_conflict", reply_missing

    # Unknown extra param is still strictly rejected with invalid_params.
    bad_extra = await primary_conn.dispatch({
        "id": 7, "method": "bot_relay.roster.sync",
        "params": {"profile": "default", "agents": [], "unexpected_field": 1},
    })
    assert bad_extra.get("error", {}).get("data", {}).get("reason") == "invalid_params", bad_extra


@pytest.mark.asyncio
async def test_bot_relay_control_verbs_still_refuse_cross_profile_without_host_scope(gateway):
    scoped_conn = _conn(gateway.primary, host_scoped=False)
    gateway.connections.append(scoped_conn)

    refused = await scoped_conn.dispatch({
        "id": 10, "method": "bot_relay.roster.sync",
        "params": {"profile": "beta", "agents": []},
    })
    assert refused.get("error", {}).get("data", {}).get("reason") == "profile_mismatch", refused
