"""Mobile history negotiation on the authenticated Webapp HTTP/WS mount."""
import asyncio
import json
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from gateway.run_api import GatewayRuntimeAPI
from gateway.session_authority import LiveSession, SessionAuthority
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.dashboard_auth import register_provider
from hermes_cli.dashboard_auth import registry as auth_registry
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import MessageId, SessionId
from persistence.sqlite.conversation.messages import SQLiteMessageRepository
from persistence_assembly import open_persistence, profile_scope
from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider, _sign
from tui_gateway import server
from tui_gateway import ws as gateway_ws

_CHAT = SessionId('fixture-chat')
_OTHER = SessionId('unrelated-chat')
_ORIGIN = 'https://mobile.fixture.test'
_WS = 'wss://mobile.fixture.test/api/ws'
_PHONE = 'HermesMobile/123'
_INGEST = '/api/plugins/cloudseed_mobile/flight-recorder/batch'
_HISTORY = '/api/sessions/{session_id}/messages'


class MountedPhone:
    def __init__(self, client, app, store, auth):
        self.client, self.app, self.store, self.auth = client, app, store, auth

    def rest(self, path=_HISTORY.format(session_id=_CHAT), *, authenticated=True, **query):
        params = dict(limit=3, order='latest', include_compacted=True, display_only=True, inline_images=False)
        params = {key: value for key, value in (params | query).items() if value is not None}
        return self.client.get(path, params=params, headers=self.auth if authenticated else {})

    @contextmanager
    def socket(self, ua=_PHONE):
        result = self.client.post('/api/auth/ws-ticket', json={}, headers=self.auth)
        assert result.status_code == 200, result.status_code
        protocols = ['hermes-gateway-v1', 'hermes-gateway-ticket.' + result.json()['ticket']]
        with self.client.websocket_connect(_WS, headers={'User-Agent': ua}, subprotocols=protocols) as socket:
            assert socket.accepted_subprotocol == 'hermes-gateway-v1'
            yield socket

    def append(self, role, text, *, session_id=_CHAT, **kwargs):
        return int(self.store.messages.append(session_id, NewMessage(role=role, content=text, **kwargs)))


def _call(ws, method, **params):
    ws.send_json({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params})
    for _ in range(40):
        frame = ws.receive_json()
        if frame.get('id') == method:
            return frame
    pytest.fail(f'no {method} response')


@pytest.fixture
def phone(tmp_path, monkeypatch):
    home = tmp_path / 'hermes'
    home.mkdir()
    (home / 'config.yaml').write_text('cloudseed_mobile:\n  owner_provider: stub\n  owner_user_id: fixture-owner\n')
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(server, '_hermes_home', home)
    monkeypatch.setattr(server, '_sessions', {})

    # Keep the real dispatcher and transcript hydrator; the fixture doesn't need a model connection.
    def hold_model_build(_sid, record):
        record['agent_build_started'] = True

    monkeypatch.setattr(server, '_start_agent_build', hold_model_build)
    # Listener background jobs outlive individual sockets; they have no role in this mount.
    monkeypatch.setattr(gateway_ws, '_start_backend_liveness', lambda: None)
    monkeypatch.setattr(server, '_ensure_skin_watcher', lambda: None)
    monkeypatch.setattr(server, '_ensure_lease_watcher', lambda: None)
    from hermes_cli import web_server, webapp_sign_in

    monkeypatch.setattr('hermes_cli.mcp_startup.start_deferred_mcp_discovery_now', lambda: None)

    app = web_server.app
    with ExitStack() as stack:
        store = stack.enter_context(open_persistence(profile_scope(home=home), eager=True))
        store.sessions.create(NewSession(session_id=_CHAT, source='desktop', cwd='/'))
        store.sessions.create(NewSession(session_id=_OTHER, source='desktop', cwd='/'))
        runner = SimpleNamespace(_draining=False, _running=True, session_runtime_descriptor={'state': 'ready'})
        authority = SessionAuthority(runner, profile_id=str(home), instance_id='fixture-instance', persistence=store,
                                     epoch=store.runtime.begin_epoch(instance_id='fixture-instance'))
        runner.session_authority = authority
        for name, value in {
            'auth_required': True, 'bound_host': '127.0.0.1', 'bound_port': 9120,
            'trusted_public_hosts': ('mobile.fixture.test',), 'trusted_public_origins': (_ORIGIN,),
            'ui_surface': 'webapp', 'webapp_home': home, 'session_relay': None,
            'session_authority': authority, 'gateway_runner': runner,
        }.items():
            monkeypatch.setattr(app.state, name, value, raising=False)

        provider = StubAuthProvider()
        register_provider(provider)
        stack.callback(auth_registry.restore_registration, provider.name, provider, None)
        bearer = _sign({'sub': 'fixture-owner', 'email': 'owner@example.test', 'name': 'Fixture',
                        'org_id': 'fixture-org', 'exp': int(time.time()) + 600})
        req = Request({'type': 'http', 'app': app, 'headers': []})
        webapp_sign_in.gave_native_app(req, provider.verify_session(access_token=bearer))
        wrapped = GatewayRuntimeAPI(app, runner, SimpleNamespace(state=app.state))
        client = TestClient(wrapped, base_url=_ORIGIN, client=('198.51.100.12', 9383), raise_server_exceptions=False)
        stack.callback(client.close)
        fixture = MountedPhone(client, app, store, {'Authorization': f'Bearer {bearer}', 'User-Agent': _PHONE})
        fixture.append('user', 'Opening question')
        fixture.append('assistant', 'Opening answer')
        yield fixture


