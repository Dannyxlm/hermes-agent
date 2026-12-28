"""Wave 2 Gateway Files & Read-Lane tests: index_revision cache keys, serialized _refresh, ws_read_lane, and mobile.snapshot read-only safety."""
import asyncio
import contextvars
import copy
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_state import SessionDB
from plugins.cloudseed_mobile import links_index
from plugins.cloudseed_mobile.dashboard.plugin_api import deliverable_store
from tests.tui_gateway import test_files_all_profiles as ap_fixtures
from tests.tui_gateway import test_files_index as fi_fixtures
from tests.tui_gateway import test_ws_read_lane as rl_fixtures
from tui_gateway import methods_files, server, ws_read_lane

indexed = fi_fixtures.indexed
mobile_home = fi_fixtures.mobile_home
peer = fi_fixtures.peer
rpc = fi_fixtures.rpc
multi_profile_indexed = ap_fixtures.multi_profile_indexed
rig = rl_fixtures.rig


def test_query_and_all_profiles_cache_survive_wal_churn_and_invalidate_on_revision(multi_profile_indexed, monkeypatch):
    mobile_home, root = multi_profile_indexed
    links_index._QUERY_CACHE.clear()
    methods_files._ALL_PROFILES_CACHE.clear()
    methods_files._INDEX_META_CACHE.clear()

    # A single time-bounded refresh in the shared fixture can leave default incomplete on a busy host.
    for pname in ('default', 'ops', 'matisse', 'iris'):
        phome = mobile_home if pname == 'default' else mobile_home / 'profiles' / pname
        with server._session_profile_runtime_scope({'profile_home': str(phome)}, hydrate_secrets=False):
            idx = deliverable_store(pname, files_index=True)
            for _ in range(8):
                if not idx.snapshot()['refresh_pending']:
                    break
                idx.refresh(max_sessions=50)
            assert not idx.snapshot()['refresh_pending'], pname

    # 1. Warm all_profiles cache
    res1 = rpc('files.index', profile='default', all_profiles=True, limit=10)
    assert 'result' in res1, res1
    first = rpc('files.index', profile='default', all_profiles=True, limit=1)['result']
    following = dict(profile='default', all_profiles=True, limit=1, cursor=first['next_cursor'],
                     snapshot_id=first['snapshot_id'])
    page_two = rpc('files.index', **following)['result']
    assert first['items'] + page_two['items'] == res1['result']['items'][:2]

    # Mutate state.db-wal with a non-deliverable write (title touch)
    with sqlite3.connect(mobile_home / 'state.db') as db:
        db.execute("UPDATE sessions SET title=title WHERE id='root'")

    # Prevent _rpc_all_profiles from recomputing via query_index: it MUST hit _ALL_PROFILES_CACHE!
    query_calls = 0
    real_query_index = methods_files.query_index

    def counting_query_index(*args, **kwargs):
        nonlocal query_calls
        query_calls += 1
        return real_query_index(*args, **kwargs)

    monkeypatch.setattr(methods_files, 'query_index', counting_query_index)
    # Stub _schedule_refresh so background refresh does not run during this cache-hit check
    scheduled = []
    monkeypatch.setattr(methods_files, '_schedule_refresh', lambda srv, home, idx: scheduled.append(idx.profile))

    res2 = rpc('files.index', profile='default', all_profiles=True, limit=10)

    def with_freshness(page, *, pending):
        # Coverage changes independently from the published rows and cursors.
        updated_at = [index.snapshot()['updated_at'] for index in ap_fixtures.warm_indexes() if index.files_index]
        return {**page, 'coverage': {**page['coverage'], 'refresh_pending': pending, 'updated_at': max(updated_at)}}

    assert res2['result'] == with_freshness(res1['result'], pending=True)
    assert rpc('files.index', **following)['result'] == with_freshness(page_two, pending=True)
    assert query_calls == 0
    assert scheduled == ['default', 'default']

    # 2. Single-profile _QUERY_CACHE hits when index_revision is unchanged across a no-op refresh
    deliverable_store('default', files_index=True).refresh(max_sessions=50)
    assert rpc('files.index', **following)['result'] == with_freshness(page_two, pending=False)
    assert query_calls == 0
    monkeypatch.setattr(methods_files, 'query_index', real_query_index)
    s1 = rpc('files.index', profile='default', limit=10)['result']
    with sqlite3.connect(mobile_home / 'state.db') as db:
        db.execute("UPDATE sessions SET title=title WHERE id='root'")
    deliverable_store('default', files_index=True).refresh(max_sessions=50)

    materialize_calls = 0
    real_materialize = links_index._materialize

    def counting_materialize(*args, **kwargs):
        nonlocal materialize_calls
        materialize_calls += 1
        return real_materialize(*args, **kwargs)

    monkeypatch.setattr(links_index, '_materialize', counting_materialize)
    s2 = rpc('files.index', profile='default', limit=10)['result']
    assert materialize_calls == 0
    assert s2['items'] == s1['items']

    # 3. Real deliverable mutation bumps index_revision and invalidates BOTH caches
    new_file = root / 'outputs' / 'new-wave2.md'
    new_file.write_text('new wave2')
    with SessionDB(db_path=mobile_home / 'state.db') as db:
        db.append_message('root', 'assistant', f'MEDIA: {new_file}')
    deliverable_store('default', files_index=True).refresh(max_sessions=50)

    ap_after = rpc('files.index', profile='default', all_profiles=True, limit=10)['result']
    assert any(item['display_name'] == 'new-wave2.md' for item in ap_after['items'])
    assert materialize_calls >= 1


