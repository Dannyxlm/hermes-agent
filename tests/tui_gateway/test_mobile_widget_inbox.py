"""The restricted widget reader uses real profile storage, RPC and HTTP authority."""
import uuid
import base64
import json

import pytest
from fastapi.testclient import TestClient

from persistence.sqlite.conversation.mobile import SQLiteMobileReads
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_methods_mobile import mobile_home, peer, rpc
from tests.tui_gateway.test_methods_mobile_push import push_service
from tui_gateway.mobile_widget_inbox import inbox_snapshot, WidgetInboxChanged


def register(peer, profile="ops", **overrides):
    peer.auth_identity = {"user_id": "fixture-owner", "provider": "fixture-auth"}
    params = dict(profile=profile, installation_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), read_token="12" * 32)
    params.update(overrides)
    result = rpc("mobile.widget.inbox.register", **params)
    assert "result" in result, result
    return params, result["result"]


def test_full_inbox_pages_read_markers_and_scoped_rotation(push_service, mobile_home, peer, monkeypatch):
    import os
    from agent.secret_scope import get_secret
    from hermes_constants import get_hermes_home
    from tui_gateway import mobile_widget_inbox
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    (mobile_home / 'profiles' / 'ops' / '.env').write_text('WIDGET_INBOX_SCOPE_FIXTURE=secondary-only\n')
    before = dict(os.environ)
    observed = []
    original = mobile_widget_inbox.page_attention
    def scoped_replies(rows, home):
        observed.append((Path(get_hermes_home()).resolve(), get_secret('WIDGET_INBOX_SCOPE_FIXTURE')))
        return original(rows, home)
    from pathlib import Path
    monkeypatch.setattr(mobile_widget_inbox, 'page_attention', scoped_replies)
    path = mobile_home / "profiles" / "ops" / "state.db"
    with SessionDB(db_path=path) as db:
        for n in range(125):
            sid = f"chat-{n}"
            db.create_session(sid, "desktop")
            db.append_message(sid, "assistant", f"fixture {n}")
    import sqlite3 as _sq
    with _sq.connect(path) as _c:
        _c.execute("UPDATE sessions SET last_read_at=0 WHERE id LIKE 'chat-%'")
        _c.execute("UPDATE sessions SET hidden=1 WHERE id='chat-0'")
        _c.execute("UPDATE sessions SET archived=1 WHERE id='chat-1'")
        _c.commit()
    params, receipt = register(peer)
    assert receipt['profile'] == 'ops'
    first = inbox_snapshot(push_service.store, params['read_token'])
    assert len(first['items']) == 100 and first['next_cursor']
    second = inbox_snapshot(push_service.store, params['read_token'], first['next_cursor'])
    rows = first['items'] + second['items']
    assert len({r['session_id'] for r in rows}) == 124
    assert second['next_cursor'] is None
    assert all(r['reply']['unread'] for r in rows if r['session_id'].startswith('chat-'))
    assert not any(r['session_id'] in {'chat-0', 'chat-1', 'root'} for r in rows)
    with _sq.connect(path) as _c:
        _c.execute("UPDATE sessions SET last_read_at=9999999999 WHERE id='chat-124'")
        _c.commit()
    retained = inbox_snapshot(push_service.store, params['read_token'], first['next_cursor'])
    assert retained['revision'] == first['revision']
    assert retained['items'] == second['items']
    changed = inbox_snapshot(push_service.store, params['read_token'])
    assert next(r for r in changed['items'] if r['session_id'] == 'chat-124')['reply']['unread'] is False
    # A -> B -> A changes grant identity; no old cursor can cross a profile switch.
    register(peer, **{**params, 'profile': 'default'})
    default = inbox_snapshot(push_service.store, params['read_token'])
    assert [r['session_id'] for r in default['items']] == ['root']
    register(peer, **params)
    with pytest.raises(WidgetInboxChanged):
        inbox_snapshot(push_service.store, params['read_token'], changed['next_cursor'])
    assert inbox_snapshot(push_service.store, params['read_token'])['profile'] == 'ops'
    assert observed[0] == (path.parent.resolve(), 'secondary-only')
    assert (mobile_home.resolve(), None) in observed
    assert observed[-1] == observed[0]
    assert dict(os.environ) == before