def test_optional_proof_failure_reuses_authenticated_latest_page(phone, monkeypatch):
    phone.append('user', 'Follow up')
    phone.append('assistant', 'Newest answer')
    normal = phone.rest().raise_for_status().json()

    def unavailable(*_):
        raise sqlite3.OperationalError('fixture proof unavailable')

    monkeypatch.setattr(SQLiteMessageRepository, 'read_history_delta', unavailable)
    baseline = phone.rest(return_cursor=True)
    assert baseline.status_code == 200 and baseline.json() == normal
    reset = phone.rest(after_row_id=2, have_cursor='a' * 64, order=None)
    assert reset.status_code == 200 and reset.json() == normal | {'delta_status': 'reset'}
    assert phone.rest(return_cursor=True, authenticated=False).status_code == 401
    assert phone.rest('/api/sessions/no-such-chat/messages', return_cursor=True).status_code == 404

    def refused(*_):
        raise HTTPException(403, 'fixture authority refusal')

    with monkeypatch.context() as deny:
        deny.setattr(SQLiteMessageRepository, 'read_history_delta', refused)
        assert phone.rest(return_cursor=True).status_code == 403

    monkeypatch.setattr(SQLiteMessageRepository, 'read_transcript_page', unavailable)
    assert phone.rest(return_cursor=True).status_code == 500
    assert phone.rest(after_row_id=2, have_cursor='a' * 64).status_code == 500


def test_negotiated_versions_follow_the_mounted_rpc_and_http_handlers(phone, monkeypatch):
    baseline = phone.rest(return_cursor=True).raise_for_status().json()
    params = {'session_id': _CHAT, 'have_row_id': baseline['tip_row_id'], 'have_cursor': baseline['history_cursor']}
    with phone.socket() as ws:
        versions = _call(ws, 'mobile.capabilities')['result']['feature_versions']
        assert versions['resume_delta'] == versions['location_pulse'] == 1
        assert versions['messages_slim_preview'] == versions['messages_etag'] == 1
        assert versions['flight_recorder_extensions'] == 2
        frame = _call(ws, 'session.resume', **params, defer_history=True, omit_messages=True)
        assert frame['result']['delta_rows'] == []
    assert phone.client.post(_INGEST, json={}).status_code == 401

    with phone.socket('FixtureBrowser/1') as ws:
        versions = _call(ws, 'mobile.capabilities')['result']['feature_versions']
        assert 'resume_delta' not in versions and versions['flight_recorder_extensions'] == 2
        frame = _call(ws, 'session.resume', **params)
        assert frame['error']['code'] == 4001
        assert frame['error']['data']['reason'] == 'invalid_params'

    # Removing only v2/flag downgrades advertised version cleanly to 1 (v1 still intact).
    routes = phone.app.router.routes
    monkeypatch.setattr(
        phone.app.router, 'routes',
        [r for r in routes if getattr(r, 'path', '') != '/api/plugins/cloudseed_mobile/flight-recorder/v2/flag'],
    )
    with phone.socket() as ws:
        versions = _call(ws, 'mobile.capabilities')['result']['feature_versions']
        assert versions['flight_recorder_extensions'] == 1

    # A mounted v1 batch alone cannot promise the flag receiver. Neither legacy spelling counts.
    missing = {_HISTORY, '/api/plugins/cloudseed_mobile/flight-recorder/v1/flag'}
    monkeypatch.setattr(phone.app.router, 'routes', [r for r in routes if getattr(r, 'path', '') not in missing])
    with phone.socket() as ws:
        versions = _call(ws, 'mobile.capabilities')['result']['feature_versions']
        assert {'resume_delta', 'messages_slim_preview', 'messages_etag', 'flight_recorder_extensions'}.isdisjoint(versions)
        frame = _call(ws, 'session.resume', session_id=_CHAT, defer_history=True, omit_messages=True)
        assert 'delta_status' not in frame['result']


