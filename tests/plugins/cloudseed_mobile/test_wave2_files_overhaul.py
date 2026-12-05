"""Wave 2 Files & Artifacts overhaul tests: true ?mode=ro, entries_gen_id_kind, stuck-partial convergence, indexed_read priority, workspaces cache, and ETag/304."""
import json
import sqlite3
import time

import pytest
from fastapi import HTTPException

from plugins.cloudseed_mobile import deliverables_index as ix
from plugins.cloudseed_mobile import links_index
from plugins.cloudseed_mobile import workspace_files
from plugins.cloudseed_mobile.dashboard import plugin_api as api
from tests.plugins.test_cloudseed_mobile import client as _client, P
from tests.plugins.cloudseed_mobile.test_workspace_files import setup_root

client = _client


def _seed_store(home, root, count=2):
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,title TEXT,cwd TEXT,parent_session_id TEXT,end_reason TEXT,archived INTEGER)')
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL,tool_calls TEXT,tool_call_id TEXT,tool_name TEXT,active INTEGER,message_uid TEXT)')
        for i in range(count):
            (root / f'outputs/{i}.md').write_text(f'delivery-{i}')
            db.execute('INSERT INTO sessions VALUES(?,?,?,NULL,NULL,0)', (str(i), f'Chat {i}', str(root)))
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,NULL,NULL,NULL,1,?)',
                       (i + 1, str(i), 'assistant', f'MEDIA: {root}/outputs/{i}.md', 100.0 + i, f'm-{i}'))


def test_read_only_connection_zero_ddl_and_missing_db_graceful(client, monkeypatch):
    c, home = client
    root, wid = setup_root(c, home)
    _seed_store(home, root, 2)
    index = ix.DeliverablesIndex(home, 'default', [{'id': wid, 'root_path': str(root), 'name': 'Fixture'}], files_index=True)

    # Cold/missing DB: read paths must NOT create files-index.sqlite3 or run write DDL.
    assert not index.path.exists()
    cold_snap = index.snapshot()
    assert cold_snap['refresh_pending'] is True
    cold_query = index.query()
    assert cold_query['items'] == [] and cold_query['partial'] is True
    assert index.versions('nonexistent')['version_count'] == 0
    with pytest.raises(HTTPException) as exc_ft:
        index.file_target('missing')
    assert exc_ft.value.status_code == 404
    with pytest.raises(HTTPException) as exc_ct:
        index.content('missing')
    assert exc_ct.value.status_code == 404
    assert links_index.workspace_counts(index) == {wid: None}
    assert not index.path.exists()

    # Uninitialized 0-byte DB: also handled gracefully without DDL.
    index.path.parent.mkdir(parents=True, exist_ok=True)
    index.path.write_bytes(b'')
    assert index.snapshot()['refresh_pending'] is True
    assert index.query()['items'] == []
    assert links_index.workspace_counts(index) == {wid: None}
    index.path.unlink()

    # Refresh builds DB, then trace every SQL statement on read operations.
    index.refresh(max_sessions=50)
    statements = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(ix.sqlite3, 'connect', traced_connect)
    monkeypatch.setattr(links_index.sqlite3, 'connect', traced_connect, raising=False)

    snap = index.snapshot()
    assert snap['refresh_pending'] is False
    qres = index.query()
    assert len(qres['items']) == 2
    target = index.file_target(qres['items'][0]['id'])
    assert target[0] == wid

    upper = [s.strip().upper() for s in statements]
    assert any('PRAGMA QUERY_ONLY=1' in s for s in upper)
    assert not any(s.startswith('CREATE ') for s in upper), statements
    assert not any('JOURNAL_MODE' in s for s in upper), statements
    assert not any(s == 'COMMIT' for s in upper), statements

    statements.clear()
    links_index._WORKSPACE_COUNTS_CACHE.clear()
    counts = links_index.workspace_counts(index)
    assert counts[wid] == 2
    lc_upper = [s.strip().upper() for s in statements]
    assert not any('JOURNAL_MODE' in s or s == 'COMMIT' for s in lc_upper), statements
    assert not any(s.startswith('CREATE TABLE') and not s.startswith('CREATE TEMP TABLE') for s in lc_upper), statements

    # Direct write attempt on connection(read_only=True) must fail.
    with index.connection(read_only=True) as ro:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO meta VALUES('test', '1')")