def test_background_refresh_serialized_per_profile(indexed, monkeypatch):
    home, _root, index, _wid = indexed
    methods_files._REFRESH_INFLIGHT.clear()
    active = 0
    max_active = 0
    total_runs = 0
    gate = threading.Event()
    entered = threading.Event()
    lock = threading.Lock()

    def slow_refresh(self, *args, **kwargs):
        nonlocal active, max_active, total_runs
        with lock:
            active += 1
            total_runs += 1
            max_active = max(max_active, active)
            entered.set()
        gate.wait(5)
        with lock:
            active -= 1

    monkeypatch.setattr(type(index), 'refresh', slow_refresh)
    with sqlite3.connect(home / 'state.db') as db:
        db.execute("UPDATE sessions SET title=title WHERE id='other'")

    contexts = [contextvars.copy_context() for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(ctx.run, rpc, 'files.index', profile='default') for ctx in contexts]
        assert entered.wait(5)
        for fut in futs:
            assert 'result' in fut.result(timeout=5)
        gate.set()
    # Wait for background pool task to finish
    from tests.waiting import wait_until
    assert wait_until(lambda: str(home.resolve()) not in methods_files._REFRESH_INFLIGHT, timeout=5)
    assert max_active == 1
    assert total_runs == 1


def test_ws_read_lane_includes_files_links_and_mobile_snapshot():
    assert ws_read_lane.READ_METHODS.get('files.index') == ws_read_lane.SLOW
    assert ws_read_lane.READ_METHODS.get('links.index') == ws_read_lane.SLOW
    assert ws_read_lane.READ_METHODS.get('mobile.snapshot') == ws_read_lane.FAST


@pytest.mark.asyncio
async def test_ws_read_lane_dispatches_files_and_mobile_snapshot_beside_serial_lane(rig):
    gated, stand_in, connect, tasks = rig
    stand_in('files.index')
    stand_in('mobile.snapshot')
    sock = connect()
    sock.send('f1', 'files.index', profile='default')
    sock.send('m1', 'mobile.snapshot', profile='default', canonical_root_id='r', session_id='s')
    sock.send('ping', 'gateway.ping')
    from tests.waiting import async_wait_until
    await async_wait_until(lambda: 'ping' in sock.replies, timeout=10)
    assert 'f1' not in sock.replies and 'm1' not in sock.replies
    gated.release.set()
    await async_wait_until(lambda: {'f1', 'm1'} <= set(sock.replies), timeout=10)
    await rl_fixtures._close([sock], tasks)


def test_mobile_snapshot_performs_zero_session_or_cursor_mutations(mobile_home, peer):
    ops_db = mobile_home / 'profiles' / 'ops' / 'state.db'
    with SessionDB(db_path=ops_db) as db:
        db.append_message('ops-root', 'user', 'hello bot')
        db.append_message('ops-root', 'assistant', 'hello owner')
    opened = rpc('mobile.open', profile='ops', canonical_root_id='ops-root')
    assert 'result' in opened, opened
    sid = opened['result']['session_id']
    assert sid in server._sessions

    before_keys = set(server._sessions.keys())
    session = server._sessions[sid]
    before_meta = {
        'session_key': session.get('session_key'),
        'history_version': session.get('history_version'),
        'running': session.get('running'),
        'transports': len(session.get('transports') or ()),
        'history_len': len(session.get('history') or ()),
    }
    db_bytes_before = ops_db.read_bytes()

    snap1 = rpc('mobile.snapshot', profile='ops', canonical_root_id='ops-root', session_id=sid)
    snap2 = rpc('mobile.snapshot', profile='ops', canonical_root_id='ops-root', session_id=sid)
    assert 'result' in snap1 and 'result' in snap2
    assert snap1['result']['history'] == snap2['result']['history']

    assert set(server._sessions.keys()) == before_keys
    assert {
        'session_key': session.get('session_key'),
        'history_version': session.get('history_version'),
        'running': session.get('running'),
        'transports': len(session.get('transports') or ()),
        'history_len': len(session.get('history') or ()),
    } == before_meta
    assert ops_db.read_bytes() == db_bytes_before


