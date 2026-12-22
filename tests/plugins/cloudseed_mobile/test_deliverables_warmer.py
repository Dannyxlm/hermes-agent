"""Files index warmer: converges without a Files open (round 9 U29, R24). Synthetic stores only."""
import sqlite3
import threading
import time

import pytest

from plugins.cloudseed_mobile import deliverables_index as ix
from plugins.cloudseed_mobile.deliverables_warmer import BACKOFF, IDLE, WORKING, DeliverablesWarmer
from tests.plugins.cloudseed_mobile.test_deliverables_index import store
from tests.plugins.cloudseed_mobile.test_workspace_files import setup_root
from tests.plugins.test_cloudseed_mobile import client


@pytest.fixture(autouse=True)
def _paths_exist(monkeypatch):
    monkeypatch.setattr(ix.DeliverablesIndex, '_exists', lambda self, row: True)


@pytest.fixture
def home_index(client):
    c, home = client
    root, wid = setup_root(c, home)
    store(home, root, 5)
    grants = [{'id': wid, 'root_path': str(root), 'name': 'Fixture'}]
    return home, root, grants


def converge(warmer, limit=50):
    states = []
    for _ in range(limit):
        states.append(warmer.run_once())
        if states[-1] == IDLE:
            return states
    raise AssertionError(f'warmer did not converge: {states[-5:]}')


def test_warmer_binds_sibling_without_changing_host_scope(tmp_path, monkeypatch):
    from agent.secret_scope import is_multiplex_active
    from hermes_constants import get_hermes_home, get_process_hermes_home
    from plugins.cloudseed_mobile.dashboard import plugin_api

    launch = tmp_path / 'launch'
    sibling = launch / 'profiles' / 'sibling'
    sibling.mkdir(parents=True)
    (sibling / 'state.db').touch()
    monkeypatch.setenv('HERMES_HOME', str(launch))
    seen = []

    def record_index(profile, *, files_index=False):
        seen.append((profile, files_index, get_hermes_home(), get_process_hermes_home()))

    monkeypatch.setattr(plugin_api, 'deliverable_store', record_index)
    multiplex_before = is_multiplex_active()
    plugin_api.warm_indexes()

    assert ('sibling', True, sibling, launch) in seen
    assert get_hermes_home() == launch
    assert is_multiplex_active() is multiplex_before


def test_version_bump_converges_without_a_files_request(home_index):
    home, _root, grants = home_index
    index = ix.DeliverablesIndex(home, 'default', grants)
    warmer = DeliverablesWarmer(lambda: [index], max_sessions=2)

    states = converge(warmer)
    assert WORKING in states
    snap = index.snapshot()
    assert snap['refresh_status'] == 'ready' and snap['indexed_sessions'] == 5
    assert not snap['warm_pending']

    with index.connection() as db:  # an older runtime's cache, as after a scan_version bump
        db.execute("UPDATE meta SET value='4' WHERE key='scan_version'")
    assert index.snapshot()['warm_pending']
    converge(warmer)
    snap = index.snapshot()
    assert snap['refresh_status'] == 'ready' and snap['indexed_sessions'] == 5


def test_source_churn_alone_is_left_to_files_opens(home_index):
    home, _root, grants = home_index
    index = ix.DeliverablesIndex(home, 'default', grants)
    warmer = DeliverablesWarmer(lambda: [index], max_sessions=10)
    converge(warmer)
    with sqlite3.connect(home / 'state.db') as db:
        db.execute("INSERT INTO messages VALUES(99,'0','assistant','more',NULL,NULL,NULL,NULL,1,'99')")
    snap = index.snapshot()
    assert snap['refresh_pending'] and not snap['warm_pending']
    calls = []
    index.refresh = lambda **kw: calls.append(kw)
    assert warmer.run_once() == IDLE and calls == []