def test_entries_gen_id_kind_index_and_query_plan(client):
    c, home = client
    root, wid = setup_root(c, home)
    _seed_store(home, root, 1)
    with sqlite3.connect(home / 'state.db') as db:
        db.execute(
            'INSERT INTO messages VALUES(?,?,?,?,?,NULL,NULL,NULL,1,?)',
            (99, '0', 'assistant', '```html\n<!doctype html><html><head><title>Doc</title></head><body>' + '<p>x</p>' * 20 + '</body></html>\n```', 200.0, 'm-99'),
        )
    index = ix.DeliverablesIndex(home, 'default', [{'id': wid, 'root_path': str(root), 'name': 'Fixture'}], files_index=True)
    index.refresh(max_sessions=50)
    gen = index.snapshot()['generation']
    with index.connection(read_only=True) as db:
        idx_names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert 'entries_gen_id_kind' in idx_names
        plan_file = ' '.join(str(r) for r in db.execute(
            'EXPLAIN QUERY PLAN SELECT data FROM entries WHERE generation=? AND id=? AND kind=? LIMIT 1',
            (gen, 'x', 'file'),
        ).fetchall())
        plan_content = ' '.join(str(r) for r in db.execute(
            'EXPLAIN QUERY PLAN SELECT data,inline_content FROM entries WHERE generation=? AND id=? AND kind=? AND (private=0 OR ?) LIMIT 1',
            (gen, 'x', 'inline_content', 0),
        ).fetchall())
    assert 'entries_gen_id_kind' in plan_file
    assert 'entries_gen_id_kind' in plan_content


def test_stuck_partial_converges_with_archived_and_multi_segment_sessions(client, monkeypatch):
    c, home = client
    root, wid = setup_root(c, home)
    (root / 'outputs/final.md').write_text('final')
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,title TEXT,cwd TEXT,parent_session_id TEXT,end_reason TEXT,archived INTEGER)')
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL,tool_calls TEXT,tool_call_id TEXT,tool_name TEXT,active INTEGER,message_uid TEXT)')
        # Seed 8 archived sessions + 1 active multi-segment session
        for i in range(8):
            db.execute('INSERT INTO sessions VALUES(?,?,?,NULL,NULL,1)', (f'arch-{i}', f'Arch {i}', str(root)))
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,NULL,NULL,NULL,1,?)', (i + 1, f'arch-{i}', 'assistant', 'ignored', 10.0 + i, f'a-{i}'))
        db.execute('INSERT INTO sessions VALUES(?,?,?,NULL,NULL,0)', ('active-long', 'Initial Title', str(root)))
        for m in range(6):
            text = f'MEDIA: {root}/outputs/final.md' if m == 5 else f'msg-{m}'
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,NULL,NULL,NULL,1,?)', (100 + m, 'active-long', 'assistant', text, 100.0 + m, f'l-{m}'))

    monkeypatch.setattr(ix, 'MAX_MESSAGES', 2)
    index = ix.DeliverablesIndex(home, 'default', [{'id': wid, 'root_path': str(root), 'name': 'Fixture'}], files_index=True)

    # First tick processes first segment of active-long
    index.refresh(max_sessions=5)
    mid_snap = index.snapshot()
    assert mid_snap['refresh_pending'] is True
    assert mid_snap.get('scan_after', -1) >= 100

    # Mutating active-long title mid-scan must NOT reset scan_after back to -1
    with sqlite3.connect(home / 'state.db') as db:
        db.execute("UPDATE sessions SET title='Renamed Mid Scan' WHERE id='active-long'")

    for _ in range(20):
        index.refresh(max_sessions=5)
        if not index.snapshot()['refresh_pending']:
            break
    final_snap = index.snapshot()
    assert final_snap['refresh_pending'] is False
    assert final_snap['refresh_status'] == 'ready'
    assert final_snap['partial'] is False
    assert final_snap['indexed_sessions'] == 9
    assert final_snap.get('index_revision')
    assert [r['relative_path'] for r in index.query()['items']] == ['outputs/final.md']