def test_refresh_recent_empty_cron_preserves_cache_while_new_image_and_archive_update(multi_profile_indexed, monkeypatch):
    mobile_home, root = multi_profile_indexed
    # The background refresh would hold the index just as refresh_recent asks for it.
    monkeypatch.setattr(methods_files, '_schedule_refresh', lambda _server, _home, _index: False)
    links_index._QUERY_CACHE.clear()
    links_index._TOTALS_CACHE.clear()
    methods_files._ALL_PROFILES_CACHE.clear()
    methods_files._INDEX_META_CACHE.clear()

    # Establish baseline all_profiles cache and high-water marks via refresh_recent
    ava_idx = deliverable_store('default', files_index=True)
    ava_idx.refresh_recent(max_sessions=25)
    before = rpc('files.index', profile='default', all_profiles=True, category='media', limit=10)['result']
    assert before['totals']['media'] == 2
    assert not ava_idx.snapshot()['warm_pending']

    # 1. New cron session with 0 deliverables + refresh_recent MUST NOT bust cache or change snapshot_id
    with SessionDB(db_path=mobile_home / 'state.db') as db:
        db.create_session('cron-empty-1', 'cron')
        db.append_message('cron-empty-1', 'assistant', 'Routine cron check: all green.')
    rev_before = ava_idx.snapshot()['index_revision']
    delta_empty = ava_idx.refresh_recent(max_sessions=25)
    assert delta_empty['changed'] is False
    assert ava_idx.snapshot()['index_revision'] == rev_before
    assert not ava_idx.snapshot()['warm_pending']

    query_calls = 0
    real_query = methods_files.query_index

    def counting_query(*args, **kwargs):
        nonlocal query_calls
        query_calls += 1
        return real_query(*args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(methods_files, 'query_index', counting_query)
        after_empty = rpc('files.index', profile='default', all_profiles=True, category='media', limit=10)['result']
    assert query_calls == 0
    assert after_empty['snapshot_id'] == before['snapshot_id']
    assert after_empty['index_revision'] == before['index_revision']

    # 2. New session WITH an image IS indexed by refresh_recent without setting warm_pending=True
    new_img = root / 'outputs' / 'cron-shot.png'
    new_img.write_bytes(b'\x89PNG\r\n\x1a\ncron')
    with SessionDB(db_path=mobile_home / 'state.db') as db:
        db.create_session('cron-media-1', 'cron')
        db.append_message('cron-media-1', 'assistant', f'MEDIA:{new_img}')
    delta_img = ava_idx.refresh_recent(max_sessions=25)
    assert delta_img['changed'] is True
    assert not ava_idx.snapshot()['warm_pending']
    after_img = rpc('files.index', profile='default', all_profiles=True, category='media', limit=10)['result']
    assert after_img['totals']['media'] == 3
    assert any(item['display_name'] == 'cron-shot.png' for item in after_img['items'])
    assert after_img['snapshot_id'] != before['snapshot_id']

    # 3. Archiving an indexed session with entries invalidates immediately
    with sqlite3.connect(mobile_home / 'state.db', isolation_level=None) as conn:
        conn.execute("UPDATE sessions SET archived=1 WHERE id='cron-media-1'")
    after_archive = rpc('files.index', profile='default', all_profiles=True, category='media', limit=10)['result']
    assert after_archive['totals']['media'] == 2
    assert all(item['display_name'] != 'cron-shot.png' for item in after_archive['items'])


def test_missing_sibling_index_enters_cold_path_instead_of_disappearing(multi_profile_indexed):
    mobile_home, _root = multi_profile_indexed
    links_index._QUERY_CACHE.clear()
    links_index._TOTALS_CACHE.clear()
    methods_files._ALL_PROFILES_CACHE.clear()
    methods_files._INDEX_META_CACHE.clear()

    iris_idx = mobile_home / 'profiles' / 'iris' / 'plugin_data' / 'cloudseed_mobile' / 'files-index.sqlite3'
    assert iris_idx.is_file()
    iris_idx.unlink()

    res = rpc('files.index', profile='default', all_profiles=True, category='media', limit=10)
    assert 'result' in res, res
    page = res['result']
    assert page['coverage']['complete'] is False
    assert page['coverage']['refresh_pending'] is True
    assert page['totals']['media'] is None
