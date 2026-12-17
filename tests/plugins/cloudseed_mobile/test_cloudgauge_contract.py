"""CloudGauge v1 wire contract: committed fixtures, the live serializer, and backward compatibility.

``fixtures/cloudgauge/*.json`` are what the phone's decoders are written against. They were
produced by ``tests/fixtures/cloudgauge_scenarios.py`` through the real routes (the legacy one by
the pre-CloudGauge server on the same home). Here the same scenarios run again and must serialize
to the same shape, every fixture must satisfy the contract, and nothing a legacy client reads may
disappear or change type.
"""
import json
import re
from pathlib import Path

import pytest

from tests.fixtures import cloudgauge_scenarios as scenarios

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'cloudgauge'
ISO = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z')
PLANS = {'Max 20x', 'Max 5x', 'Claude', 'Pro', 'Plus', 'Pro Lite', 'Grok Pro', None}
KINDS = {'session', 'weekly', 'period', 'fable', 'opus', 'sonnet', None}
SECTION = {'id', 'display_name', 'strategy', 'revision', 'scope', 'scope_label', 'can_set_primary',
           'read_only_reason', 'primary_id', 'pin', 'accounts'}
POOL = {'profile_id', 'id', 'display_name', 'scope', 'scope_label', 'can_set_primary', 'read_only_reason', 'accounts'}
ACCOUNT = {'id', 'label', 'priority', 'is_primary', 'status', 'retry_after', 'can_set_primary', 'read_only_reason',
           'manual_only', 'plan', 'banked_resets', 'usage'}
USAGE = {'status', 'fetched_at', 'stale', 'refreshing', 'message', 'windows'}
WINDOW = {'kind', 'label', 'used_percent', 'remaining_percent', 'reset_at', 'observed_at', 'detail'}
ANTIGRAVITY = {'status', 'paused', 'delayed', 'refreshing', 'observed_at', 'message', 'pools'}
SPEND = {'status', 'as_of', 'period_start', 'orgs', 'activity_available', 'routes'}
ORG = {'id', 'label', 'family', 'status', 'usd', 'today_usd', 'through'}
ROUTE = {'id', 'label', 'family', 'calls', 'input_tokens', 'output_tokens'}


def _stamp(value, *, nullable=True):
    assert (value is None and nullable) or (isinstance(value, str) and ISO.fullmatch(value)), value


def _percent(value):
    assert value is None or (type(value) in (int, float) and 0 <= value <= 100), value


def _usage(usage):
    assert set(usage) == USAGE and usage['status'] in {'available', 'unavailable', 'unknown', 'loading'}
    _stamp(usage['fetched_at'])
    for window in usage['windows']:
        _window(window)


def _window(window):
    assert set(window) == WINDOW and window['kind'] in KINDS and isinstance(window['label'], str)
    _percent(window['used_percent'])
    _percent(window['remaining_percent'])
    _stamp(window['reset_at'])
    _stamp(window['observed_at'], nullable=False)


def _account(account, *, read_only):
    assert set(account) == ACCOUNT and account['plan'] in PLANS
    assert isinstance(account['label'], str) and type(account['priority']) is int
    if read_only:
        assert not account['can_set_primary'] and not account['manual_only'] and account['read_only_reason']
    banked = account['banked_resets']
    if banked is not None:
        assert set(banked) == {'count', 'observed_at', 'stale'} and type(banked['count']) is int
        _stamp(banked['observed_at'], nullable=False)
    _usage(account['usage'])


def _antigravity(state):
    if state is None:
        return
    assert set(state) == ANTIGRAVITY
    assert state['status'] in {'unknown', 'loading', 'ok', 'delayed', 'unavailable', 'paused'}
    assert state['paused'] == (state['status'] == 'paused') and (not state['paused'] or state['pools'] == [])
    _stamp(state['observed_at'])
    for pool in state['pools']:
        assert set(pool) == {'id', 'label', 'windows'} and pool['id'] in {'gemini', '3p'}
        for window in pool['windows']:
            _window(window)


