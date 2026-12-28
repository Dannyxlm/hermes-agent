"""Only globally returned profile-list rows need transcript previews."""
import inspect
import sqlite3

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from hermes_cli.web_routers import profiles
from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.core._fork_store import SessionDB


@pytest.fixture
def listing(tmp_path, monkeypatch):
    targets = [(name, tmp_path / name) for name in ('default', 'other')]
    for index, (name, home) in enumerate(targets):
        home.mkdir()
        (home / 'config.yaml').write_text('{}\n')
        with SessionDB(db_path=home / 'state.db') as db:
            for i in range(4):
                sid = f'{name}-{i}'
                db.create_session(sid, 'desktop')
                db.append_message(sid, 'user', f'hello {sid}', timestamp=1700000000 + i * 10 + index)
                db._write_sql('UPDATE sessions SET started_at=?,last_activity_at=? WHERE id=?',
                              (1700000000 + i * 10 + index, 1700000000 + i * 10 + index, sid))
    parsed = []
    original = profiles._open_session_db_at_path
    def opener(path, *, read_only):
        assert read_only
        db = original(path, read_only=True)
        with raw_holder(db)._read_ctx() as conn:
            conn.execute('PRAGMA query_only=1')
            def replace(text, old, new):
                if text.startswith('hello '):
                    parsed.append(1)
                if isinstance(old, bytes):
                    old = old.decode()
                return text.replace(old, new)
            conn.create_function('replace', 3, replace, deterministic=True)
        return db
    monkeypatch.setattr(profiles, '_open_session_db_at_path', opener)
    monkeypatch.setattr(profiles, '_profile_targets', lambda label: targets)
    profiles._sidebar_profile_cache_clear()
    app = FastAPI()
    app.add_api_route('/api/profiles/sessions', profiles.get_profiles_sessions)
    app.add_api_route('/api/profiles/sessions/sidebar', inspect.unwrap(profiles.get_profiles_sessions_sidebar))
    with TestClient(app) as client:
        yield client, parsed
    profiles._sidebar_profile_cache_clear()


def test_global_page_hydrates_only_returned_previews(listing):
    client, parsed = listing
    response = client.get('/api/profiles/sessions?limit=2&order=recent')
    assert response.status_code == 200
    data = response.json()
    assert [(r['id'], r['preview']) for r in data['sessions']] == [
        ('other-3', 'hello other-3'), ('default-3', 'hello default-3')]
    assert data['total'] == 8
    assert len(parsed) == 2 * len(data['sessions'])


def test_sidebar_hydrates_overlapping_windows_once(listing):
    client, parsed = listing
    response = client.get('/api/profiles/sessions/sidebar?recents_limit=2&cron_limit=2&messaging_limit=2')
    assert response.status_code == 200
    data = response.json()
    assert [r['id'] for r in data['recents']['sessions']] == ['other-3', 'default-3']
    assert data['recents']['sessions'] == data['messaging']['sessions']
    assert data['messaging']['total'] == 4
    assert len(parsed) == 2 * len(data['recents']['sessions'])


def test_sidebar_reports_the_profile_cut_by_the_merged_window(listing):
    client, _ = listing
    # Each store has four chats. A cap of seven cuts just the oldest default chat.
    url = '/api/profiles/sessions/sidebar?recents_limit='
    page = client.get(url + '7').json()['recents']
    assert len(page['sessions']) == 7
    assert page['profiles_truncated'] == {'default': True, 'other': False}
    full = client.get(url + '8').json()['recents']
    assert full['sessions'][-1]['id'] == 'default-0'
    assert full['profiles_truncated'] == {'default': False, 'other': False}