def test_grant_change_requeues_the_profile(home_index):
    home, root, grants = home_index
    current = {'grants': grants}
    warmer = DeliverablesWarmer(lambda: [ix.DeliverablesIndex(home, 'default', current['grants'])], max_sessions=10)
    converge(warmer)
    current['grants'] = grants + [{'id': 'other', 'root_path': str(root / 'outputs'), 'name': 'Other'}]
    assert ix.DeliverablesIndex(home, 'default', current['grants']).snapshot()['warm_pending']
    converge(warmer)
    assert not ix.DeliverablesIndex(home, 'default', current['grants']).snapshot()['warm_pending']


def test_lock_contention_backs_off_and_doubles_the_wait(home_index):
    home, _root, grants = home_index
    index = ix.DeliverablesIndex(home, 'default', grants)
    calls, waits = [], []
    index.refresh = lambda **kw: calls.append(kw)

    def wait(seconds):
        waits.append(seconds)
        return len(waits) > 4

    warmer = DeliverablesWarmer(lambda: [index], initial_delay=0, interval=10, max_backoff=35, wait=wait)
    assert index.lock.acquire(blocking=False)
    try:
        assert warmer.run_once() == BACKOFF
        warmer._run()
    finally:
        index.lock.release()
    assert calls == []
    assert waits == [0, 10, 20, 35, 35]


def test_failed_scan_resumes_from_its_checkpoint(home_index):
    home, _root, grants = home_index
    index = ix.DeliverablesIndex(home, 'default', grants)
    real_refresh = index.refresh
    calls, at_failure = [], []

    def flaky_refresh(**kw):
        calls.append(kw)
        if len(calls) == 2:
            at_failure.append(index.snapshot()['indexed_sessions'])
            raise OSError('disk hiccup')
        return real_refresh(**kw)

    index.refresh = flaky_refresh
    waits = []

    def wait(seconds):
        waits.append(seconds)
        return not index.snapshot()['warm_pending'] or len(waits) > 20

    DeliverablesWarmer(lambda: [index], initial_delay=0, interval=1, max_sessions=2, wait=wait)._run()
    snap = index.snapshot()
    assert at_failure == [2]
    assert snap['indexed_sessions'] == 5 and snap['refresh_status'] == 'ready'


def test_shutdown_cancels_the_inflight_refresh_and_joins():
    entered, cancelled = threading.Event(), []

    class SlowIndex:
        lock = threading.Lock()

        def snapshot(self):
            return {'warm_pending': True}

        def refresh(self, max_sessions, cancel):
            entered.set()
            cancelled.append(cancel.wait(10))

    warmer = DeliverablesWarmer(lambda: [SlowIndex()], initial_delay=0)
    warmer.start()
    assert entered.wait(5)
    started = time.monotonic()
    warmer.stop(timeout=5)
    assert time.monotonic() - started < 2
    assert cancelled == [True]
    assert warmer._thread is None
    assert not any(t.name == 'cloudseed-deliverables-warmer' for t in threading.enumerate())