@pytest.mark.parametrize('ua', [_PHONE, 'FixtureBrowser/1'], ids=['phone', 'canonical'])
@pytest.mark.parametrize('recorder', ['malformed-consent', 'discovery-failure', 'config-backend-unavailable', 'disabled'])
def test_unavailable_recorder_does_not_block_chat(phone, monkeypatch, caplog, ua, recorder):
    # Keep the real mounted route, changing only recorder discovery or current profile consent.
    assert any(getattr(route, 'path', None) == _INGEST for route in phone.app.router.routes)
    baseline = phone.rest(return_cursor=True).raise_for_status().json()
    discovery_calls = []
    if recorder in {'discovery-failure', 'config-backend-unavailable'}:
        error_type = OSError if recorder == 'discovery-failure' else ConfigBackendUnavailable

        def unavailable(*_args, **_kwargs):
            discovery_calls.append(True)
            raise error_type('fixture discovery payload must stay out of logs')

        monkeypatch.setattr('hermes_cli.web_server._get_dashboard_plugins', unavailable)
    else:
        disabled = '{entry: invalid}' if recorder == 'malformed-consent' else 'cloudseed_mobile'
        config = phone.app.state.webapp_home / 'config.yaml'
        config.write_text(config.read_text() + f'plugins:\n  disabled: [{disabled}]\n')

    if ua != _PHONE:
        # A resident canonical chat, independent of Desktop history-adoption setup.
        chat_id = SessionId('fixture-canonical-chat')
        phone.store.sessions.create(NewSession(session_id=chat_id, source='test'))
        phone.app.state.session_authority.sessions[chat_id] = LiveSession(None, 'fixture-route')
    else:
        chat_id = _CHAT
    with phone.socket(ua) as ws:
        # Older clients never negotiate; their first normal chat call still succeeds.
        legacy_params = {'defer_history': True, 'omit_messages': True} if ua == _PHONE else {}
        old = _call(ws, 'session.resume', session_id=chat_id, **legacy_params)
        assert 'result' in old, old.get('error')
        assert old['result'].get('stored_session_id', old['result'].get('resumed')) == chat_id
        assert 'delta_status' not in old['result'] and not discovery_calls
        caps = _call(ws, 'mobile.capabilities')['result']
        assert 'flight_recorder_extensions' not in caps['feature_versions']
        assert 'flight_recorder_extensions' not in caps['features']
        assert (caps['feature_versions'].get('resume_delta') == 1) == (ua == _PHONE)
        params = {'session_id': chat_id, 'have_row_id': baseline['tip_row_id'], 'have_cursor': baseline['history_cursor']}
        reply = _call(ws, 'session.resume', **params, **legacy_params)
        if ua == _PHONE:
            assert reply['result']['delta_status'] == 'append' and reply['result']['delta_rows'] == []
        else:
            assert reply['error']['code'] == 4001
    assert 'fixture discovery payload must stay out of logs' not in caplog.text
    if recorder == 'disabled':
        assert phone.client.post(_INGEST, headers=phone.auth, json={}).status_code == 404