def _spend(spend):
    if spend is None:
        return
    assert set(spend) == SPEND and spend['status'] in {'ok', 'partial', 'unavailable', 'needs_admin_key'}
    _stamp(spend['as_of'], nullable=False)
    _stamp(spend['period_start'], nullable=False)
    for org in spend['orgs']:
        assert set(org) == ORG and org['status'] in {'reported', 'needs_admin_key', 'unavailable'}
        reported = org['status'] == 'reported'
        assert (type(org['usd']) is float) == reported and (reported or org['usd'] is None)  # never $0 for unknown
        _stamp(org['through'], nullable=not reported)
    for route in spend['routes']:
        assert set(route) == ROUTE
        assert all((route[k] is None) == (not spend['activity_available']) for k in ('calls', 'input_tokens', 'output_tokens'))


def validate_accounts(payload, *, metadata=True):
    expected = {'ok', 'profile_id', 'generated_at', 'cloudgauge_version', 'providers', 'profile_pools', 'antigravity'}
    expected |= {'api_credit_accounts', 'api_spend'} if metadata else set()
    assert set(payload) == expected and payload['cloudgauge_version'] == 1
    for section in payload['providers']:
        assert set(section) == SECTION
        for account in section['accounts']:
            _account(account, read_only=False)
    for pool in payload['profile_pools']:
        assert set(pool) == POOL and pool['scope'] == 'other_profile' and not pool['can_set_primary']
        for account in pool['accounts']:
            _account(account, read_only=True)
    _antigravity(payload['antigravity'])
    if metadata:
        _spend(payload['api_spend'])


def validate_spend_route(payload):
    assert set(payload) == {'ok', 'profile_id', 'generated_at', 'cloudgauge_version', 'api_spend'}
    assert payload['cloudgauge_version'] == 1
    _spend(payload['api_spend'])


def shape(value):
    """JSON structure without values: keys, JSON types, and the distinct shapes inside lists."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        found = []
        for item in value:
            if (item_shape := shape(item)) not in found:
                found.append(item_shape)
        return ['list', found]
    return type(value).__name__


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def test_committed_fixtures_satisfy_the_contract():
    full = _fixture('accounts-full.json')
    validate_accounts(full)
    assert full['antigravity']['status'] == 'ok' and full['api_spend']['status'] == 'ok' and full['profile_pools']
    validate_spend_route(_fixture('api-spend-full.json'))
    assert _fixture('api-spend-full.json')['api_spend']['status'] == 'ok'
    states = _fixture('accounts-edge-states.json')['scenarios']
    for payload in states.values():
        validate_accounts(payload)
    assert {p['antigravity']['status'] for p in states.values()} == {'delayed', 'paused', 'unknown'}
    assert {o['status'] for p in states.values() if p['api_spend'] for o in p['api_spend']['orgs']} == {
        'reported', 'needs_admin_key', 'unavailable'}
    legacy = _fixture('accounts-legacy.json')
    assert not {'cloudgauge_version', 'profile_pools', 'antigravity', 'api_spend'} & set(legacy)


def _is_compatible(old, new, path='$'):
    """Every field an older client reads is still there with the same JSON type (null either way)."""
    if isinstance(old, dict):
        assert isinstance(new, dict), path
        for key, item in old.items():
            assert key in new, f'{path}.{key} removed'
            _is_compatible(item, new[key], f'{path}.{key}')
    elif isinstance(old, list) and old[0] == 'list':
        assert isinstance(new, list) and new[0] == 'list', path
        for item in old[1]:
            assert any(_compatible(item, candidate) for candidate in new[1]), f'{path}[] changed'
    else:
        assert old == new or 'NoneType' in (old, new), f'{path}: {old} -> {new}'


def _compatible(old, new):
    try:
        _is_compatible(old, new)
    except AssertionError:
        return False
    return True


def test_current_server_keeps_every_legacy_field():
    _is_compatible(shape(_fixture('accounts-legacy.json')), shape(_fixture('accounts-full.json')))


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    return tmp_path, monkeypatch


def test_live_serializer_matches_the_full_fixtures(isolated):
    accounts, spend = scenarios.build_full(*isolated)
    validate_accounts(accounts)
    validate_spend_route(spend)
    assert shape(accounts) == shape(_fixture('accounts-full.json'))
    assert shape(spend) == shape(_fixture('api-spend-full.json'))
    text = json.dumps([accounts, spend])
    assert not any(secret in text for secret in scenarios.SECRETS) and 'fixture-only' not in text


def test_live_serializer_matches_the_edge_state_fixtures(isolated):
    built = scenarios.build_edge_states(*isolated)
    for name, payload in built['scenarios'].items():
        validate_accounts(payload)
        assert shape(payload) == shape(_fixture('accounts-edge-states.json')['scenarios'][name]), name
