"""CloudGauge accounts contracts: router-backed fields, other profiles' pools, Antigravity.

Synthetic homes only: fixture credentials, a fake ``agy`` on a temporary host home, no network.
"""
import json
import os
import time

import pytest

from plugins.cloudseed_mobile import antigravity_usage as agy
from plugins.cloudseed_mobile import provider_accounts as accounts
from plugins.cloudseed_mobile import scope

NOW = time.time()


def _home(monkeypatch, tmp_path, *, config=None, pools=None):
    import hermes_constants
    from hermes_cli.config_backend import write_config_key
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(hermes_constants, '_get_platform_default_hermes_home', lambda: tmp_path)
    write_config_key(tmp_path / 'config.yaml', 'credential_pool_strategies.openai-codex', 'smart')
    for key, value in (config or {}).items():
        write_config_key(tmp_path / 'config.yaml', key, value)
    rows = pools if pools is not None else {
        'anthropic': [('ant-a', 'Primary-ANT'), ('ant-b', 'Backup-ANT')],
        'openai-codex': [('codex-a', 'Work-Codex')],
        'xai-oauth': [('grok-a', 'device_code')],
    }
    (tmp_path / 'auth.json').write_text(json.dumps({'credential_pool': {
        provider: [{'id': row_id, 'label': label, 'source': 'manual', 'priority': i, 'auth_type': 'oauth',
                    'access_token': f'fixture-only-{row_id}'} for i, (row_id, label) in enumerate(entries)]
        for provider, entries in rows.items()}}))
    return tmp_path


def _meter(plan=None, windows=(), extras=None):
    stamps = {}
    raw = []
    for kind, scope_, used, reset, age in windows:
        raw.append({'kind': kind, 'used_pct': used, 'resets_at': reset, 'model_scope': scope_})
        stamps[f"{kind}/{scope_ or 'all'}"] = NOW - age if age is not None else None
    return {'plan': plan, 'windows': raw, 'fetched_at': NOW, 'source': 'usage_api',
            'extras': {'window_fetched_at': stamps, **(extras or {})}}


def _router(home, meters, *, labels=None, entries=None, mtime=None):
    state = {'version': 1, 'meters': meters,
             'entries': entries or {provider: list(rows) for provider, rows in meters.items()},
             'labels': labels or {}}
    (home / 'state').mkdir(parents=True, exist_ok=True)
    path = home / 'state' / 'account_router.json'
    path.write_text(json.dumps(state))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _section(inventory, provider):
    return next(p for p in inventory['providers'] if p['id'] == provider)


def _account(inventory, provider, account_id):
    return next(a for a in _section(inventory, provider)['accounts'] if a['id'] == account_id)