def test_inbox_capability_cannot_expand_authority_and_logout_wins(push_service, mobile_home, peer, monkeypatch):
    from hermes_cli import web_server
    from tui_gateway import mobile_widget_inbox
    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    params, _ = register(peer)
    monkeypatch.setattr(web_server.app.state, 'auth_required', False, raising=False)
    client = TestClient(web_server.app)
    headers = {'Authorization': 'Bearer ' + params['read_token']}
    route = '/api/mobile/widgets/snapshot'
    response = client.get(route + '?inbox=1', headers=headers)
    assert response.status_code == 200
    assert response.json()['profile'] == 'ops'
    assert response.headers['cache-control'] == 'no-store'
    assert client.get(route + '?inbox=1&cursor=invalid', headers=headers).status_code == 400
    page = response.json()
    stale_cursor = base64.urlsafe_b64encode(json.dumps({
        'offset': 100, 'grant': page['grant_id'], 'revision': 'older-revision',
        'epoch': page['inbox_summary_scope'].get('pending_epoch'),
    }).encode()).decode()
    assert client.get(route, params={'inbox': '1', 'cursor': stale_cursor}, headers=headers).status_code == 409
    for query in ('?inbox=1&profile=default', '?inbox=1&path=/etc/passwd', '?inbox=1&inbox=1', '?cursor=invalid'):
        assert client.get(route + query, headers=headers).status_code == 400
    for path in ('/api/sessions', '/api/config', route + '/extra'):
        assert client.get(path, headers=headers).status_code == 401
    assert client.post(route + '?inbox=1', headers=headers).status_code == 401
    peer.auth_identity = None
    assert rpc('mobile.widget.inbox.register', **params)['error']['code'] == 4403
    peer.auth_identity = {"user_id": "fixture-owner", "provider": "fixture-auth"}
    assert 'error' in rpc('mobile.widget.inbox.register', **{**params, 'profile': '../ops'})
    identity = {k: params[k] for k in ('installation_id', 'connection_id')}
    original = mobile_widget_inbox.page_attention
    def revoke(rows, home):
        result = original(rows, home)
        rpc('mobile.widget.unregister', **identity)
        return result
    monkeypatch.setattr(mobile_widget_inbox, 'page_attention', revoke)
    assert client.get(route + '?inbox=1', headers=headers).status_code == 401
    assert push_service.store.widget_reader(params['read_token']) is None


def test_inbox_retained_cut_skips_signature_then_expires_or_evicts(push_service, mobile_home, peer, monkeypatch):
    path = mobile_home / 'profiles' / 'ops' / 'state.db'
    with SessionDB(db_path=path) as db:
        for n in range(105):
            db.create_session(f'page-{n}', 'desktop')
    params, _ = register(peer)
    now = [1000.0]
    monkeypatch.setattr('time.monotonic', lambda: now[0])
    first = inbox_snapshot(push_service.store, params['read_token'])
    original = SQLiteMobileReads.widget_signature
    def forbidden(db):
        raise AssertionError('retained page recomputed signature')
    monkeypatch.setattr(SQLiteMobileReads, 'widget_signature', forbidden)
    assert inbox_snapshot(push_service.store, params['read_token'], first['next_cursor'])['revision'] == first['revision']
    monkeypatch.setattr(SQLiteMobileReads, 'widget_signature', original)
    for n in range(4):
        with SessionDB(db_path=path) as db:
            db.set_session_title('page-104', f'cut {n}')
        assert inbox_snapshot(push_service.store, params['read_token'])['revision'] != first['revision']
    with pytest.raises(WidgetInboxChanged):
        inbox_snapshot(push_service.store, params['read_token'], first['next_cursor'])
    current = inbox_snapshot(push_service.store, params['read_token'])
    now[0] += 61
    with pytest.raises(WidgetInboxChanged):
        inbox_snapshot(push_service.store, params['read_token'], current['next_cursor'])


def test_inbox_stable_store_skips_signature_but_racy_store_does_not(push_service, mobile_home, peer, monkeypatch):
    import utils
    params, _ = register(peer)
    monkeypatch.setattr(utils, 'mtime_is_racy', lambda stamp: False)
    first = inbox_snapshot(push_service.store, params['read_token'])
    calls = []
    original = SQLiteMobileReads.widget_signature
    def counted(db):
        calls.append(1)
        return original(db)
    monkeypatch.setattr(SQLiteMobileReads, 'widget_signature', counted)
    assert inbox_snapshot(push_service.store, params['read_token'])['revision'] == first['revision']
    assert calls == []
    monkeypatch.setattr(utils, 'mtime_is_racy', lambda stamp: True)
    inbox_snapshot(push_service.store, params['read_token'])
    assert calls == [1]
