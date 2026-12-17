"""Synthetic CloudGauge homes driven through the real Accounts handlers.

``build_payloads(tmp, monkeypatch)`` builds isolated root homes (pools, router snapshots, another
profile's pool, a fake ``agy``, a recorded ``curl``) and returns the responses the dashboard
routes serve for them. The contract test compares them with the committed fixtures; the same
function regenerates those fixtures. Every label, id, key and organization here is invented.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

ADMIN = 'fixture-admin-primary-0001'
SECONDARY_ADMIN = 'fixture-admin-secondary-0002'
SECONDARY_PROJECT = 'fixture-project-secondary-0003'
OP_TOKEN = 'fixture-op-token-0004'
REFERENCE = 'op://' + 'a' * 26 + '/' + 'b' * 26 + '/credential'
SECRETS = (ADMIN, SECONDARY_ADMIN, SECONDARY_PROJECT, OP_TOKEN, REFERENCE)
POOLS = {
    'anthropic': [('ant-primary', 'Primary-ANT'), ('ant-backup', 'Backup-ANT')],
    'openai-codex': [('codex-work', 'Work-Codex'), ('codex-spare', 'Spare-Codex')],
    'xai-oauth': [('grok-team', 'Team-Grok')],
}


def _meter(plan, windows, now, extras=None):
    stamps, raw = {}, []
    for kind, scope, used, reset_in, age in windows:
        raw.append({'kind': kind, 'used_pct': used, 'resets_at': now + reset_in if reset_in else None, 'model_scope': scope})
        stamps[f"{kind}/{scope or 'all'}"] = now - age
    return {'plan': plan, 'windows': raw, 'fetched_at': now, 'source': 'usage_api',
            'extras': {'window_fetched_at': stamps, **(extras or {})}}


def _write_router(home: Path, state: dict):
    (home / 'state').mkdir(parents=True, exist_ok=True)
    (home / 'state' / 'account_router.json').write_text(json.dumps({'version': 1, **state}))


def _costs(now, per_day=1.25, today=0.5):
    day = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start, midnight = int(day.replace(day=1).timestamp()), int(day.timestamp())
    data = [{'start_time': t, 'end_time': t + 86400, 'results': [{'amount': {'value': per_day, 'currency': 'usd'}}]}
            for t in range(start, midnight + 86400, 86400)]
    data[-1]['results'][0]['amount']['value'] = today
    return {'object': 'page', 'data': data, 'has_more': False, 'next_page': None}


def _agy_reply(now):
    soon = lambda s: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + s))
    bucket = lambda i, w, r, reset: {'id': i, 'window': w, 'remaining_fraction': r, 'reset_time': reset}
    return {'status': 'SUCCESS', 'num_turns': 0,
            'usage': {k: 0 for k in ('input_tokens', 'output_tokens', 'thinking_tokens', 'cache_read_tokens', 'total_tokens')},
            'command': {'name': 'usage', 'data': {'groups': [
                {'buckets': [bucket('gemini-5h', '5h', 0.934, soon(15000)), bucket('gemini-weekly', 'weekly', 0.98, soon(500000))]},
                {'buckets': [bucket('3p-5h', '5h', 1, None), bucket('3p-weekly', 'weekly', 1, soon(400000))]}]}}}


class _Home:
    """One synthetic root home plus the host account it runs as."""

    def __init__(self, base: Path, mp, *, now: float):
        from hermes_cli.config_backend import write_config_key
        import hermes_constants
        from plugins.cloudseed_mobile import antigravity_usage, api_spend, scope
        from plugins.cloudseed_mobile.dashboard import plugin_api
        self.root, self.host, self.now = base / 'hermes', base / 'host', now
        self.write = lambda key, value: write_config_key(self.root / 'config.yaml', key, value)
        for path in (self.root, self.host / '.local' / 'bin', self.host / '.config' / 'cloudgauge', self.host / 'replies'):
            path.mkdir(parents=True, exist_ok=True)
        mp.setenv('HERMES_HOME', str(self.root))
        mp.setattr(hermes_constants, '_get_platform_default_hermes_home', lambda: self.root)
        mp.setattr(scope, 'host_home', lambda: self.host)
        mp.setattr(plugin_api, 'owner_config', lambda: {'owner_user_id': 'owner', 'owner_provider': 'basic'})
        mp.setattr(antigravity_usage, 'REFRESH_RETRY', 0)
        mp.setattr(antigravity_usage, 'PROBE_TIMEOUT', 2)
        for name, value in (('FIXTURE_ADMIN_KEY', ADMIN), ('FIXTURE_PROJECT_KEY', SECONDARY_PROJECT),
                            ('FIXTURE_OP_TOKEN', OP_TOKEN)):
            mp.setenv(name, value)
        mp.delenv('FIXTURE_ADMIN_SECONDARY_KEY', raising=False)
        self.orgs = {ADMIN: b'org-primary', SECONDARY_ADMIN: b'org-partner', SECONDARY_PROJECT: b'org-partner'}
        self._run = subprocess.run  # the module is shared: only curl/op calls are answered here
        mp.setattr(api_spend.subprocess, 'run', self._curl)
        self.agy_replies = 0
        agy = self.host / '.local' / 'bin' / 'agy'
        agy.write_text('#!/bin/sh\necho run >> "$HOME/launches"\nn=$(wc -l < "$HOME/launches" | tr -d " ")\n'
                       'f="$HOME/replies/$n"\n[ -f "$f.sleep" ] && exec sleep 5\ncat "$f"\n')
        agy.chmod(0o755)
        op = base / 'op'
        op.write_text('#!/bin/sh\nexit 99\n')
        op.chmod(0o755)
        ref = self.host / '.config' / 'cloudgauge' / 'partner.ref'
        ref.write_text(REFERENCE + '\n')
        ref.chmod(0o600)
        self._config(op)
        self._pools()

    def _config(self, op: Path):
        for provider in POOLS:
            self.write(f'credential_pool_strategies.{provider}', 'smart')
        self.write('account_router.manual_only', {'anthropic': ['Backup-ANT']})
        self.write('providers.openai-api-primary', {'api': 'https://api.openai.com/v1', 'key_env': 'FIXTURE_OPENAI_KEY'})
        self.write('providers.claude-api', {'api': 'https://api.anthropic.com', 'key_env': 'FIXTURE_ANTHROPIC_KEY'})
        self.write('secrets.onepassword', {'binary_path': str(op), 'service_account_token_env': 'FIXTURE_OP_TOKEN'})
        self.write('cloudseed_mobile.api_credit_providers', {'openai-api-primary': 'Primary', 'claude-api': 'Primary'})
        self.write('cloudseed_mobile.antigravity_usage', True)
        self.write('cloudseed_mobile.api_spend_orgs', [
            {'id': 'primary', 'label': 'Primary', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_KEY'},
            {'id': 'partner', 'label': 'Partner', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_SECONDARY_KEY',
             'admin_key_ref_file': '~/.config/cloudgauge/partner.ref', 'verify_key_env': 'FIXTURE_PROJECT_KEY'}])

    def _pools(self):
        (self.root / 'auth.json').write_text(json.dumps({'credential_pool': {
            provider: [{'id': row_id, 'label': label, 'source': 'manual', 'priority': i, 'auth_type': 'oauth',
                        'access_token': f'fixture-only-{row_id}'} for i, (row_id, label) in enumerate(rows)]
            for provider, rows in POOLS.items()}}))

    def routers(self, *, age: float):
        now = self.now
        self.write_root_router(age)
        helper = self.root / 'profiles' / 'helper'
        helper.mkdir(parents=True, exist_ok=True)
        _write_router(helper, {
            'meters': {'anthropic': {'helper-ant': _meter('default_claude_ai', [('session', None, 4.0, 13000, age)], now),
                                     'helper-idle': _meter('default_claude_ai', [], now)}},
            'entries': {'anthropic': ['helper-ant', 'helper-idle']},
            'labels': {'anthropic': {'helper-ant': 'Helper-ANT', 'helper-idle': 'device_code'}}})

    def write_root_router(self, age: float):
        now = self.now
        _write_router(self.root, {
            'meters': {
                'anthropic': {'ant-primary': _meter('default_claude_max_20x', [
                    ('session', None, 12.0, 9000, age), ('weekly', None, 49.0, 160000, age),
                    ('weekly', 'fable', 55.0, 160000, age)], now),
                    'ant-backup': _meter('default_claude_max_5x', [('weekly', None, 3.5, 300000, age)], now)},
                'openai-codex': {'codex-work': _meter('pro', [('weekly', None, 31.0, 200000, age)], now,
                                                      {'banked_resets': 2, 'usage_fetched_at': now - age}),
                                 'codex-spare': _meter('plus', [('weekly', None, 0.0, 500000, age)], now,
                                                       {'banked_resets': 0, 'usage_fetched_at': now - age})},
                'xai-oauth': {'grok-team': _meter('GrokPro', [('weekly', None, 8.0, 250000, age)], now)}},
            'entries': {provider: [row_id for row_id, _ in rows] for provider, rows in POOLS.items()},
            'labels': {provider: dict(rows) for provider, rows in POOLS.items()},
            'pins': {'openai-codex': {'entry_id': 'codex-spare', 'until': now + 6 * 3600}}})

    def state_db(self):
        db = sqlite3.connect(self.root / 'state.db')
        db.execute('CREATE TABLE usage_events (provider TEXT, occurred_at REAL, api_call_count INTEGER, '
                   'input_tokens INTEGER, output_tokens INTEGER)')
        db.executemany('INSERT INTO usage_events VALUES (?, ?, ?, ?, ?)', [
            ('openai-api-primary', self.now - 600, 42, 120000, 9000), ('claude-api', self.now - 300, 7, 30000, 2000),
            ('openrouter', self.now - 60, 3, 4000, 800)])
        db.commit()
        db.close()

    def queue_agy(self, reply=None, *, sleep=False):
        self.agy_replies += 1
        path = self.host / 'replies' / str(self.agy_replies)
        if reply is not None:
            path.write_text(json.dumps(reply))
        if sleep:
            path.with_suffix('.sleep').write_text('')

    def _curl(self, argv, *, env, **kwargs):
        from plugins.cloudseed_mobile import api_spend
        if argv[0] != api_spend.CURL and not str(argv[0]).endswith('/op'):
            return self._run(argv, env=env, **kwargs)
        assert not any(secret in ' '.join(argv) for secret in SECRETS)
        bearer = SECONDARY_ADMIN if argv[0].endswith('/op') else env[api_spend._BEARER]
        if argv[-1] == api_spend.MODELS_URL:
            return subprocess.CompletedProcess(argv, 0, b'\n' + self.orgs[bearer], b'')
        return subprocess.CompletedProcess(argv, 0, json.dumps(_costs(self.now)).encode() + b'\n' + self.orgs[bearer], b'')


def _client():
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli.web_server_dashboard import _plugin_route_secret_scope
    from plugins.cloudseed_mobile.dashboard import plugin_api

    app = FastAPI()

    @app.middleware('http')
    async def session(request, call_next):
        request.state.session = SimpleNamespace(user_id='owner', provider='basic')
        return await call_next(request)
    app.include_router(plugin_api.router, prefix='/api/plugins/cloudseed_mobile',
                       dependencies=[Depends(_plugin_route_secret_scope)])
    client = TestClient(app)
    client.headers['Authorization'] = 'Bearer fixture'
    return client


ROUTE = '/api/plugins/cloudseed_mobile/provider/accounts'


def _get(client, path='', **params):
    response = client.get(ROUTE + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def build_full(base: Path, mp) -> tuple[dict, dict]:
    """``(accounts-full, api-spend-full)``: every CloudGauge section populated and fresh."""
    home = _Home(base, mp, now=time.time())
    home.routers(age=90)
    home.state_db()
    mp.setenv('FIXTURE_ADMIN_SECONDARY_KEY', SECONDARY_ADMIN)
    home.queue_agy(_agy_reply(home.now))
    with _client() as client:
        _get(client, '/usage', provider='antigravity', refresh=1)
        spend = _get(client, '/api-spend', refresh=1)
        return _get(client), spend


def build_edge_states(base: Path, mp) -> dict:
    """Named envelopes for states one response cannot show at once."""
    scenarios = {}
    home = _Home(base / 'stale', mp, now=time.time())
    home.routers(age=1500)  # older than 20 minutes: shown, marked stale
    home.queue_agy(_agy_reply(home.now))
    home.queue_agy(sleep=True)  # one silent timeout: delayed, last verified pools carried over
    (home.host / '.config' / 'cloudgauge' / 'partner.ref').unlink()  # partner: no admin key at all
    with _client() as client:
        _get(client, '/usage', provider='antigravity', refresh=1)
        _get(client, '/usage', provider='antigravity', refresh=1)
        _get(client, '/api-spend', refresh=1)
        scenarios['stale_delayed_needs_admin_key'] = _get(client)
    home = _Home(base / 'paused', mp, now=time.time())
    home.routers(age=90)
    reply = _agy_reply(home.now)
    reply['usage']['output_tokens'] = 12  # not a free read
    home.queue_agy(reply)
    mp.setenv('FIXTURE_ADMIN_SECONDARY_KEY', SECONDARY_ADMIN)
    home.orgs[SECONDARY_PROJECT] = b'org-other'  # the partner key answers for another organization
    with _client() as client:
        _get(client, '/usage', provider='antigravity', refresh=1)
        _get(client, '/api-spend', refresh=1)
        scenarios['paused_unverified_org'] = _get(client)
    home = _Home(base / 'unpolled', mp, now=time.time())
    with _client() as client:
        scenarios['enabled_not_yet_read'] = _get(client)  # no router readings, Antigravity never polled
    return {'scenarios': scenarios}