@pytest.mark.parametrize('scope, expected', [('all', 'default-3'), ('other', 'other-2')])
def test_sidebar_reranks_a_deleted_winner_before_publishing(listing, tmp_path, monkeypatch, scope, expected):
    client, _ = listing
    hydrate = SQLiteSessionRepository.hydrate_listing
    deleted = False

    def delete_before_read(repo, selected, **kwargs):
        nonlocal deleted
        if not deleted and any(row['id'] == 'other-3' for row in selected):
            with SessionDB(db_path=tmp_path / 'other' / 'state.db') as db:
                deleted = db.delete_session('other-3')
        return hydrate(repo, selected, **kwargs)

    monkeypatch.setattr(SQLiteSessionRepository, 'hydrate_listing', delete_before_read)
    data = client.get('/api/profiles/sessions/sidebar', params={
        'recents_profile': scope, 'recents_limit': 1, 'messaging_limit': 1}).json()
    assert deleted and not data['errors']
    assert data['recents']['profiles_usage']['other']['sessions'] == 3
    for key in ('recents', 'messaging'):
        assert [row['id'] for row in data[key]['sessions']] == [expected]


def test_repeatedly_incomplete_previews_report_only_the_affected_profile(listing, monkeypatch):
    client, _ = listing
    hydrate = SQLiteSessionRepository.hydrate_listing
    attempts = 0

    def short_read(repo, selected, **kwargs):
        nonlocal attempts
        rows = hydrate(repo, selected, **kwargs)
        if any(row['id'] == 'other-3' for row in rows):
            attempts += 1
            return [row for row in rows if row['id'] != 'other-3']
        return rows

    monkeypatch.setattr(SQLiteSessionRepository, 'hydrate_listing', short_read)
    data = client.get('/api/profiles/sessions?limit=3').json()
    assert attempts == 2
    assert [error['profile'] for error in data['errors']] == ['other']
    assert [row['id'] for row in data['sessions']] == ['default-3', 'default-2', 'default-1']
    assert data['profile_totals'] == {'default': 4}


def test_failed_hydration_is_not_an_authoritative_empty_sidebar(listing, monkeypatch):
    def unreadable(*args, **kwargs):
        raise sqlite3.OperationalError('disk I/O error')
    original = profiles._open_session_db_at_path

    def without_previews(*args, **kwargs):
        store = original(*args, **kwargs)
        monkeypatch.setattr(type(store.sessions), 'hydrate_listing', unreadable)
        return store

    monkeypatch.setattr(profiles, '_open_session_db_at_path', without_previews)
    client, _ = listing
    response = client.get('/api/profiles/sessions/sidebar?recents_limit=2&messaging_limit=2')
    assert response.status_code == 200
    data = response.json()
    for key in ('recents', 'cron', 'messaging'):
        assert 'sessions' not in data[key]
        assert data[key]['failed'] and data[key]['retry']


@pytest.mark.parametrize('sidebar', [True, False], ids=['sidebar-winner', 'history-offset'])
def test_failed_preview_read_reselects_the_healthy_window(listing, monkeypatch, sidebar):
    client, _ = listing
    original = profiles._open_session_db_at_path
    opens = 0

    def fail_one_reopen(path, *, read_only):
        nonlocal opens
        if path.parent.name == 'other':
            opens += 1
            if opens == 2:
                raise sqlite3.OperationalError('preview busy')
        return original(path, read_only=read_only)

    monkeypatch.setattr(profiles, '_open_session_db_at_path', fail_one_reopen)
    url = ('/api/profiles/sessions/sidebar?recents_limit=1&messaging_limit=1' if sidebar
           else '/api/profiles/sessions?limit=2&offset=1&order=recent')
    data = client.get(url).json()
    assert data['errors'] == [{'profile': 'other', 'error': 'Could not read the session store. Check the server logs for details.'}]
    if sidebar:
        assert data['profiles_failed']['other']['retry']
        assert set(data['recents']['profiles_usage']) == {'default'}
        assert data['messaging']['total'] == 1
        for key in ('recents', 'messaging'):
            assert [r['id'] for r in data[key]['sessions']] == ['default-3']
    else:
        assert data['total'] == 4
        assert data['profile_totals'] == {'default': 4}
        assert [r['id'] for r in data['sessions']] == ['default-2', 'default-1']

    # No database write should be needed to replace the partial response.
    recovered = client.get(url).json()
    assert not recovered['errors']
    if sidebar:
        assert recovered['recents']['sessions'][0]['id'] == 'other-3'
        assert recovered['messaging']['total'] == 2
    else:
        assert recovered['total'] == 8
        assert [r['id'] for r in recovered['sessions']] == ['default-3', 'other-2']