@pytest.mark.asyncio
async def test_recorder_probe_checks_bound_profile_and_requires_readable_consent(phone, monkeypatch):
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.web_routers.chat_ws import _advertise_flight_recorder

    ws = SimpleNamespace(scope={}, app=phone.app)

    async def versions(home):
        result = {'features': [], 'feature_versions': {}}
        with bind_profile_scope(home, hydrate_secrets=False):
            await _advertise_flight_recorder(ws, result)
        return result['feature_versions']

    home = phone.app.state.webapp_home
    sibling = home / 'profiles' / 'fixture-sibling'
    sibling.mkdir(parents=True)
    (sibling / 'config.yaml').write_text('plugins:\n  disabled: [cloudseed_mobile]\n')
    assert await versions(home) == {'flight_recorder_extensions': 2}
    assert await versions(sibling) == {}

    def unreadable():
        raise OSError('fixture unreadable consent')

    monkeypatch.setattr('hermes_cli.config.load_config_readonly', unreadable)
    assert await versions(home) == {}


def test_tagged_config_fallback_withholds_recorder_until_read_recovers(phone):
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_read_errors import FailedConfigRead

    path = phone.app.state.webapp_home / 'config.yaml'
    good = path.read_text() + 'plugins:\n  enabled: [cloudseed_mobile]\n'
    path.write_text(good)
    warm = load_config_readonly()
    assert not isinstance(warm, FailedConfigRead)
    assert 'cloudseed_mobile' in warm['plugins']['enabled']

    baseline = phone.rest(return_cursor=True).raise_for_status().json()
    params = dict(session_id=_CHAT, defer_history=True, omit_messages=True)
    with phone.socket() as ws:
        before = _call(ws, 'mobile.capabilities')['result']
        assert before['feature_versions']['flight_recorder_extensions'] == 2
        path.write_text('plugins: [\n')
        fallback = load_config_readonly()
        assert isinstance(fallback, FailedConfigRead)
        assert fallback['plugins'] == warm['plugins']  # Last-known-good, not an empty default.

        old = _call(ws, 'session.resume', **params)['result']
        assert old.get('stored_session_id', old.get('resumed')) == _CHAT and 'delta_status' not in old
        during = _call(ws, 'mobile.capabilities')['result']
        assert during['feature_versions']['resume_delta'] == 1
        row = phone.append('assistant', 'Synthetic reply during a config read failure')
        suffix = _call(ws, 'session.resume', **params, have_row_id=baseline['tip_row_id'],
                       have_cursor=baseline['history_cursor'])['result']
        assert suffix['delta_status'] == 'append'
        assert [message['id'] for message in suffix['delta_rows']] == [row]
        assert 'flight_recorder_extensions' not in during['feature_versions']
        assert 'flight_recorder_extensions' not in during['features']

        path.write_text(good)
        assert not isinstance(load_config_readonly(), FailedConfigRead)
        after = _call(ws, 'mobile.capabilities')['result']
        assert after['feature_versions'] == before['feature_versions']
        assert after['features'] == before['features']