def test_root_rows_carry_plan_banked_resets_and_router_windows(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    reset = NOW + 3600
    _router(home, {
        'anthropic': {'ant-a': _meter('default_claude_max_20x', [
            ('session', None, 4, reset, 60), ('weekly', None, 49, reset, 60), ('weekly', 'fable', 55.5, reset, 60),
            ('session', 'opus', 10, reset, 60),  # a model scope only exists on weekly windows
        ])},
        'openai-codex': {'codex-a': _meter('prolite', [('weekly', None, 12, None, 30)],
                                           {'banked_resets': 0, 'usage_fetched_at': NOW - 30})},
        'xai-oauth': {'grok-a': _meter('GrokPro', [('weekly', None, 1, reset, 30)])},
    })
    inventory = accounts.get_accounts()
    assert inventory['cloudgauge_version'] == 1
    primary = _account(inventory, 'anthropic', 'ant-a')
    assert primary['plan'] == 'Max 20x' and primary['banked_resets'] is None
    assert primary['usage']['status'] == 'available' and primary['usage']['stale'] is False
    assert [(w['kind'], w['label'], w['used_percent'], w['remaining_percent']) for w in primary['usage']['windows']] == [
        ('session', 'Current session', 4.0, 96.0), ('weekly', 'Current week', 49.0, 51.0), ('fable', 'Fable week', 55.5, 44.5)]
    assert all(w['observed_at'].endswith('Z') and w['reset_at'].endswith('Z') for w in primary['usage']['windows'])
    assert _account(inventory, 'anthropic', 'ant-b')['plan'] is None  # unmetered rows stay unknown
    assert _account(inventory, 'anthropic', 'ant-b')['usage']['status'] == 'unknown'
    codex = _account(inventory, 'openai-codex', 'codex-a')
    assert codex['plan'] == 'Pro Lite'
    assert codex['banked_resets']['count'] == 0 and codex['banked_resets']['stale'] is False  # explicit 0 kept
    grok = _account(inventory, 'xai-oauth', 'grok-a')
    assert grok['plan'] == 'Grok Pro' and grok['banked_resets'] is None
    assert grok['label'] == 'Account 1'  # an unnamed singleton never shows its login source


@pytest.mark.parametrize('banked, seen, expected', [
    (3, NOW - 1300, {'count': 3, 'stale': True}),
    (9999, NOW - 5, {'count': 9999, 'stale': False}),
    (True, NOW - 5, None), (1.0, NOW - 5, None), (-1, NOW - 5, None), (10000, NOW - 5, None), ('3', NOW - 5, None),
    (3, NOW - 86500, None), (3, NOW + 600, None), (3, None, None), (3, 'yesterday', None),
], ids=['stale', 'max', 'bool', 'float', 'negative', 'over', 'text', 'too-old', 'future', 'no-stamp', 'text-stamp'])
def test_banked_resets_are_strict_and_never_inferred(monkeypatch, tmp_path, banked, seen, expected):
    home = _home(monkeypatch, tmp_path)
    _router(home, {'openai-codex': {'codex-a': _meter('pro', [], {'banked_resets': banked, 'usage_fetched_at': seen})}})
    result = _account(accounts.get_accounts(), 'openai-codex', 'codex-a')['banked_resets']
    if expected is None:
        assert result is None
    else:
        assert {k: result[k] for k in ('count', 'stale')} == expected and result['observed_at'].endswith('Z')


def test_router_windows_drop_invalid_old_and_future_readings(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    _router(home, {'anthropic': {'ant-a': _meter('default_claude_ai', [
        ('session', None, float('nan'), None, 10), ('weekly', None, 101, None, 10), ('weekly', 'opus', True, None, 10),
        ('weekly', 'sonnet', 20, None, 86401), ('period', None, 20, None, -600), ('weekly', 'fable', 20, 'soon', 10),
        ('session', None, 30, None, 1500),
    ])}})
    usage = _account(accounts.get_accounts(), 'anthropic', 'ant-a')['usage']
    # Only the old-but-valid session survives; its age marks the whole reading stale.
    assert [(w['kind'], w['used_percent']) for w in usage['windows']] == [('session', 30.0)]
    assert usage['stale'] is True


def test_router_window_past_its_reset_is_never_served(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    _router(home, {'anthropic': {'ant-a': _meter('default_claude_max_5x', [
        ('session', None, 80, NOW - 600, 900), ('weekly', None, 40, NOW + 86400, 900)])}})
    usage = _account(accounts.get_accounts(), 'anthropic', 'ant-a')['usage']
    # The session reset ten minutes ago: its 80% is known to be wrong, and no new value is inferred.
    assert [(w['kind'], w['used_percent']) for w in usage['windows']] == [('weekly', 40.0)]


def test_fresher_live_probe_wins_and_older_probe_yields_to_router(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    _router(home, {'anthropic': {'ant-a': _meter('default_claude_max_5x', [('weekly', None, 70, None, 600)])}})
    probe = {'status': 'available', 'stale': False, 'refreshing': False, 'message': None,
             'windows': [{'kind': 'weekly', 'label': 'Current week', 'used_percent': 10.0}]}

    def cached(stamp):
        monkeypatch.setattr(accounts, '_cached_usage', lambda *a: {**probe, 'fetched_at': stamp})
        return _account(accounts.get_accounts(), 'anthropic', 'ant-a')['usage']

    assert cached(accounts.router_meters.iso(NOW))['windows'][0]['used_percent'] == 10.0
    assert cached(accounts.router_meters.iso(NOW - 3600))['windows'][0]['used_percent'] == 70.0


_METERED = {'anthropic': {'ant-a': _meter('default_claude_ai')}}
_UNREADABLE = {
    'symlink': lambda path: path.symlink_to(path.parent.parent / 'elsewhere.json'),
    'oversized': lambda path: path.write_text(json.dumps({'version': 1, 'pad': 'x' * (4 * 1024 * 1024)})),
    'bad-json': lambda path: path.write_text('{not json'),
    'version-2': lambda path: path.write_text(json.dumps({'version': 2, 'meters': _METERED})),
    'directory': lambda path: path.mkdir(),
}


@pytest.mark.parametrize('kind', list(_UNREADABLE))
def test_unreadable_router_state_degrades_to_no_enrichment(monkeypatch, tmp_path, kind):
    home = _home(monkeypatch, tmp_path)
    (home / 'state').mkdir()
    (home / 'elsewhere.json').write_text(json.dumps({'version': 1, 'meters': _METERED}))
    _UNREADABLE[kind](home / 'state' / 'account_router.json')
    accounts.get_accounts()  # native first-read housekeeping (SOUL.md, config backup) happens once
    before = {p: p.read_bytes() for p in home.rglob('*') if p.is_file()}
    inventory = accounts.get_accounts()
    assert inventory['ok'] is True
    assert _account(inventory, 'anthropic', 'ant-a')['plan'] is None
    assert {p: p.read_bytes() for p in home.rglob('*') if p.is_file()} == before  # never repaired


def _profile_router(home, name, meters, **kwargs):
    profile = home / 'profiles' / name
    profile.mkdir(parents=True, exist_ok=True)
    return _router(profile, meters, **kwargs)


def test_other_profiles_pools_are_read_only_deduped_and_disambiguated(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    _router(home, {'anthropic': {'ant-a': _meter('default_claude_max_20x')}})
    _profile_router(home, 'helper', {
        'anthropic': {'helper-1': _meter('default_claude_ai', [('session', None, 4, NOW + 600, 60)]),
                      'ant-a': _meter('default_claude_ai'),  # the root's own row: shown once, at the root
                      'helper-2': _meter('default_claude_ai')},
        'openai-codex': {'helper-codex': _meter('plus', [], {'banked_resets': 2, 'usage_fetched_at': NOW - 10})},
    }, labels={'anthropic': {'helper-1': 'Primary-ANT', 'helper-2': 'someone@example.invalid'},
               'openai-codex': {'helper-codex': 'device-code'}})
    _profile_router(home, 'old', {'anthropic': {'old-1': _meter()}}, mtime=NOW - 90000)
    _profile_router(home, 'Upper', {'anthropic': {'upper-1': _meter()}})
    linked = home / 'profiles' / 'linked'
    linked.symlink_to(home / 'profiles' / 'helper')
    inventory = accounts.get_accounts()
    pools = inventory['profile_pools']
    assert [(p['profile_id'], p['id']) for p in pools] == [('helper', 'anthropic'), ('helper', 'openai-codex')]
    anthropic = pools[0]
    assert anthropic['scope'] == 'other_profile' and anthropic['scope_label'] == 'helper profile'
    assert anthropic['can_set_primary'] is False and anthropic['read_only_reason'] == 'Managed by the helper profile.'
    rows = anthropic['accounts']
    assert len(rows) == 2 and all(len(r['id']) == 24 and 'helper' not in r['id'] for r in rows)
    assert all(not r['can_set_primary'] and not r['manual_only'] for r in rows)
    assert [r['status'] for r in rows] == ['ready', 'unknown']
    assert rows[0]['plan'] == 'Claude' and rows[0]['usage']['windows'][0]['kind'] == 'session'
    assert rows[1]['label'] == 'Account 3'  # email-shaped router label never shown
    # Two distinct grants both named Primary-ANT, root and profile, read apart; the order is stable.
    labels = {_account(inventory, 'anthropic', 'ant-a')['label'], rows[0]['label']}
    assert labels == {'Primary-ANT · 1', 'Primary-ANT · 2'}
    assert {_account(accounts.get_accounts(), 'anthropic', 'ant-a')['label']} <= labels
    codex = pools[1]['accounts'][0]
    assert codex['label'] == 'Account 1' and codex['banked_resets']['count'] == 2


def test_profile_row_whose_windows_all_reset_stays_ready_without_windows(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    _profile_router(home, 'helper', {'anthropic': {
        'rolled': _meter('default_claude_ai', [('session', None, 90, NOW - 60, 600)]),
        'silent': _meter('default_claude_ai', [('session', None, 10, NOW + 600, 90000)])}})
    rolled, silent = accounts.get_accounts()['profile_pools'][0]['accounts']
    assert rolled['status'] == 'ready' and rolled['usage']['windows'] == []
    assert rolled['usage']['status'] == 'unknown' and 'reset' in rolled['usage']['message']
    assert silent['status'] == 'unknown' and silent['usage']['windows'] == []  # its only reading is too old


def test_profile_pools_respect_the_row_cap(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path)
    for n in range(4):
        _profile_router(home, f'p{n}', {'anthropic': {f'p{n}-{i}': _meter() for i in range(60)}})
    inventory = accounts.get_accounts()
    root_rows = sum(len(s['accounts']) for s in inventory['providers'])
    assert root_rows + sum(len(p['accounts']) for p in inventory['profile_pools']) == 160


def test_named_profiles_see_no_cloudgauge_extras(monkeypatch, tmp_path):
    home = _home(monkeypatch, tmp_path, config={'cloudseed_mobile.antigravity_usage': True})
    _profile_router(home, 'helper', {'anthropic': {'helper-1': _meter()}})
    named = home / 'profiles' / 'b'
    named.mkdir(parents=True)
    (named / 'config.yaml').write_text('{}')
    monkeypatch.setenv('HERMES_HOME', str(named))
    inventory = accounts.get_accounts()
    assert inventory['profile_pools'] == [] and inventory['antigravity'] is None and inventory['api_spend'] is None
    assert inventory['cloudgauge_version'] == 1


# --- Antigravity -------------------------------------------------------------------------------

def _receipt(groups=None, *, status='SUCCESS', name='usage', counters=None, turns=0):
    usage = {k: 0 for k in ('input_tokens', 'output_tokens', 'thinking_tokens', 'cache_read_tokens', 'total_tokens')}
    usage.update(counters or {})
    return {'status': status, 'num_turns': turns, 'usage': usage,
            'command': {'name': name, 'data': {'groups': groups if groups is not None else _groups()}}}


def _bucket(bucket_id, window, remaining, reset=None, **extra):
    return {'id': bucket_id, 'window': window, 'remaining_fraction': remaining, 'reset_time': reset, **extra}


def _groups():
    soon = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW + 7200))
    return [{'buckets': [_bucket('gemini-5h', '5h', 0.934, soon), _bucket('gemini-weekly', 'weekly', 0.98, soon)]},
            {'buckets': [_bucket('3p-5h', '5h', 1, None), _bucket('3p-weekly', 'weekly', 1, soon)]}]


@pytest.fixture
def fake_agy(monkeypatch, tmp_path):
    """A host home whose ``agy`` replays the queued replies and counts its launches."""
    host = tmp_path / 'host'
    (host / '.local' / 'bin').mkdir(parents=True)
    replies = host / 'replies'
    replies.mkdir()
    script = host / '.local' / 'bin' / 'agy'
    script.write_text('#!/bin/sh\n'
                      'echo run >> "$HOME/launches"\n'
                      'n=$(wc -l < "$HOME/launches" | tr -d " ")\n'
                      'f="$HOME/replies/$n"\n'
                      '[ -f "$f.sleep" ] && { cat "$f" 2>/dev/null; exec sleep 5; }\n'
                      'cat "$f"\n')
    script.chmod(0o755)
    monkeypatch.setattr(scope, 'host_home', lambda: host)
    monkeypatch.setattr(agy, 'REFRESH_RETRY', 0)
    state = {'n': 0}

    def queue(reply=None, *, sleep=False, raw=None):
        state['n'] += 1
        path = replies / str(state['n'])
        if raw is not None or reply is not None:
            path.write_text(raw if raw is not None else json.dumps(reply))
        if sleep:
            path.with_suffix('.sleep').write_text('')

    def launches():
        return len((host / 'launches').read_text().splitlines()) if (host / 'launches').exists() else 0
    return queue, launches


def _agy_home(monkeypatch, tmp_path, enabled=True):
    return _home(monkeypatch, tmp_path, config={'cloudseed_mobile.antigravity_usage': enabled})


def _refresh(**kwargs):
    return accounts.get_account_usage('antigravity', refresh=True, **kwargs)['antigravity']


def test_antigravity_metadata_never_spawns_and_usage_reads_verified_pools(monkeypatch, tmp_path, fake_agy):
    queue, launches = fake_agy
    _agy_home(monkeypatch, tmp_path)
    assert accounts.get_accounts()['antigravity']['status'] == 'unknown'
    assert launches() == 0
    groups = _groups()
    groups[0]['buckets'].append(_bucket('3p-5h', '5h', 1, None, disabled=True))  # now ambiguous: dropped
    groups[1]['buckets'][1]['reset_time'] = '2000-01-01T00:00:00Z'  # expired reset: window omitted
    queue(_receipt(groups))
    result = _refresh()
    assert launches() == 1
    assert result['status'] == 'ok' and not result['paused'] and not result['delayed'] and result['message'] is None
    gemini, third_party = result['pools']
    assert (gemini['id'], gemini['label'], third_party['label']) == ('gemini', 'Gemini', 'Claude + GPT')
    assert [(w['kind'], w['label'], w['used_percent'], w['remaining_percent']) for w in gemini['windows']] == [
        ('session', '5-hour', 6.6, 93.4), ('weekly', 'Weekly', 2.0, 98.0)]
    assert third_party['windows'] == []
    assert accounts.get_accounts()['antigravity'] == result  # metadata shows the cached read


@pytest.mark.parametrize('reply', [
    _receipt(counters={'total_tokens': 1}), _receipt(counters={'input_tokens': True}),
    _receipt(counters={'cache_read_tokens': 0.0}), _receipt(turns=1), _receipt(name='chat'),
    _receipt(status='PENDING'), {'status': 'SUCCESS'}, _receipt(groups={'buckets': 'x'}),
], ids=['tokens', 'bool-counter', 'float-counter', 'turns', 'other-command', 'unknown-status', 'no-receipt', 'changed-shape'])
def test_antigravity_pauses_without_a_free_use_receipt_until_recheck(monkeypatch, tmp_path, fake_agy, reply):
    queue, launches = fake_agy
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    assert _refresh()['status'] == 'ok'
    queue(reply)
    paused = _refresh()
    assert paused['status'] == 'paused' and paused['paused'] and paused['pools'] == []
    assert _refresh()['status'] == 'paused' and launches() == 2  # no polling while paused
    queue(_receipt())
    resumed = _refresh(recheck=True)
    assert launches() == 3 and resumed['status'] == 'ok' and not resumed['paused']


def test_antigravity_silent_timeout_retries_once_with_carryover_then_pauses(monkeypatch, tmp_path, fake_agy):
    queue, launches = fake_agy
    monkeypatch.setattr(agy, 'PROBE_TIMEOUT', 1)
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    first = _refresh()
    queue(sleep=True)
    delayed = _refresh()
    assert delayed['status'] == 'delayed' and delayed['delayed'] and not delayed['paused']
    assert delayed['pools'] == first['pools'] and delayed['observed_at'] == first['observed_at']
    queue(sleep=True)
    paused = _refresh()
    assert paused['status'] == 'paused' and paused['pools'] == [] and launches() == 3


@pytest.mark.parametrize('reply', [dict(raw='{"status": "SUCC'), dict(raw='not json'), dict(raw='{"partial"', sleep=True)],
                         ids=['truncated', 'not-json', 'fragment-then-timeout'])
def test_antigravity_partial_or_bad_output_pauses_immediately(monkeypatch, tmp_path, fake_agy, reply):
    queue, _ = fake_agy
    monkeypatch.setattr(agy, 'PROBE_TIMEOUT', 1)
    _agy_home(monkeypatch, tmp_path)
    queue(**reply)
    assert _refresh()['status'] == 'paused'


def test_antigravity_reported_error_is_transient_and_carries_last_pools(monkeypatch, tmp_path, fake_agy):
    queue, _ = fake_agy
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    first = _refresh()
    queue(_receipt(status='ERROR'))
    result = _refresh()
    assert result['status'] == 'unavailable' and result['delayed'] and result['pools'] == first['pools']
    meter = agy._meter(tmp_path.resolve())
    meter.verified_at -= agy.CARRY_OVER + 1
    assert accounts.get_accounts()['antigravity']['pools'] == []  # carryover is bounded


def test_antigravity_ok_reading_expires_after_twenty_minutes(monkeypatch, tmp_path, fake_agy):
    queue, launches = fake_agy
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    assert _refresh()['status'] == 'ok'
    agy._meter(tmp_path.resolve()).verified_at -= agy.CARRY_OVER + 1
    aged = accounts.get_accounts()['antigravity']
    # Matches the never-read state: an old reading is never served as live.
    assert {k: aged[k] for k in ('status', 'pools', 'observed_at', 'delayed', 'paused')} == {
        'status': 'unknown', 'pools': [], 'observed_at': None, 'delayed': False, 'paused': False}
    queue(_receipt())
    assert _refresh()['status'] == 'ok' and launches() == 2


def test_antigravity_window_past_its_reset_is_dropped_when_served(monkeypatch, tmp_path, fake_agy):
    queue, _ = fake_agy
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    assert [w['kind'] for w in _refresh()['pools'][0]['windows']] == ['session', 'weekly']
    agy._meter(tmp_path.resolve()).pools[0]['windows'][0]['reset_at'] = '2000-01-01T00:00:00Z'  # reset passed since
    served = accounts.get_accounts()['antigravity']
    assert served['status'] == 'ok' and [w['kind'] for w in served['pools'][0]['windows']] == ['weekly']


def test_antigravity_opt_out_drops_state_and_fences_inflight_probe(monkeypatch, tmp_path, fake_agy):
    from hermes_cli.config_backend import write_config_key
    queue, _ = fake_agy
    _agy_home(monkeypatch, tmp_path)
    queue(_receipt())
    assert _refresh()['status'] == 'ok'
    write_config_key(tmp_path / 'config.yaml', 'cloudseed_mobile.antigravity_usage', False)
    assert accounts.get_accounts()['antigravity'] is None
    assert _refresh() is None
    write_config_key(tmp_path / 'config.yaml', 'cloudseed_mobile.antigravity_usage', True)
    assert accounts.get_accounts()['antigravity']['status'] == 'unknown'  # nothing carried across the opt-out


def test_antigravity_probe_finishing_after_opt_out_never_publishes(tmp_path):
    meter = agy._meter(tmp_path)
    assert agy.view(tmp_path, True)['status'] == 'unknown'
    generation = meter.generation
    from concurrent.futures import Future
    job = Future()
    meter.job = job
    agy.view(tmp_path, False)
    job.set_result(('ok', [{'id': 'gemini', 'label': 'Gemini', 'windows': []}], time.time()))
    agy._finish(meter, generation, job)
    assert agy.view(tmp_path, True)['status'] == 'unknown' and meter.pools == []


def test_antigravity_child_gets_a_fixed_minimal_environment(monkeypatch, tmp_path):
    seen = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        raise OSError('fixture')
    monkeypatch.setattr(agy.subprocess, 'run', run)
    assert agy.run_probe(tmp_path)[0] == 'unavailable'
    assert seen['argv'] == [str(tmp_path / '.local/bin/agy'), 'usage', '--json']
    assert seen['env'] == {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
                           'BROWSER': '/usr/bin/false', 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
    assert seen['timeout'] == agy.PROBE_TIMEOUT and seen['stdin'] is agy.subprocess.DEVNULL