def test_dashboard_lifespan_starts_and_stops_the_warmer(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from plugins.cloudseed_mobile.dashboard import plugin_api as api

    events = []

    class Recorder:
        def __init__(self, indexes, **_kw):
            events.append('init')

        def start(self):
            events.append('start')

        def stop(self, timeout=5.0):
            events.append('stop')

    monkeypatch.setattr(api, 'DeliverablesWarmer', Recorder)
    app = FastAPI()
    app.include_router(api.router, prefix='/api/plugins/cloudseed_mobile')
    with TestClient(app):
        assert events == ['init', 'start']
    assert events == ['init', 'start', 'stop']


def test_warmer_start_respects_no_background_services_env(tmp_path, monkeypatch):
    warmer = DeliverablesWarmer(list, initial_delay=0)
    before = [t for t in threading.enumerate() if t.name == 'cloudseed-deliverables-warmer']
    monkeypatch.setenv('HERMES_DASHBOARD_NO_BACKGROUND_SERVICES', '1')
    warmer.start()
    try:
        assert warmer._thread is None
        after = [t for t in threading.enumerate() if t.name == 'cloudseed-deliverables-warmer']
        assert len(after) == len(before)
    finally:
        warmer.stop(timeout=1.0)


def test_warmer_defaults_and_ava_first_order():
    order = []

    class FakeIdx:
        def __init__(self, profile, pending_steps):
            self.profile = profile
            self.home = f'/tmp/{profile}'
            self.lock = threading.Lock()
            self.files_index = True
            self._pending = pending_steps

        def snapshot(self):
            return {'warm_pending': self._pending > 0, 'refresh_status': 'ready' if self._pending == 0 else 'partial'}

        def refresh(self, max_sessions, cancel):
            order.append(self.profile)
            self._pending = max(0, self._pending - 1)

    default_idx = FakeIdx('default', 2)
    matisse_idx = FakeIdx('matisse', 1)
    iris_idx = FakeIdx('iris', 1)
    warmer = DeliverablesWarmer(lambda: [matisse_idx, iris_idx, default_idx])
    assert warmer._initial_delay == 5.0
    assert warmer._idle_interval == 120.0

    # Tick 1: default still pending -> stops after default (Ava-first).
    assert warmer.run_once() == WORKING
    assert order == ['default']
    # Tick 2: default finishes, then teammates warm.
    assert warmer.run_once() == IDLE
    assert order == ['default', 'default', 'matisse', 'iris']


def test_teammate_thumbnail_prewarm_writes_to_teammate_profile_cache(tmp_path, monkeypatch):
    from PIL import Image
    from hermes_constants import get_hermes_home
    from hermes_state import SessionDB
    from plugins.cloudseed_mobile import links_index
    from plugins.cloudseed_mobile.dashboard import plugin_api
    from tui_gateway.launch_profile_policy import profile_config_scope

    launch = tmp_path / 'launch'
    matisse = launch / 'profiles' / 'matisse'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    img_path = ws / 'outputs' / 'hero.png'
    Image.new('RGB', (960, 640), (30, 120, 200)).save(img_path, format='PNG')

    launch.mkdir(parents=True)
    matisse.mkdir(parents=True)
    (launch / 'config.yaml').write_text(f'cloudseed_mobile:\n  workspace_root: {tmp_path}\n')
    (matisse / 'config.yaml').write_text(f'cloudseed_mobile:\n  workspace_root: {tmp_path}\n')
    with SessionDB(db_path=matisse / 'state.db') as db:
        db.create_session('mat-1', 'desktop')
        db.append_message('mat-1', 'assistant', f'MEDIA:{img_path}')

    monkeypatch.setenv('HERMES_HOME', str(launch))
    with profile_config_scope(matisse):
        idx = plugin_api.deliverable_store('matisse', files_index=True)
        for _ in range(10):
            idx.refresh(max_sessions=50)
            if not idx.snapshot()['refresh_pending']:
                break

    links_index._TOTALS_CACHE.clear()
    res1 = plugin_api.warm_profile_media_and_totals(idx, profile_home=matisse, thumb_budget=20, thumb_width=480)
    assert res1['totals'] is True
    assert res1['thumbs_warmed'] == 1
    assert res1['thumbs_skipped'] == 0
    assert get_hermes_home().resolve() == launch.resolve()

    teammate_thumbs = list((matisse / 'cache' / 'mobile_thumbs').rglob('*.webp'))
    launch_thumbs = list((launch / 'cache' / 'mobile_thumbs').rglob('*.webp')) if (launch / 'cache' / 'mobile_thumbs').exists() else []
    assert len(teammate_thumbs) == 1
    assert launch_thumbs == []

    # Second pass skips already-cached file without re-encoding.
    res2 = plugin_api.warm_profile_media_and_totals(idx, profile_home=matisse, thumb_budget=20, thumb_width=480)
    assert res2['thumbs_warmed'] == 0
    assert res2['thumbs_skipped'] == 1


def test_warmer_orders_default_files_index_before_legacy_and_teammates(tmp_path, monkeypatch):
    from plugins.cloudseed_mobile.dashboard import plugin_api

    launch = tmp_path / 'launch'
    matisse = launch / 'profiles' / 'matisse'
    launch.mkdir(parents=True)
    matisse.mkdir(parents=True)
    (launch / 'state.db').touch()
    (matisse / 'state.db').touch()
    monkeypatch.setenv('HERMES_HOME', str(launch))

    class StubIdx:
        def __init__(self, profile, files_index):
            self.profile = profile
            self.files_index = files_index
            self.home = launch if profile == 'default' else matisse
            self.lock = threading.Lock()

    monkeypatch.setattr(plugin_api, 'deliverable_store', lambda profile, files_index=False: StubIdx(profile, files_index))
    targets = plugin_api.warm_targets()
    assert [(name, idx.files_index) for name, _home, idx in targets] == [
        ('default', True),
        ('default', False),
        ('matisse', True),
    ]

    # DeliverablesWarmer enforces the same order even if given legacy before files_index.
    warmer = DeliverablesWarmer(lambda: [StubIdx('matisse', True), StubIdx('default', False), StubIdx('default', True)])
    assert [(name, idx.files_index) for name, _home, idx in warmer._collect_targets()] == [
        ('default', True),
        ('default', False),
        ('matisse', True),
    ]


def test_cursorless_index_seeds_via_full_refresh_without_dropping_older_sessions(tmp_path, monkeypatch):
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('base', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)
    assert not index.snapshot()['warm_pending']

    # Simulate pre-deploy upgraded index: valid source_signature/generation, NO delta cursors.
    with index.connection() as db:
        db.execute("DELETE FROM meta WHERE key IN ('last_message_id', 'last_session_rowid')")
    old_sig = index.snapshot()['source_signature']

    # Insert 30 new sessions (> default budget=25), each with its own deliverable image.
    names = []
    with SessionDB(db_path=home / 'state.db') as db:
        for i in range(30):
            img = ws / 'outputs' / f'img-{i:02d}.png'
            img.write_bytes(b'\x89PNG\r\n\x1a\n' + str(i).encode())
            names.append(img.name)
            sid = f'sess-{i:02d}'
            db.create_session(sid, 'desktop')
            db.append_message(sid, 'assistant', f'MEDIA:{img}')

    res = index.refresh_recent(max_sessions=25)
    assert res['needs_full_seed'] is True
    assert res['scanned'] == 0
    snap = index.snapshot()
    assert 'last_message_id' not in snap and 'last_session_rowid' not in snap
    assert snap['source_signature'] == old_sig

    # Warmer drives bounded full refresh until every single one of the 30 sessions is indexed.
    warmer = DeliverablesWarmer(lambda: [index], max_sessions=10, recent_max_sessions=25)
    warmer.run_recent_once()
    for _ in range(20):
        if not index.snapshot()['warm_pending']:
            break
        warmer.run_once()
    assert not index.snapshot()['warm_pending']
    with index.connection(read_only=True) as db:
        stored = {r[0] for r in db.execute("SELECT DISTINCT sid FROM entries WHERE sid LIKE 'sess-%'")}
    assert stored == {f'sess-{i:02d}' for i in range(30)}
    assert 'last_message_id' in index.snapshot() and 'last_session_rowid' in index.snapshot()


def test_refresh_recent_time_budget_stop_does_not_jump_cursors(tmp_path, monkeypatch):
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('base', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)
    base_sig = index.snapshot()['source_signature']

    msg_ids = {}
    with SessionDB(db_path=home / 'state.db') as db:
        for i in range(3):
            img = ws / 'outputs' / f'late-{i}.png'
            img.write_bytes(b'\x89PNG\r\n\x1a\n' + str(i).encode())
            sid = f'late-{i}'
            db.create_session(sid, 'desktop')
            msg_ids[sid] = db.append_message(sid, 'assistant', f'MEDIA:{img}')

    # Trip time deadline right after the first session completes.
    real_monotonic = ix.time.monotonic
    real_one = index._refresh_one_recent_session
    expired = {'hit': False}

    def fake_monotonic():
        base = real_monotonic()
        return base + 10.0 if expired['hit'] else base

    def one_then_expire(*args, **kwargs):
        res = real_one(*args, **kwargs)
        expired['hit'] = True
        return res

    with monkeypatch.context() as local:
        local.setattr(ix.time, 'monotonic', fake_monotonic)
        local.setattr(index, '_refresh_one_recent_session', one_then_expire)
        res1 = index.refresh_recent(max_sessions=25)
    assert res1['scanned'] == 1
    assert res1['more'] is True
    snap1 = index.snapshot()
    assert snap1['last_message_id'] == msg_ids['late-0']
    assert snap1['last_message_id'] < msg_ids['late-2']
    assert snap1['source_signature'] == base_sig

    # Next pass catches up the remaining sessions cleanly without losing late-1 or late-2.
    res2 = index.refresh_recent(max_sessions=25)
    assert res2['more'] is False
    snap2 = index.snapshot()
    assert snap2['last_message_id'] == msg_ids['late-2']
    with index.connection(read_only=True) as db:
        stored = {r[0] for r in db.execute("SELECT DISTINCT sid FROM entries WHERE sid LIKE 'late-%'")}
    assert stored == {'late-0', 'late-1', 'late-2'}
    # Update-only/signature invariant: refresh_recent does NOT stamp source_signature.
    assert snap2['source_signature'] == base_sig
    assert snap2['refresh_pending'] is True


def test_refresh_recent_error_keeps_meta_coherent_with_committed_rows(tmp_path, monkeypatch):
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('base', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)
    rev_before = index.snapshot()['index_revision']

    msg_ids = {}
    with SessionDB(db_path=home / 'state.db') as db:
        for sid in ('ok-1', 'boom-2'):
            img = ws / 'outputs' / f'{sid}.png'
            img.write_bytes(b'\x89PNG\r\n\x1a\n' + sid.encode())
            db.create_session(sid, 'desktop')
            msg_ids[sid] = db.append_message(sid, 'assistant', f'MEDIA:{img}')

    real_one = index._refresh_one_recent_session

    def flaky_one(cache, source, session_columns, msg_columns, session, meta, lineage_nodes, deadline, cancel):
        if session['id'] == 'boom-2':
            meta['scan_coverage'] = {'files_partial': True}
            raise sqlite3.OperationalError('disk error mid-pass')
        return real_one(cache, source, session_columns, msg_columns, session, meta, lineage_nodes, deadline, cancel)

    with monkeypatch.context() as local:
        local.setattr(index, '_refresh_one_recent_session', flaky_one)
        res = index.refresh_recent(max_sessions=25)
    assert res['status'] == 'error'
    assert res['changed'] is True
    assert res['scanned'] == 1
    snap = index.snapshot()
    assert snap['index_revision'] != rev_before
    assert snap['last_message_id'] == msg_ids['ok-1']
    assert 'scan_coverage' not in snap
    with index.connection(read_only=True) as db:
        sids = {r[0] for r in db.execute('SELECT DISTINCT sid FROM entries')}
    assert sids == {'ok-1'}


def test_refresh_recent_does_not_stamp_source_signature_on_update_only_change(tmp_path):
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('s1', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)
    sig_before = index.snapshot()['source_signature']

    with sqlite3.connect(home / 'state.db', isolation_level=None) as db:
        db.execute("UPDATE sessions SET title='renamed' WHERE id='s1'")
    assert index.snapshot()['refresh_pending'] is True

    res = index.refresh_recent(max_sessions=25)
    assert res['status'] == 'idle'
    assert res['scanned'] == 0
    assert index.snapshot()['source_signature'] == sig_before
    assert index.snapshot()['refresh_pending'] is True


def test_refresh_recent_drains_more_than_budget_new_sessions(tmp_path):
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('base', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)
    base_rowid = index.snapshot()['last_session_rowid']

    # Insert 30 new empty sessions (> budget=25): sess_more MUST NOT block the session phase.
    with SessionDB(db_path=home / 'state.db') as db:
        for i in range(30):
            db.create_session(f'empty-{i:02d}', 'cron')

    res1 = index.refresh_recent(max_sessions=25)
    assert res1['scanned'] == 25
    assert res1['more'] is True
    mid_rowid = index.snapshot()['last_session_rowid']
    assert mid_rowid >= base_rowid + 25

    res2 = index.refresh_recent(max_sessions=25)
    assert res2['scanned'] == 5
    assert res2['more'] is False
    final_rowid = index.snapshot()['last_session_rowid']
    assert final_rowid >= base_rowid + 30


def test_warmer_does_not_fast_retry_on_no_progress_or_error(tmp_path, monkeypatch):
    from hermes_state import SessionDB

    class FakeIdx:
        def __init__(self, result):
            self.profile = 'default'
            self.home = tmp_path
            self.lock = threading.Lock()
            self.files_index = True
            self._result = result
            self.refresh_calls = 0

        def snapshot(self):
            return {'warm_pending': False, 'refresh_status': 'ready'}

        def refresh_recent(self, max_sessions, cancel):
            return dict(self._result)

        def refresh(self, max_sessions, cancel):
            self.refresh_calls += 1

    # 1. more=True with scanned=0 -> no fast retry; _run() uses idle_interval.
    no_prog = FakeIdx({'status': 'idle', 'more': True, 'scanned': 0, 'needs_full_seed': False})
    waits = []
    def record_wait(seconds):
        waits.append(seconds)
        return len(waits) >= 2
    warmer = DeliverablesWarmer(lambda: [no_prog], initial_delay=0, interval=10, idle_interval=120, wait=record_wait)
    assert warmer.run_recent_once() is False
    warmer._run()
    assert waits == [0, 120]

    # 2. status='error' with more=True, scanned=1 -> no fast retry; _run() uses idle_interval.
    err_idx = FakeIdx({'status': 'error', 'more': True, 'scanned': 1, 'needs_full_seed': False})
    waits.clear()
    warmer_err = DeliverablesWarmer(lambda: [err_idx], initial_delay=0, interval=10, idle_interval=120, wait=record_wait)
    assert warmer_err.run_recent_once() is False
    warmer_err._run()
    assert waits == [0, 120]

    # 3. Oversized first dirty session hands off to checkpointed refresh() instead of retrying whole forever.
    home = tmp_path / 'real'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws'}]
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('base', 'desktop')
    index = ix.DeliverablesIndex(home, 'default', grants, files_index=True)
    index.refresh(max_sessions=100)

    img = ws / 'outputs' / 'big.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\nbig')
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('oversized', 'desktop')
        db.append_message('oversized', 'assistant', f'MEDIA:{img}')

    with monkeypatch.context() as local:
        local.setattr(index, '_refresh_one_recent_session', lambda *a, **kw: (False, False))
        handoff = index.refresh_recent(max_sessions=25)
        assert handoff['scanned'] == 0
        assert handoff['more'] is False
        assert handoff['needs_full_seed'] is True

        refresh_calls = []
        real_refresh = index.refresh
        def spy_refresh(**kw):
            refresh_calls.append(kw)
            return real_refresh(**kw)
        local.setattr(index, 'refresh', spy_refresh)
        w = DeliverablesWarmer(lambda: [index], max_sessions=10, recent_max_sessions=25)
        w.run_recent_once()
    assert len(refresh_calls) == 1
    for _ in range(10):
        if not index.snapshot()['warm_pending']:
            break
        index.refresh(max_sessions=10)
    assert not index.snapshot()['warm_pending']
    with index.connection(read_only=True) as db:
        assert {r[0] for r in db.execute("SELECT DISTINCT sid FROM entries WHERE sid='oversized'")} == {'oversized'}


