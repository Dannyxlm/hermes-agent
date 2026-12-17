"""CloudGauge API spend: generic org config, curl-only secret handling, exact cost math, local counts.

No network: ``subprocess.run`` inside the spend module is replaced by a recorder that answers like
``/usr/bin/curl`` (and ``op run``) would, so the real argv/env construction is what gets checked.
"""
import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from plugins.cloudseed_mobile import api_spend, scope
from plugins.cloudseed_mobile import provider_accounts as accounts
from plugins.cloudseed_mobile.dashboard import plugin_api as api

P = '/api/plugins/cloudseed_mobile/provider/accounts'
ADMIN = 'fixture-admin-primary-0001'
SECONDARY_ADMIN = 'fixture-admin-secondary-0002'
SECONDARY_PROJECT = 'fixture-project-secondary-0003'
OP_TOKEN = 'fixture-op-token-0004'
REFERENCE = 'op://' + 'a' * 26 + '/' + 'b' * 26 + '/credential'
SECRETS = (ADMIN, SECONDARY_ADMIN, SECONDARY_PROJECT, OP_TOKEN, REFERENCE)


def _window(now):
    day = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(day.replace(day=1).timestamp()), int(day.timestamp())


def costs(now, per_day='1.25', today='0.5', **override):
    start, midnight = _window(now)
    data = [{'start_time': t, 'end_time': t + 86400, 'results': [{'amount': {'value': float(per_day), 'currency': 'usd'}}]}
            for t in range(start, midnight, 86400)]
    if today is not None:
        data.append({'start_time': midnight, 'end_time': midnight + 86400,
                     'results': [{'amount': {'value': float(today), 'currency': 'usd'}}]})
    return {'object': 'page', 'data': data, 'has_more': False, 'next_page': None, **override}