def test_indexed_read_prefers_files_index_and_falls_back_to_legacy(client):
    c, home = client
    root, _wid = setup_root(c, home)
    (root / 'outputs/modern.md').write_text('modern')
    (root / 'outputs/legacy.md').write_text('legacy')
    html_v1 = '<!doctype html><html><head><title>Spec</title></head><body>' + '<p>v1</p>' * 20 + '</body></html>'
    html_v2 = '<!doctype html><html><head><title>Spec</title></head><body>' + '<p>v2</p>' * 20 + '</body></html>'

    with sqlite3.connect(home / 'state.db') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,title TEXT,cwd TEXT,parent_session_id TEXT,end_reason TEXT,archived INTEGER)')
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL,tool_calls TEXT,tool_call_id TEXT,tool_name TEXT,active INTEGER,message_uid TEXT)')
        db.execute('INSERT INTO sessions VALUES(?,?,?,NULL,NULL,0)', ('s1', 'S1', str(root)))
        db.execute('INSERT INTO messages VALUES(1,?,?,?,?,NULL,NULL,NULL,1,?)', ('s1', 'assistant', f'MEDIA: {root}/outputs/legacy.md\n```html\n{html_v1}\n```', 100.0, 'm1'))

    # Build legacy deliverables.sqlite3 first
    legacy = api.deliverable_store('default', files_index=False)
    legacy.refresh(max_sessions=50)
    legacy_items = legacy.query()['items']
    legacy_file = next(r for r in legacy_items if r['kind'] == 'file')
    legacy_inline = next(r for r in legacy_items if r['kind'] == 'inline_content')

    # Update state.db with modern-only item and build files-index.sqlite3
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('UPDATE messages SET content=? WHERE id=1', (f'MEDIA: {root}/outputs/modern.md\n```html\n{html_v2}\n```',))
    modern = api.deliverable_store('default', files_index=True)
    modern.refresh(max_sessions=50)
    modern_items = modern.query()['items']
    modern_file = next(r for r in modern_items if r['kind'] == 'file')
    modern_inline = next(r for r in modern_items if r['kind'] == 'inline_content')

    # Primary hits files-index.sqlite3
    assert api.indexed_read('default', 'file_target', modern_file['id'])[1] == 'outputs/modern.md'
    assert api.indexed_read('default', 'content', modern_inline['id'])['content'] == html_v2
    vers = api.indexed_read('default', 'versions', modern_inline['artifact_key'])
    assert vers['version_count'] == 1 and vers['items'][0]['id'] == modern_inline['id']

    # Legacy fallback works when missing from files-index.sqlite3
    assert api.indexed_read('default', 'file_target', legacy_file['id'])[1] == 'outputs/legacy.md'
    assert api.indexed_read('default', 'content', legacy_inline['id'])['content'] == html_v1


def test_workspaces_cache_hits_and_invalidates(client, monkeypatch):
    c, home = client
    root, _wid = setup_root(c, home)
    workspace_files.invalidate_workspaces_cache()

    calls = 0
    real_load = workspace_files.load_config

    def counted_load():
        nonlocal calls
        calls += 1
        return real_load()

    monkeypatch.setattr(workspace_files, 'load_config', counted_load)

    first = workspace_files.workspaces('default')
    second = workspace_files.workspaces('default')
    assert calls == 1
    assert first == second
    # Caller mutating result must not poison cached value
    first['items'][0]['name'] = 'MUTATED'
    assert workspace_files.workspaces('default')['items'][0]['name'] != 'MUTATED'
    assert calls == 1

    # Config update invalidates cache immediately
    time.sleep(0.01)
    (home / 'config.yaml').write_text(f'cloudseed_mobile:\n  workspace_root: {root.parent}\n# touched\n')
    workspace_files.workspaces('default')
    assert calls == 2

    # Explicit invalidation clears cache
    workspace_files.invalidate_workspaces_cache(profile='default')
    workspace_files.workspaces('default')
    assert calls == 3


def test_workspace_download_etag_and_304(client):
    c, home = client
    root, wid = setup_root(c, home)
    target = root / 'outputs/report.md'
    target.write_bytes(b'hello etag world')
    params = {'profile': 'default', 'workspace_id': wid, 'path': 'outputs/report.md'}

    # Without If-None-Match -> 200 with ETag & private, max-age=0, must-revalidate
    r1 = c.get(P + '/workspace-files/download', params=params)
    assert r1.status_code == 200
    assert r1.content == b'hello etag world'
    assert r1.headers['cache-control'] == 'private, max-age=0, must-revalidate'
    etag = r1.headers['etag']
    assert etag.startswith('"') and etag.endswith('"')

    # Matching If-None-Match -> 304 Not Modified with empty body
    r304 = c.get(P + '/workspace-files/download', params=params, headers={'If-None-Match': etag})
    assert r304.status_code == 304
    assert r304.content == b''
    assert r304.headers['etag'] == etag
    assert r304.headers['cache-control'] == 'private, max-age=0, must-revalidate'

    # Weak/list If-None-Match -> 304
    r304_weak = c.get(P + '/workspace-files/download', params=params, headers={'If-None-Match': f'"other", W/{etag}'})
    assert r304_weak.status_code == 304

    # Stale If-None-Match -> 200
    r_stale = c.get(P + '/workspace-files/download', params=params, headers={'If-None-Match': '"stale"'})
    assert r_stale.status_code == 200 and r_stale.content == b'hello etag world'

    # Range request with matching ETag still serves 206 partial content
    r_range = c.get(P + '/workspace-files/download', params=params, headers={'If-None-Match': etag, 'Range': 'bytes=0-4'})
    assert r_range.status_code == 206 and r_range.content == b'hello'

    # Mutating file invalidates ETag
    time.sleep(0.01)
    target.write_bytes(b'updated etag world!')
    r2 = c.get(P + '/workspace-files/download', params=params, headers={'If-None-Match': etag})
    assert r2.status_code == 200
    assert r2.content == b'updated etag world!'
    assert r2.headers['etag'] != etag