def test_multibatch_scan_finishes_ready_without_epoch_resets_across_quick_folder_and_append_churn(tmp_path):
    """Regression for scan_epoch=43 non-convergence on default:
    1. Flipping UI-only quick_folders mid-scan must not change grant_signature or reset scan_epoch.
    2. New messages/sessions appended during or after a multi-batch full scan must be caught up
       incrementally so refresh_status reaches 'ready' without kicking off endless full-scan epochs.
    """
    from hermes_state import SessionDB

    home = tmp_path / 'home'
    ws = tmp_path / 'ws'
    (ws / 'outputs').mkdir(parents=True)
    home.mkdir()
    with SessionDB(db_path=home / 'state.db') as db:
        for i in range(12):
            sid = f'seed-{i:02d}'
            db.create_session(sid, 'desktop')
            db.append_message(sid, 'assistant', f'hello {i}')

    quick = {'outputs': True, 'plans': False, 'reports': False}

    def current_index():
        grants = [{'id': 'w1', 'root_path': str(ws), 'name': 'ws', 'quick_folders': dict(quick)}]
        return ix.DeliverablesIndex(home, 'default', grants, files_index=True)

    warmer = DeliverablesWarmer(lambda: [current_index()], max_sessions=4, recent_max_sessions=25)

    # Tick 1: starts scan_epoch=1 and indexes first 4 of 12 sessions.
    assert warmer.run_once() == WORKING
    snap1 = current_index().snapshot()
    assert snap1['scan_epoch'] == 1
    assert snap1['indexed_sessions'] == 4
    assert snap1['warm_pending'] is True

    # Mid-scan: flip UI-only quick_folders AND append a new session + message to state.db.
    quick['plans'] = True
    quick['reports'] = True
    new_file = ws / 'outputs' / 'mid-scan.png'
    new_file.write_bytes(b'\x89PNG\r\n\x1a\nmid')
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('mid-new', 'desktop')
        db.append_message('mid-new', 'assistant', f'MEDIA:{new_file}')

    # Remaining ticks MUST finish scan_epoch=1 without resetting or bumping scan_epoch.
    for _ in range(10):
        state = warmer.run_once()
        if state == IDLE:
            break
    assert state == IDLE
    after_full = current_index().snapshot()
    assert after_full['scan_epoch'] == 1
    assert after_full['warm_pending'] is False
    # source_signature drifted during the multi-batch scan, so refresh_pending is True
    # (and snapshot reports refresh_status='refresh_pending' until delta catch-up promotes it).
    assert after_full['refresh_pending'] is True
    with current_index().connection(read_only=True) as db:
        assert current_index()._meta(db)['refresh_status'] == 'ready'

    # Warmer delta pass catches up mid-new, then a Files-open refresh() promotes source_signature
    # WITHOUT launching scan_epoch=2.
    assert warmer.run_recent_once() is False
    current_index().refresh(max_sessions=20)
    settled = current_index().snapshot()
    assert settled['scan_epoch'] == 1
    assert settled['refresh_status'] == 'ready'
    assert settled['refresh_pending'] is False
    assert settled['warm_pending'] is False
    with current_index().connection(read_only=True) as db:
        assert {r[0] for r in db.execute("SELECT DISTINCT sid FROM entries WHERE sid='mid-new'")} == {'mid-new'}

    # Further append-only traffic followed directly by Files-open refresh() ALSO stays on scan_epoch=1.
    later_file = ws / 'outputs' / 'later.png'
    later_file.write_bytes(b'\x89PNG\r\n\x1a\nlater')
    with SessionDB(db_path=home / 'state.db') as db:
        db.create_session('after-new', 'desktop')
        db.append_message('after-new', 'assistant', f'MEDIA:{later_file}')
    current_index().refresh(max_sessions=20)
    settled2 = current_index().snapshot()
    assert settled2['scan_epoch'] == 1
    assert settled2['refresh_status'] == 'ready'
    assert settled2['refresh_pending'] is False
    assert settled2['warm_pending'] is False
    with current_index().connection(read_only=True) as db:
        assert {r[0] for r in db.execute("SELECT DISTINCT sid FROM entries WHERE sid='after-new'")} == {'after-new'}