@pytest.mark.asyncio
async def test_optional_recorder_probe_propagates_cancellation(phone, monkeypatch, caplog):
    from hermes_cli.web_routers.chat_ws import _advertise_flight_recorder

    entered = asyncio.Event()

    async def wait_for_cancellation(*_args, **_kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr('hermes_cli.web_server_dashboard._plugin_api_request_refused', wait_for_cancellation)
    result = {'features': ['resume_delta'], 'feature_versions': {'resume_delta': 1}}
    task = asyncio.create_task(_advertise_flight_recorder(SimpleNamespace(scope={}, app=phone.app), result))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert result == {'features': ['resume_delta'], 'feature_versions': {'resume_delta': 1}}
    assert 'availability probe failed' not in caplog.text


def recorder_body(action, *, profile='default', extended=True):
    timestamp = 1_800_000_000_000
    events = [{'kind': 'lifecycle', 't': timestamp, 'state': 'foreground'}]
    if extended:
        events.append({'kind': 'network', 't': timestamp + 1, 'status': 'satisfied',
                       'expensive': False, 'constrained': False, 'iface': 'wifi'})
    identity = {'batch_seq': 1} if action == 'batch' else {
        'flag_id': '00000000-0000-4000-8000-000000000002', 't': timestamp, 'screen': 'chat',
    }
    return {'profile': profile, 'schema': 1, 'install_id': '00000000-0000-4000-8000-000000000001',
            'app_build': '123', 'os_version': '27.0', 'device_class': 'iPhone18,4', 'events': events, **identity}


@pytest.mark.parametrize('action', ['batch', 'flag'])
def test_versioned_recorder_alias_uses_same_mounted_owner_profile_and_store(phone, action):
    prefix = '/api/plugins/cloudseed_mobile/flight-recorder'
    alias = f'{prefix}/v1/{action}'
    legacy = f'{prefix}/{action}'
    home = phone.app.state.webapp_home
    disabled = home / 'profiles' / 'fixture-disabled'
    enabled = home / 'profiles' / 'fixture-enabled'
    for profile, config in ((disabled, 'plugins:\n  disabled: [cloudseed_mobile]\n'), (enabled, '{}\n')):
        profile.mkdir(parents=True)
        (profile / 'config.yaml').write_text(config)

    with phone.socket() as ws:
        assert _call(ws, 'mobile.capabilities')['result']['feature_versions']['flight_recorder_extensions'] == 2

    body = recorder_body(action, profile=enabled.name)
    for path in (alias, legacy):
        assert phone.client.post(path, json=body).status_code == 401
        for profile, expected in ((disabled.name, 404), ('fixture-missing', 404), ('default', 403)):
            refused_body = body | {'profile': profile} if expected == 404 else body
            response = phone.client.post(path, params={'profile': profile}, json=refused_body, headers=phone.auth)
            assert response.status_code == expected, response.text
        response = phone.client.post(path, params={'profile': enabled.name}, content=b'x' * (1024 * 1024 + 1),
                                     headers=phone.auth)
        assert response.status_code == 413, response.text
        response = phone.client.post(path, params={'profile': enabled.name}, json=body | {'schema': 100},
                                     headers=phone.auth)
        assert response.status_code == 400, response.text

    recorder_root = home / 'mobile' / 'flight-recorder'
    assert not recorder_root.exists()
    target = {'profile': enabled.name}
    receipt = phone.client.post(alias, params=target, json=body, headers=phone.auth).raise_for_status().json()
    assert receipt['ok'] is True and receipt['duplicate'] is False and receipt['receipt_id']
    assert receipt['dropped_invalid_events'] == receipt['dropped_unknown_spans'] == 0
    if action == 'batch':
        assert receipt['accepted'] == len(body['events'])
        (stored,) = recorder_root.glob('events/*.jsonl')
    else:
        (stored,) = recorder_root.glob('flags/*/*/flag.json')
    record = json.loads(stored.read_text())
    assert record['profile'] == enabled.name and record['events'] == body['events']

    # A lost receipt can be retried through either alias without a second copy or a changed ID.
    for path in (alias, legacy):
        retry = phone.client.post(path, params=target, json=body, headers=phone.auth).raise_for_status().json()
        assert retry['duplicate'] is True and retry['receipt_id'] == receipt['receipt_id']
        conflict = phone.client.post(path, params=target, json=body | {'events': body['events'][:1]}, headers=phone.auth)
        assert conflict.status_code == 409 and conflict.json()['code'] == 'seq_conflict'
    assert json.loads(stored.read_text()) == record


def collect_resume_frames(phone):
    """Capture real frames, including unchanged-runtime return with and without retained events."""
    legacy = phone.rest().raise_for_status().json()
    baseline = phone.rest(return_cursor=True).raise_for_status().json()
    params = {'session_id': _CHAT, 'defer_history': True, 'omit_messages': True}
    delta = {'have_row_id': baseline['tip_row_id'], 'have_cursor': baseline['history_cursor']}
    with phone.socket() as ws:
        caps = _call(ws, 'mobile.capabilities')
        old = _call(ws, 'session.resume', **params)
        same = _call(ws, 'session.resume', **params, **delta)
        runtime = same['result']['session_id']
        cut = same['result']['stream_snapshot']
        assert same['result']['delta_status'] == 'append' and same['result']['delta_rows'] == []
        first = phone.append('user', 'Synthetic follow-up')
        foreign = phone.append('assistant', 'Unrelated synthetic reply', session_id=_OTHER)
        final = phone.append('assistant', 'Synthetic newest reply')
        append = _call(ws, 'session.resume', **params, **delta)
        assert append['result']['session_id'] == runtime
        assert append['result']['stream_snapshot']['epoch'] == cut['epoch']
        assert append['result']['delta_status'] == 'append'
        assert [r['id'] for r in append['result']['delta_rows']] == [first, final]
        empty_replay = _call(ws, 'session.events.since', session_id=runtime, last_seen=cut['baseline_seq'])
        assert empty_replay['result']['events'] == []
        rest = phone.rest(after_row_id=delta['have_row_id'], have_cursor=delta['have_cursor'], limit=100).json()
        assert rest['messages'] == append['result']['delta_rows']
        receipt = {'row_ids': [first, final], 'complete': True, 'user_row_id': first,
                   'user_row_ids': [first], 'final_assistant_row_id': final}

        def end(status, proof):
            server._emit('message.start', runtime, {})
            server._emit('message.complete', runtime, {'status': status, 'text': 'Synthetic newest reply',
                                                      'persisted_turn': proof})
            frame = _call(ws, 'session.resume', **params, **delta)
            assert frame['result']['stream_snapshot']['epoch'] == cut['epoch']
            return frame

        terminal = end('complete', receipt)
        assert terminal['result']['delta_status'] == 'append'
        assert terminal['result']['delta_rows'] == append['result']['delta_rows']
        retained = _call(ws, 'session.events.since', session_id=runtime, last_seen=cut['baseline_seq'])
        assert [e['type'] for e in retained['result']['events']][-1] == 'message.complete'
        stale = _call(ws, 'session.resume', **params, **(delta | {'have_cursor': '0' * 64}))
        assert stale['result']['delta_status'] == 'reset'
        rest_stale = phone.rest(after_row_id=delta['have_row_id'], have_cursor='0' * 64, limit=100).json()
        for label, status, proof in (
            ('interrupted', 'interrupted', None),
            ('partial', 'complete', receipt | {'complete': False}),
            ('foreign_row_below_tip', 'complete', receipt | {'final_assistant_row_id': foreign, 'row_ids': [first, foreign]}),
            ('wrong_role', 'complete', {'row_ids': [baseline['tip_row_id'], first], 'complete': True,
                                       'user_row_id': baseline['tip_row_id'], 'final_assistant_row_id': first}),
        ):
            reset = end(status, proof)['result']
            assert reset['delta_status'] == 'reset' and 'delta_rows' not in reset, label
        legacy_terminal = _call(ws, 'session.resume', **params)['result']
        assert legacy_terminal['stream_snapshot']['stream']['terminal']['status'] == 'complete'
        assert 'delta_status' not in legacy_terminal
        # Publish a complete terminal again, then rewrite without generating any legacy replay.
        fresh_cut = end('complete', receipt)['result']['stream_snapshot']
        assert phone.store.messages.set_user_message_content(_CHAT, MessageId(1), 'Edited opening question')
        rewrite = _call(ws, 'session.resume', **params, **delta)
        assert rewrite['result']['delta_status'] == 'reset'
        rewrite_replay = _call(ws, 'session.events.since', session_id=runtime, last_seen=fresh_cut['baseline_seq'])
        assert rewrite_replay['result']['events'] == []
        rewrite_page = phone.rest(return_cursor=True, limit=100).raise_for_status().json()
        assert rewrite_page['messages'][0]['content'] == 'Edited opening question'

    return {
        'legacy': legacy, 'base': baseline, 'empty': same['result'], 'rpc': append['result'],
        'rest': rest, 'reset': stale['result'], 'rest_reset': rest_stale,
        'rewrite_page': rewrite_page,
        'rpc_envelopes': {'legacy': old, 'empty': same, 'append': append, 'reset': stale, 'capabilities': caps,
                          'empty_replay': empty_replay, 'complete_append': terminal, 'retained_replay': retained,
                          'rewrite_reset': rewrite, 'rewrite_empty_replay': rewrite_replay},
    }


def test_resume_delta_requires_a_quiet_or_complete_visible_cut(phone):
    frames = collect_resume_frames(phone)
    assert frames['rpc']['reply_row_id'] == frames['rpc']['tip_row_id']