@pytest.fixture
def home(monkeypatch, tmp_path):
    import hermes_constants
    from hermes_cli.config_backend import write_config_key
    root = tmp_path / 'hermes'
    host = tmp_path / 'host'
    (host / '.config' / 'cloudgauge').mkdir(parents=True)
    root.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(hermes_constants, '_get_platform_default_hermes_home', lambda: root)
    monkeypatch.setattr(scope, 'host_home', lambda: host)
    op = tmp_path / 'op'
    op.write_text('#!/bin/sh\nexit 99\n')
    op.chmod(0o755)
    ref = host / '.config' / 'cloudgauge' / 'secondary.ref'
    ref.write_text(REFERENCE + '\n')
    ref.chmod(0o600)
    config = {
        'cloudseed_mobile.api_credit_providers': {'openai-api-primary': 'Primary', 'claude-api': 'Primary'},
        'cloudseed_mobile.api_spend_orgs': [
            {'id': 'primary', 'label': 'Primary', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_KEY'},
            {'id': 'secondary', 'label': 'Partner', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_SECONDARY_KEY',
             'admin_key_ref_file': '~/.config/cloudgauge/secondary.ref', 'verify_key_env': 'FIXTURE_PROJECT_KEY'},
        ],
        'providers.openai-api-primary': {'api': 'https://api.openai.com/v1', 'key_env': 'FIXTURE_OPENAI_KEY'},
        'providers.claude-api': {'api': 'https://api.anthropic.com', 'key_env': 'FIXTURE_ANTHROPIC_KEY'},
        'secrets.onepassword': {'binary_path': str(op), 'service_account_token_env': 'FIXTURE_OP_TOKEN'},
    }
    for key, value in config.items():
        write_config_key(root / 'config.yaml', key, value)
    monkeypatch.setenv('FIXTURE_ADMIN_KEY', ADMIN)
    monkeypatch.delenv('FIXTURE_ADMIN_SECONDARY_KEY', raising=False)
    monkeypatch.setenv('FIXTURE_PROJECT_KEY', SECONDARY_PROJECT)
    monkeypatch.setenv('FIXTURE_OP_TOKEN', OP_TOKEN)
    return SimpleNamespace(root=root, host=host, op=op, ref=ref)


@pytest.fixture
def curl(monkeypatch):
    """Answers by credential: org-a for the primary key, org-b for the secondary (direct or via op)."""
    calls = []
    real_run = subprocess.run  # shared module: anything but curl/op passes through
    orgs = {ADMIN: b'org-a', SECONDARY_ADMIN: b'org-b', SECONDARY_PROJECT: b'org-b'}
    replies = {}

    def run(argv, *, env, timeout, check, **kwargs):
        if argv[0] != api_spend.CURL and not str(argv[0]).endswith('/op'):
            return real_run(argv, env=env, timeout=timeout, check=check, **kwargs)
        calls.append((list(argv), dict(env)))
        assert not any(secret in ' '.join(argv) for secret in SECRETS)
        assert kwargs['stdin'] is subprocess.DEVNULL and kwargs['stderr'] is subprocess.DEVNULL and check
        bearer = env[api_spend._BEARER]
        if argv[0].endswith('/op'):
            assert argv[1:7] == ['run', '--', '/usr/bin/env', '-u', 'OP_SERVICE_ACCOUNT_TOKEN', api_spend.CURL]
            assert env['OP_SERVICE_ACCOUNT_TOKEN'] == OP_TOKEN and bearer == REFERENCE
            assert timeout > api_spend.CURL_MAX_TIME + 3  # op itself gets time to sign in
            bearer = SECONDARY_ADMIN  # what op run would substitute for the reference
        else:
            assert argv[0] == api_spend.CURL and set(env) == {'PATH', api_spend._BEARER}
            assert timeout > api_spend.CURL_MAX_TIME  # the process bound always outlasts curl's own
        assert argv[argv.index('--expand-header') + 1] == 'Authorization: Bearer {{CLOUDGAUGE_BEARER}}'
        url = argv[-1]
        reply = replies.get((bearer, url.split('?')[0]))
        if isinstance(reply, Exception):
            raise reply
        if url == api_spend.MODELS_URL:
            return subprocess.CompletedProcess(argv, 0, b'\n' + orgs[bearer], b'')
        body = json.dumps(reply if reply is not None else costs(_now())).encode()
        return subprocess.CompletedProcess(argv, 0, body + b'\n' + orgs[bearer], b'')
    monkeypatch.setattr(api_spend.subprocess, 'run', run)
    return SimpleNamespace(calls=calls, orgs=orgs, replies=replies)


def _now():
    import time
    return time.time()


@pytest.fixture
def client(home, monkeypatch):
    app = FastAPI()

    @app.middleware('http')
    async def session(request, call_next):
        request.state.session = SimpleNamespace(user_id='owner', provider='basic')
        return await call_next(request)
    from hermes_cli.web_server_dashboard import _plugin_route_secret_scope
    monkeypatch.setattr(api, 'owner_config', lambda: {'owner_user_id': 'owner', 'owner_provider': 'basic'})
    app.include_router(api.router, prefix='/api/plugins/cloudseed_mobile', dependencies=[Depends(_plugin_route_secret_scope)])
    with TestClient(app) as c:
        c.headers['Authorization'] = 'Bearer fixture'
        yield c


def _state_db(root, rows):
    db = sqlite3.connect(root / 'state.db')
    db.execute('CREATE TABLE usage_events (provider TEXT, occurred_at REAL, api_call_count INTEGER, '
               'input_tokens INTEGER, output_tokens INTEGER)')
    db.executemany('INSERT INTO usage_events VALUES (?, ?, ?, ?, ?)', rows)
    db.commit()
    db.close()


def test_reported_spend_verifies_the_secondary_org_and_counts_local_calls(client, home, curl, caplog):
    now = _now()
    start, _ = _window(now)
    _state_db(home.root, [('openai-api-primary', now - 60, 3, 100, 20), ('openai-api-primary', now - 30, 2, 50, 10),
                          ('openrouter', now - 10, 1, 7, 3), ('anthropic', now - 10, 9, 9, 9),
                          ('claude-api', start - 10, 4, 4, 4)])  # last month: not counted
    db_bytes = (home.root / 'state.db').read_bytes()
    assert client.get(P).json()['api_spend'] is None  # metadata never fetches
    assert curl.calls == []
    response = client.get(P + '/api-spend', params={'refresh': 1})
    assert response.status_code == 200 and response.headers['cache-control'] == 'private, no-store'
    body = response.json()
    assert body['cloudgauge_version'] == 1 and body['profile_id'] == 'default'
    spend = body['api_spend']
    days = (_window(now)[1] - start) // 86400
    assert spend['status'] == 'ok' and spend['activity_available'] is True
    assert spend['period_start'] == datetime.fromtimestamp(start, UTC).isoformat().replace('+00:00', 'Z')
    primary, secondary = spend['orgs']
    assert primary == {'id': 'primary', 'label': 'Primary', 'family': 'openai', 'status': 'reported',
                       'usd': pytest.approx(days * 1.25 + 0.5), 'today_usd': 0.5, 'through': spend['as_of']}
    assert secondary['status'] == 'reported' and secondary['label'] == 'Partner'
    assert spend['routes'] == [
        {'id': 'openai-api-primary', 'label': 'Primary', 'family': 'openai', 'calls': 5, 'input_tokens': 150, 'output_tokens': 30},
        {'id': 'claude-api', 'label': 'Primary', 'family': 'anthropic', 'calls': 0, 'input_tokens': 0, 'output_tokens': 0},
        {'id': 'openrouter', 'label': 'OpenRouter', 'family': 'openrouter', 'calls': 1, 'input_tokens': 7, 'output_tokens': 3},
    ]
    assert (home.root / 'state.db').read_bytes() == db_bytes
    assert client.get(P).json()['api_spend'] == spend  # warm cache now rides on metadata
    text = response.text + client.get(P).text + caplog.text
    assert not any(secret in text for secret in SECRETS)
    assert len(curl.calls) == 3  # primary costs, secondary costs via op, secondary identity check
    client.get(P + '/api-spend', params={'refresh': 1})
    assert len(curl.calls) == 3  # 15s refresh fence


@pytest.mark.parametrize('case', ['verify-mismatch', 'same-org-as-primary', 'no-verify-key'])
def test_unverifiable_secondary_org_is_unavailable_never_zero(client, home, curl, monkeypatch, case):
    if case == 'verify-mismatch':
        curl.orgs[SECONDARY_PROJECT] = b'org-c'
    elif case == 'same-org-as-primary':
        curl.orgs[SECONDARY_ADMIN] = curl.orgs[SECONDARY_PROJECT] = b'org-a'
    else:
        monkeypatch.delenv('FIXTURE_PROJECT_KEY')
    spend = client.get(P + '/api-spend').json()['api_spend']
    assert spend['status'] == 'partial'
    assert spend['orgs'][1] == {'id': 'secondary', 'label': 'Partner', 'family': 'openai', 'status': 'unavailable',
                                'usd': None, 'today_usd': None, 'through': None}


def _amounts(report, field, value):
    for day in report['data']:
        day['results'][0]['amount'][field] = value
    return report


def _gap(report):
    report['data'] = report['data'][1:] if len(report['data']) > 2 else [{'start_time': 1, 'end_time': 2, 'results': []}]
    return report


_BAD_COSTS = {
    'http-error': lambda now: subprocess.CalledProcessError(22, 'curl'),
    'timeout': lambda now: subprocess.TimeoutExpired('curl', 18),
    'has-more': lambda now: costs(now, has_more=True),
    'gap': lambda now: _gap(costs(now)),
    'currency': lambda now: _amounts(costs(now), 'currency', 'eur'),
    'non-finite': lambda now: _amounts(costs(now), 'value', float('nan')),
}


def _orgs_without_verify_key(home):
    from hermes_cli.config_backend import write_config_key
    write_config_key(home.root / 'config.yaml', 'cloudseed_mobile.api_spend_orgs', [
        {'id': 'primary', 'label': 'Primary', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_KEY'},
        {'id': 'secondary', 'label': 'Partner', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_SECONDARY_KEY'}])


def test_secondary_without_verify_key_needs_a_primary_answer(client, home, curl, monkeypatch):
    _orgs_without_verify_key(home)
    monkeypatch.setenv('FIXTURE_ADMIN_SECONDARY_KEY', SECONDARY_ADMIN)
    monkeypatch.setattr(api_spend, 'REFRESH_RETRY', 0)
    assert [o['status'] for o in client.get(P + '/api-spend').json()['api_spend']['orgs']] == ['reported', 'reported']
    # The partner slot holds a key for the primary's own org while the primary read fails:
    # with nothing to compare against, it is unverifiable, never the primary's spend.
    curl.orgs[SECONDARY_ADMIN] = curl.orgs[ADMIN]
    curl.replies[(ADMIN, api_spend.COSTS_URL.split('?')[0])] = subprocess.CalledProcessError(22, 'curl')
    spend = client.get(P + '/api-spend', params={'refresh': 1}).json()['api_spend']
    assert [o['status'] for o in spend['orgs']] == ['unavailable', 'unavailable'] and spend['status'] == 'unavailable'


def test_collection_straddling_utc_midnight_still_answers_its_request(tmp_path, monkeypatch):
    import time as real_time
    midnight = 1_798_761_600  # a UTC midnight
    clock = [midnight - 5]
    monkeypatch.setattr(api_spend, 'time', SimpleNamespace(time=lambda: clock[0], monotonic=real_time.monotonic))
    asked = []

    def make_job(now):
        asked.append(now)

        def job():
            clock[0] = midnight + 5  # the reads finish after midnight
            return {'as_of': now}
        return job
    report = api_spend.refresh(tmp_path, 'fixture-key', make_job, force=True)
    assert asked == [midnight - 5] and report == {'as_of': midnight - 5}
    assert api_spend.refresh(tmp_path, 'fixture-key', make_job, force=False) == {'as_of': midnight + 5}  # new day, new read
    assert asked == [midnight - 5, midnight + 5]


@pytest.mark.parametrize('case', list(_BAD_COSTS))
def test_failed_or_partial_costs_are_unavailable(client, home, curl, case):
    curl.replies[(ADMIN, api_spend.COSTS_URL.split('?')[0])] = _BAD_COSTS[case](_now())
    primary = client.get(P + '/api-spend').json()['api_spend']['orgs'][0]
    assert primary['status'] == 'unavailable' and primary['usd'] is None


def test_missing_credentials_ask_for_an_admin_key(client, home, curl, monkeypatch):
    monkeypatch.delenv('FIXTURE_ADMIN_KEY')
    home.ref.unlink()
    spend = client.get(P + '/api-spend').json()['api_spend']
    assert spend['status'] == 'needs_admin_key' and [o['status'] for o in spend['orgs']] == ['needs_admin_key'] * 2
    assert curl.calls == [] and spend['activity_available'] is False  # no state.db in this home


def test_a_reference_without_a_usable_op_is_unavailable(client, home, curl, monkeypatch):
    monkeypatch.delenv('FIXTURE_OP_TOKEN')
    assert [o['status'] for o in client.get(P + '/api-spend').json()['api_spend']['orgs']] == ['reported', 'unavailable']


def test_vault_onepassword_settings_also_resolve_the_reference(client, home, curl):
    from hermes_cli.config_backend import write_config_key
    write_config_key(home.root / 'config.yaml', 'secrets', {})
    write_config_key(home.root / 'config.yaml', 'vault.onepassword',
                     {'binary_path': str(home.op), 'service_account_token_env': 'FIXTURE_OP_TOKEN'})
    assert [o['status'] for o in client.get(P + '/api-spend').json()['api_spend']['orgs']] == ['reported', 'reported']
    assert any(argv[0] == str(home.op) for argv, _ in curl.calls)


def test_spend_cache_is_scoped_to_config_and_utc_day(client, home, curl):
    from hermes_cli.config_backend import write_config_key
    client.get(P + '/api-spend')
    cfg = accounts._owner_config('default')
    key = accounts._api_spend_scope('default', cfg)[2]
    now = _now()
    assert api_spend.cached(home.root.resolve(), key, now) is not None
    assert api_spend.cached(home.root.resolve(), key, now + 86400) is None  # UTC midnight rollover
    write_config_key(home.root / 'config.yaml', 'cloudseed_mobile.api_spend_orgs',
                     [{'id': 'primary', 'label': 'Renamed', 'family': 'openai', 'admin_key_env': 'FIXTURE_ADMIN_KEY'}])
    assert client.get(P).json()['api_spend'] is None
    assert client.get(P + '/api-spend').json()['api_spend']['orgs'][0]['label'] == 'Renamed'


def test_named_profile_and_unconfigured_home_have_no_spend(client, home, curl, monkeypatch):
    from hermes_cli.config_backend import write_config_key
    named = home.root / 'profiles' / 'b'
    named.mkdir(parents=True)
    (named / 'config.yaml').write_text('{}')
    assert client.get(P + '/api-spend', params={'profile': 'b'}).json()['api_spend'] is None
    write_config_key(home.root / 'config.yaml', 'cloudseed_mobile', {})
    assert client.get(P + '/api-spend').json()['api_spend'] is None
    assert curl.calls == []


@pytest.mark.parametrize('entry', [
    {'id': 'Primary'}, {'id': 'sk-x'}, {'label': 'someone@example.invalid'}, {'label': 'x' * 41}, {'family': 'anthropic'},
    {'admin_key_env': 'BAD-NAME'}, {'admin_key_env': None}, {'verify_key_env': '1BAD'}, {'admin_key_ref_file': 7},
], ids=['upper-id', 'key-shaped-id', 'email-label', 'long-label', 'family', 'env-name', 'no-env', 'verify-env', 'ref-type'])
def test_org_config_is_strictly_validated(entry):
    good = {'id': 'primary', 'label': 'Primary', 'family': 'openai', 'admin_key_env': 'OPENAI_ADMIN_KEY'}
    assert [o.id for o in api_spend.parse_orgs([good, good])] == ['primary']  # duplicate ids keep the first
    assert api_spend.parse_orgs([{**good, **entry}]) == ()
    assert api_spend.parse_orgs('primary') == ()


def _symlinked(home):
    target = home.host / '.config' / 'real.ref'
    home.ref.rename(target)
    home.ref.symlink_to(target)


def _outside(home):
    (home.host / 'elsewhere.ref').write_text(REFERENCE)
    (home.host / 'elsewhere.ref').chmod(0o600)
    return '~/.config/../elsewhere.ref'


_BAD_REFERENCES = {  # each breaks the good file (or names another one) and returns the configured path
    'mode': lambda home: home.ref.chmod(0o640),
    'symlink': _symlinked,
    'outside': _outside,
    'relative': lambda home: '.config/cloudgauge/secondary.ref',
    'content': lambda home: home.ref.write_text('op://vault/item/password'),
    'size': lambda home: home.ref.write_text(REFERENCE + ' ' * 200),
    'missing': lambda home: home.ref.unlink(),
}


@pytest.mark.parametrize('case', list(_BAD_REFERENCES))
def test_reference_file_must_be_a_private_op_reference_under_config(home, case):
    raw = '~/.config/cloudgauge/secondary.ref'
    assert api_spend.read_reference(raw, home.host) == REFERENCE
    configured = _BAD_REFERENCES[case](home)
    assert api_spend.read_reference(configured if isinstance(configured, str) else raw, home.host) is None


def test_cost_math_keeps_today_provisional_and_handles_the_first_of_the_month():
    start = 1_798_761_600  # a UTC midnight
    day = lambda t, v: {'start_time': t, 'end_time': t + 86400, 'results': [{'amount': {'value': v, 'currency': 'USD'}}]}
    report = {'has_more': False, 'next_page': None, 'data': [day(start, 0.1), day(start + 86400, 0.2)]}
    assert api_spend.organization_cost(report, start, start + 86400) == (pytest.approx(0.3), 0.2)
    assert api_spend.organization_cost({**report, 'data': [day(start, 0.1)]}, start, start + 86400) == (0.1, None)
    assert api_spend.organization_cost({**report, 'data': [day(start, 4.0)]}, start, start) == (4.0, 4.0)
    assert api_spend.organization_cost({**report, 'data': [day(start + 43200, 1)]}, start, start + 86400) == (None, None)
    assert api_spend.organization_cost({**report, 'next_page': 'cursor'}, start, start + 86400) == (None, None)
    # Decimal sums: binary float drift never shows up as fractions of a cent.
    many = {'has_more': False, 'data': [day(start + i * 86400, 0.1) for i in range(30)]}
    assert api_spend.organization_cost(many, start, start + 29 * 86400)[0] == 3.0


def test_local_activity_is_read_only_and_bounded(tmp_path):
    db = tmp_path / 'state.db'
    _state_db(tmp_path, [('claude-api', 10, 2, 3, 4), ('claude-api', 20, True, 1, 1)])
    before = db.read_bytes()
    assert api_spend.local_activity(db, ['claude-api'], 0, 100) == {'claude-api': (3, 4, 5)}
    assert api_spend.local_activity(tmp_path / 'missing.db', ['claude-api'], 0, 100) is None
    assert db.read_bytes() == before and not (tmp_path / 'missing.db').exists()
    os.chmod(db, 0o400)  # a read-only open works on a read-only file
    assert api_spend.local_activity(db, ['claude-api'], 0, 15) == {'claude-api': (2, 3, 4)}
