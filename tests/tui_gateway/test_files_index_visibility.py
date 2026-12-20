"""Published evidence stays warm while source activity, grants and visibility remain live."""

import base64
import contextlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_state import SessionDB
from plugins.cloudseed_mobile import links_index
from tests.tui_gateway import test_files_all_profiles as multiple
from tests.tui_gateway import test_files_index as single
from tests.waiting import wait_until
from tui_gateway import methods_files, server

indexed = single.indexed
mobile_home = single.mobile_home
peer = single.peer
multi_profile_indexed = multiple.multi_profile_indexed


@pytest.fixture
def frozen(monkeypatch):
    scheduled = []
    monkeypatch.setattr(methods_files, '_schedule_refresh', lambda _server, home, index: scheduled.append(index.profile))
    return scheduled


def test_pending_projection_shares_work_without_reusing_client_mutations(indexed, frozen, monkeypatch):
    home, _, index, wid = indexed
    files = single.result()
    links = single.result('links.index')
    counts = links_index.workspace_counts(index)
    assert counts[wid] > 0

    builds = []
    materialize = links_index._materialize

    def build(*args):
        builds.append(1)
        return materialize(*args)

    monkeypatch.setattr(links_index, '_materialize', build)
    with contextlib.closing(sqlite3.connect(home / 'state.db', isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        for i in range(3):
            writer.execute("UPDATE sessions SET title=? WHERE id='other'", (f'next-{i}',))
            assert (home / 'state.db-wal').stat().st_size > 32
            for method, expected in (('files.index', files), ('links.index', links)):
                got = single.result(method, snapshot_id=expected['snapshot_id'])
                assert got['items'] == expected['items']
                assert got['totals'] == expected['totals']
                assert got['coverage']['refresh_pending']
                got['items'][0]['source_chat_title'] = 'client edit'
                got['totals']['files'] = -1
                got['coverage']['complete'] = False
            got_counts = links_index.workspace_counts(index)
            assert got_counts == counts
            got_counts[wid] = -1
    assert len(frozen) == 6
    assert not builds


def test_pending_reads_recheck_archives_deletions_grants_and_live_files(indexed, frozen):
    home, root, index, wid = indexed
    with contextlib.closing(sqlite3.connect(home / 'state.db', isolation_level=None)) as writer:
        writer.execute("UPDATE sessions SET title='pending' WHERE id='other'")
        first = single.result()
        links = single.result('links.index')
        counts = links_index.workspace_counts(index)
        assert first['totals']['files'] == 1
        assert len(links['items']) == 3
        report = root / 'outputs' / 'report.md'
        assert next(item for item in first['items'] if item['display_name'] == 'report.md')['mention_text']
        report.rename(report.with_suffix('.old'))
        page = single.result()
        assert next(item for item in page['items'] if item['display_name'] == 'report.md')['mention_text'] is None
        writer.execute("UPDATE sessions SET archived=1 WHERE id='root'")
        assert single.result()['totals']['files'] == 0
        assert single.rpc('files.index', profile='default', session_id='root')['error']['code'] == 4400
        assert links_index.workspace_counts(index)[wid] < counts[wid]
        writer.execute("DELETE FROM sessions WHERE id='tip'")
        assert single.result()['items'] == []
        assert [item['stored_session_id'] for item in single.result('links.index')['items']] == ['other']
        writer.execute("UPDATE sessions SET archived=0 WHERE id='root'")
        assert single.result()['totals']['files'] == 1
        index.workspaces = []
        assert links_index.workspace_counts(index) == {}


def test_cached_merged_mentions_follow_current_parent_and_leaf(multi_profile_indexed):
    _, root = multi_profile_indexed

    def mentions():
        page = single.result(all_profiles=True)
        assert len(page['items']) == 3
        return {item['profile']: item['mention_text'] for item in page['items']}

    original = mentions()
    assert all(original.values())
    folder = root / 'outputs'
    sibling = root / 'saved'
    folder.rename(sibling)
    folder.symlink_to(sibling, target_is_directory=True)
    assert all(value is None for value in mentions().values())
    folder.unlink()
    sibling.rename(folder)
    leaf = folder / 'ava-shot.png'
    leaf.rename(folder / 'original.png')
    leaf.symlink_to(folder / 'original.png')
    assert mentions() == {**original, 'default': None}
    leaf.unlink()
    (folder / 'original.png').rename(leaf)
    assert mentions() == original


@pytest.mark.parametrize('probe_available', [True, False])
def test_merged_reads_observe_commit_before_background_refresh(
        multi_profile_indexed, frozen, monkeypatch, probe_available):
    if not probe_available:
        monkeypatch.setattr(methods_files, 'sqlite_data_version_token', lambda path: None)
    home, _ = multi_profile_indexed
    path = home / 'profiles' / 'matisse' / 'state.db'
    for method in ('files.index', 'links.index'):
        page = single.result(method, all_profiles=True)
        assert page['coverage']['complete'] and not page['coverage']['refresh_pending']
        assert page['items'][0]['profile'] == 'matisse'
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE sessions SET archived=1 WHERE id='mat-1'")
        for method in ('files.index', 'links.index'):
            page = single.result(method, all_profiles=True)
            assert all(item['profile'] != 'matisse' for item in page['items'])
            assert page['totals']['links'] == 1 and page['totals']['media'] == 1
            assert page['coverage']['refresh_pending']
    assert 'matisse' in frozen


def test_merged_cache_is_not_poisoned_by_a_commit_during_read(multi_profile_indexed, frozen, monkeypatch):
    home, _ = multi_profile_indexed
    path = home / 'profiles' / 'matisse' / 'state.db'
    original = methods_files.query_index
    with contextlib.closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as writer:
        def withdraw_during_query(index, *args, **kwargs):
            if index.profile == 'matisse':
                writer.execute("UPDATE sessions SET archived=1 WHERE id='mat-1'")
            return original(index, *args, **kwargs)

        with monkeypatch.context() as local:
            local.setattr(methods_files, 'query_index', withdraw_during_query)
            first = single.result(all_profiles=True)
            assert first['totals']['media'] == 1
            assert first['coverage']['complete']
        writer.execute("UPDATE sessions SET archived=0 WHERE id='mat-1'")
        assert single.result(all_profiles=True)['totals']['media'] == 2


def test_new_unpublished_chat_keeps_paired_snapshot(multi_profile_indexed, frozen):
    home, _ = multi_profile_indexed
    first = single.result(all_profiles=True, limit=1)
    with SessionDB(db_path=home / 'state.db') as store:
        store.create_session('unpublished', 'desktop')
        store.append_message('unpublished', 'assistant', 'https://example.org/unpublished')
    params = dict(all_profiles=True, snapshot_id=first['snapshot_id'])
    paired = single.result('links.index', **params)
    next_page = single.result(**params, cursor=first['next_cursor'])
    assert paired['totals'] == next_page['totals'] == first['totals']
    assert paired['coverage']['refresh_pending'] and next_page['coverage']['refresh_pending']
    assert [item['profile'] for item in next_page['items']] == ['iris', 'default']


def test_index_refresh_cannot_occupy_a_foreground_rpc_worker(indexed, monkeypatch):
    home, _, index, _ = indexed
    started = threading.Event()
    release = threading.Event()

    def slow_refresh(self):
        started.set()
        assert release.wait(10)

    monkeypatch.setattr(type(index), 'refresh', slow_refresh)
    with ThreadPoolExecutor(max_workers=1) as foreground:
        monkeypatch.setattr(server, '_pool', foreground)
        try:
            assert methods_files._schedule_refresh(server, home, index)
            assert started.wait(5)
            assert not methods_files._schedule_refresh(server, home, index)
            assert foreground.submit(lambda: 'ok').result(timeout=3) == 'ok'
        finally:
            release.set()
            assert wait_until(lambda: str(home.resolve()) not in methods_files._REFRESH_INFLIGHT, timeout=5)


def test_queued_refresh_resolves_current_home_and_grants(indexed, monkeypatch):
    home, root, index, wid = indexed
    queued = []
    grants = []
    monkeypatch.setattr(methods_files._REFRESH_POOL, 'submit', lambda fn, *args: queued.append(lambda: fn(*args)))
    monkeypatch.setattr(type(index), 'refresh', lambda fresh: grants.append({w['id'] for w in fresh.workspaces}))
    assert methods_files._schedule_refresh(server, home, index)
    root.rename(root.with_name('moved'))
    queued.pop()()
    assert len(grants) == 1 and wid not in grants[0]
    assert methods_files._schedule_refresh(server, home, index)
    monkeypatch.setattr(server, '_profile_home', lambda _: home / 'profiles' / 'ops')
    queued.pop()()
    assert len(grants) == 1
    assert str(home.resolve()) not in methods_files._REFRESH_INFLIGHT


def test_merged_files_and_links_pair_on_one_revision_but_never_share_cursors(multi_profile_indexed):
    files = single.result(all_profiles=True, limit=1)
    args = dict(all_profiles=True, snapshot_id=files['snapshot_id'], limit=1)
    # The native Recent and search screens read the second partition under the first snapshot.
    links = single.result('links.index', **args)
    assert links['snapshot_id'] == files['snapshot_id']
    assert links['index_revision'] == files['index_revision']
    assert links['totals'] == files['totals']
    assert files['next_cursor'] and links['next_cursor']
    for method, other in [('files.index', links), ('links.index', files)]:
        changed = single.rpc(method, profile='default', cursor=other['next_cursor'], **args)
        assert changed['error']['code'] == 4091
    cursor = json.loads(base64.urlsafe_b64decode(files['next_cursor']))
    for replacement in ({'v': 1, 'o': 1}, {'a': [0, 1 << 75, 'default', 'test']}):
        stale = base64.urlsafe_b64encode(json.dumps({**cursor, **replacement}).encode()).decode('ascii')
        assert single.rpc('files.index', profile='default', cursor=stale, **args)['error']['code'] == 4091


def test_merged_cursor_reaches_past_200_with_equal_times_and_unknown_times(multi_profile_indexed, monkeypatch):
    home, _ = multi_profile_indexed
    # Every row ties for the first sort key, including rows crossing the native page cap.
    urls = {f'https://example.org/post-{i}' for i in range(215)}
    with SessionDB(db_path=home / 'state.db') as store:
        for url in sorted(urls):
            store.append_message('root', 'assistant', url)
    with contextlib.closing(sqlite3.connect(home / 'state.db', isolation_level=None)) as writer:
        writer.execute("UPDATE messages SET timestamp=300 WHERE content LIKE 'https://example.org/%'")
        writer.execute("UPDATE messages SET timestamp='unknown' WHERE content LIKE '%post-7'")
    index = multiple.deliverable_store('default', files_index=True)
    for _ in range(10):
        index.refresh(max_sessions=100)
        if not index.snapshot()['refresh_pending']:
            break
    assert not index.snapshot()['refresh_pending']
    query = methods_files.query_index
    calls = []

    def read(index, principal, params, *, links):
        calls.append((index.profile, params['limit']))
        return query(index, principal, params, links=links)

    monkeypatch.setattr(methods_files, 'query_index', read)
    page = single.result('links.index', all_profiles=True, limit=57)
    sources = {name for name, _ in calls}
    assert len(calls) == len(sources) and all(n == 57 for _, n in calls)
    rows = list(page['items'])
    for limit in (55, 107, 3, 5):
        if not page['next_cursor']:
            break
        calls.clear()
        page = single.result('links.index', all_profiles=True, cursor=page['next_cursor'],
                             snapshot_id=page['snapshot_id'], limit=limit)
        assert len(calls) == len(sources) and set(calls) == {(name, limit) for name in sources}
        rows.extend(page['items'])
    assert page['next_cursor'] is None
    assert len(rows) == page['totals']['links'] == len(urls) + 2
    assert {row['url'] for row in rows} == urls | {'https://example.com/ava', 'https://example.com/matisse'}
    assert rows[-1]['observed_at'] is None


@pytest.mark.parametrize(('category', 'author', 'q'), [('all', 'agents', 'example.com'), ('media', 'all', ''), ('all', 'me', '')])
def test_neon_merged_search_filters_pair_even_when_only_files_sends_category(
        multi_profile_indexed, category, author, q):
    query = dict(profile='default', all_profiles=True, author=author, q=q, limit=50,
                 workspace_id=None, session_id=None, cursor=None)
    files = single.rpc('files.index', **query, snapshot_id=None, category=category,
                       include_workspace=False, directory_path=None)['result']
    links = single.rpc('links.index', **query, snapshot_id=files['snapshot_id'])['result']
    assert links['snapshot_id'] == files['snapshot_id']
    assert links['index_revision'] == files['index_revision']
    assert links['totals'] == files['totals']


@pytest.mark.parametrize('change', ['withdraw', 'publish', 'owner', 'grant'])
def test_merged_older_snapshot_and_cursor_rejected_on_scope_or_publication_change(
        multi_profile_indexed, frozen, peer, monkeypatch, change):
    home, root = multi_profile_indexed
    matisse = home / 'profiles' / 'matisse'
    first = single.result(all_profiles=True, limit=1)
    paired = dict(profile='default', all_profiles=True, limit=1, snapshot_id=first['snapshot_id'])
    assert 'result' in single.rpc('links.index', **paired)
    assert 'result' in single.rpc('files.index', **paired, cursor=first['next_cursor'])
    if change == 'withdraw':
        with contextlib.closing(sqlite3.connect(matisse / 'state.db', isolation_level=None)) as writer:
            writer.execute("UPDATE sessions SET archived=1 WHERE id='mat-1'")
    elif change == 'owner':
        peer.auth_identity = {'provider': 'fixture-auth', 'user_id': 'replacement'}
        assert single.rpc('links.index', **paired)['error']['code'] == 4403
        monkeypatch.setattr(methods_files, 'owner_config', lambda: {
            'owner_provider': 'fixture-auth', 'owner_user_id': 'replacement'})
    elif change == 'grant':
        root.rename(root.with_name('different-workspace'))
    else:
        with SessionDB(db_path=matisse / 'state.db') as store:
            store.append_message('mat-1', 'assistant', 'https://example.org/later')
        index = next(entry for entry in multiple.warm_indexes() if entry.profile == 'matisse')
        index.refresh(max_sessions=100)
    assert single.rpc('links.index', **paired)['error']['code'] == 4091
    assert single.rpc('files.index', **paired, cursor=first['next_cursor'])['error']['code'] == 4091
