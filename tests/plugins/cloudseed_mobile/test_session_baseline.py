"""The Files index calls itself current only when every session matches what it indexed. Synthetic stores only."""
import json
import sqlite3

import pytest

from plugins.cloudseed_mobile import deliverables_index as ix, session_baseline
from plugins.cloudseed_mobile.deliverables_warmer import DeliverablesWarmer
from plugins.cloudseed_mobile.workspace_files import digest

PNG = b'\x89PNG\r\n\x1a\n'


@pytest.fixture(autouse=True)
def _paths_exist(monkeypatch):
    monkeypatch.setattr(ix.DeliverablesIndex, '_exists', lambda self, row: True)
    # One refresh must index every fixture session, however slow the machine is.
    monkeypatch.setattr(ix, 'REFRESH_SECONDS', 60)


class Fixture:
    def __init__(self, root):
        self.home, self.ws = root / 'home', root / 'ws'
        (self.ws / 'outputs').mkdir(parents=True)
        self.home.mkdir()
        self.grants = [{'id': 'w1', 'root_path': str(self.ws), 'name': 'ws',
                        'quick_folders': {'outputs': True, 'plans': False, 'reports': False}}]
        self.index = ix.DeliverablesIndex(self.home, 'default', self.grants, files_index=True)

    def db(self):
        from hermes_state import SessionDB
        return SessionDB(db_path=self.home / 'state.db')

    def sql(self, statement, *args):
        with sqlite3.connect(self.home / 'state.db') as db:
            db.execute(statement, args)
        db.close()

    def deliver(self, sid, name, *, create=True):
        path = self.ws / 'outputs' / name
        path.write_bytes(PNG + name.encode())
        with self.db() as db:
            if create:
                db.create_session(sid, 'desktop')
            return db.append_message(sid, 'assistant', f'MEDIA:{path}')

    def listed(self):
        with self.index.connection(read_only=True) as db:
            return {json.loads(r[0])['display_name'] for r in db.execute('SELECT data FROM entries')}

    def meta(self):
        with self.index.connection(read_only=True) as db:
            return self.index._meta(db)


@pytest.fixture
def files(tmp_path):
    fixture = Fixture(tmp_path)
    fixture.first = {name: fixture.deliver(name, f'{name}.png') for name in ('a', 'b', 'c')}
    fixture.index.refresh(max_sessions=100)
    snap = fixture.index.snapshot()
    assert (snap['refresh_pending'], snap['scan_epoch']) == (False, 1)
    return fixture


# ── A deploy does not rebuild the index ──────────────────────────────────

def _store_legacy_grant(files):
    with files.index.connection() as db:
        db.execute("UPDATE meta SET value=? WHERE key='grant_signature'", (json.dumps(digest(files.grants)),))


@pytest.mark.parametrize('source_moved', [False, True])
def test_an_index_with_the_older_grant_digest_stays_readable_and_keeps_its_generation(files, source_moved):
    before = files.index.snapshot()
    _store_legacy_grant(files)
    if source_moved:
        files.deliver('d', 'd.png')

    snap = files.index.snapshot()
    assert snap['generation'] == before['generation'], 'reads were fenced off before the first refresh'
    assert snap['warm_pending'] is False
    assert files.index.query()['items'], 'published files disappeared'

    files.index.refresh(max_sessions=100)
    meta = files.meta()
    assert meta['grant_signature'] == files.index._grant_signature() != digest(files.grants)
    assert (meta['generation'], meta['scan_epoch']) == (before['generation'], 1)
    assert files.listed() >= {'a.png', 'b.png', 'c.png'}


def test_the_recent_pass_accepts_and_renames_the_older_grant_digest(files):
    _store_legacy_grant(files)
    files.deliver('d', 'd.png')
    assert files.index.refresh_recent()['status'] == 'updated'
    assert files.meta()['grant_signature'] == files.index._grant_signature()
    assert 'd.png' in files.listed()


def test_a_real_grant_change_still_fences_and_resets(files):
    files.grants[0]['root_path'] = str(files.ws / 'outputs')
    assert files.index.snapshot()['generation'] is None
    before = files.meta()['generation']
    files.index.refresh(max_sessions=100)
    assert files.meta()['generation'] != before


# ── Mixed writes ─────────────────────────────────────────────────────────

def _edit(files):
    files.sql("UPDATE messages SET content='nothing here' WHERE id=?", files.first['a'])


def _hide(files):
    files.sql('UPDATE messages SET active=0 WHERE id=?', files.first['a'])


def _remove(files):
    files.sql('DELETE FROM messages WHERE id=?', files.first['a'])


@pytest.mark.parametrize('recent_pass_first', [False, True])
@pytest.mark.parametrize('change', [_edit, _hide, _remove])
def test_a_change_to_one_session_is_not_hidden_by_an_append_to_another(files, change, recent_pass_first):
    change(files)
    files.deliver('b', 'b2.png', create=False)
    if recent_pass_first:
        files.index.refresh_recent()
        assert files.index.snapshot()['refresh_pending'], 'a partial look at the source called it current'
    files.index.refresh(max_sessions=100)
    assert files.listed() == {'b.png', 'b2.png', 'c.png'}
    snap = files.index.snapshot()
    assert (snap['refresh_pending'], snap['scan_epoch']) == (False, 1)


def test_equal_sums_over_different_visible_messages_are_a_change(files):
    """Rows n+0..n+3: hiding the outer pair or the inner pair leaves the same count, bounds and sums."""
    outer = [files.deliver('a', 'outer-1.png', create=False)]
    inner = [files.deliver('a', f'inner-{n}.png', create=False) for n in (1, 2)]
    outer.append(files.deliver('a', 'outer-2.png', create=False))
    assert sum(outer) == sum(inner)
    hide = 'UPDATE messages SET active=? WHERE id IN (?,?)'
    files.sql(hide, 0, *outer)
    files.index.refresh(max_sessions=100)
    assert files.listed() == {'a.png', 'b.png', 'c.png', 'inner-1.png', 'inner-2.png'}

    files.sql(hide, 1, *outer)
    files.sql(hide, 0, *inner)
    files.index.refresh(max_sessions=100)
    assert files.listed() == {'a.png', 'b.png', 'c.png', 'outer-1.png', 'outer-2.png'}


def test_a_changed_timestamp_alone_is_a_change(files):
    def observed():
        with files.index.connection(read_only=True) as db:
            return db.execute("SELECT sort_time FROM index_occurrences WHERE sid='a'").fetchall()
    before = observed()
    files.sql('UPDATE messages SET timestamp=timestamp-86400 WHERE id=?', files.first['a'])
    files.index.refresh(max_sessions=100)
    assert observed() != before


def test_the_message_aggregate_never_leaves_the_covering_index(files):
    statements = []
    with sqlite3.connect(files.home / 'state.db') as db:
        db.set_trace_callback(statements.append)
        session_baseline.read_source_state(db)
        session_baseline.read_source_state(db, 'a')
        db.set_trace_callback(None)
        plans = [db.execute(f'EXPLAIN QUERY PLAN {sql}').fetchall() for sql in statements if 'FROM messages' in sql]
    db.close()
    assert len(plans) == 2
    assert all('USING COVERING INDEX' in row[3] for plan in plans for row in plan)


def test_a_session_moved_beside_an_append_is_projected_again(files):
    files.sql("UPDATE sessions SET title='Renamed chat' WHERE id='a'")
    files.deliver('b', 'b2.png', create=False)
    files.index.refresh(max_sessions=100)
    with files.index.connection(read_only=True) as db:
        search = db.execute("SELECT search FROM entries WHERE sid='a'").fetchone()[0]
    assert 'renamed chat' in search


def test_a_session_deleted_while_the_warmer_runs_leaves_the_index(files):
    """Its rowid is reused by the next session, so neither a count nor a high-water mark shows it."""
    with files.db() as db:
        assert db.delete_session('c')
    files.deliver('d', 'd.png')
    warmer = DeliverablesWarmer(lambda: [files.index], max_sessions=10, recent_max_sessions=25)
    warmer.run_recent_once()
    files.index.refresh(max_sessions=100)
    assert files.listed() == {'a.png', 'b.png', 'd.png'}
    assert files.index.snapshot()['refresh_pending'] is False


def test_more_changes_than_one_batch_stay_pending_until_the_last_is_read(files):
    for sid in ('a', 'b', 'c'):
        files.sql("UPDATE messages SET content='gone' WHERE id=?", files.first[sid])
    files.index.refresh(max_sessions=1)
    snap = files.index.snapshot()
    assert (snap['refresh_pending'], snap['warm_pending'], len(files.listed())) == (True, True, 2)
    warmer = DeliverablesWarmer(lambda: [files.index], max_sessions=1)
    for _ in range(4):
        warmer.run_once()
    snap = files.index.snapshot()
    assert (snap['refresh_pending'], snap['warm_pending'], snap['scan_epoch']) == (False, False, 1)
    assert files.listed() == set()


def test_a_source_that_can_hide_an_edit_is_reconciled_in_full(files, monkeypatch):
    real = session_baseline.read_source_state
    monkeypatch.setattr(session_baseline, 'read_source_state', lambda *a: session_baseline.SourceState(
        False, real(*a).sessions))
    files.deliver('b', 'b2.png', create=False)
    files.index.refresh(max_sessions=100)
    assert files.index.snapshot()['scan_epoch'] == 2
    assert 'b2.png' in files.listed()


# ── Writes that change nothing indexed ───────────────────────────────────

def _spy_scans(files, monkeypatch):
    read = []
    original = files.index._messages
    monkeypatch.setattr(files.index, '_messages', lambda source, columns, sid, *a, **k: (
        read.append(sid), original(source, columns, sid, *a, **k))[1])
    return read


def test_a_heartbeat_settles_without_reading_a_session_or_starting_an_epoch(files, monkeypatch):
    read = _spy_scans(files, monkeypatch)
    for beat in range(3):
        files.sql("INSERT OR REPLACE INTO state_meta(key,value) VALUES('synthetic.heartbeat',?)", str(beat))
        files.sql('UPDATE sessions SET last_activity_at=?', float(beat))
        assert files.index.snapshot()['refresh_pending']
        files.index.refresh(max_sessions=100)
        snap = files.index.snapshot()
        assert (snap['refresh_pending'], snap['refresh_status'], snap['scan_epoch']) == (False, 'ready', 1)
    assert read == []


def test_every_session_is_read_again_in_time_without_a_new_epoch(files, monkeypatch):
    with files.index.connection() as db:  # drift that nothing in state.db explains
        db.execute("DELETE FROM entries WHERE sid='a'")
        db.execute("DELETE FROM segments WHERE sid='a'")
    monkeypatch.setattr(ix, 'REVERIFY_SECONDS', -1)
    for beat in range(4):
        files.sql("INSERT OR REPLACE INTO state_meta(key,value) VALUES('synthetic.heartbeat',?)", str(beat))
        files.index.refresh(max_sessions=1)
    assert 'a.png' in files.listed()
    assert files.index.snapshot()['scan_epoch'] == 1


def test_a_source_that_never_changes_is_still_read_again_in_time(files, monkeypatch):
    with files.index.connection() as db:  # drift, and nothing in state.db will ever move the signature
        db.execute("DELETE FROM entries WHERE sid='a'")
        db.execute("DELETE FROM segments WHERE sid='a'")
    read = _spy_scans(files, monkeypatch)
    files.index.refresh(max_sessions=100)
    assert read == [], 'nothing was due yet'
    with files.index.connection() as db:
        db.execute("UPDATE session_baseline SET verified_at=verified_at-? WHERE sid='a'", (ix.REVERIFY_SECONDS + 1,))
    files.index.refresh(max_sessions=100)
    assert (read, 'a.png' in files.listed()) == (['a'], True)
    files.index.refresh(max_sessions=100)
    assert read == ['a'], 'it was read again before the next one was due'
    assert files.index.snapshot()['scan_epoch'] == 1


def test_an_overdue_read_of_an_unchanged_source_is_pending_until_the_warmer_does_it(files, monkeypatch):
    def pending():
        snap = files.index.snapshot()
        with files.index.connection(read_only=True) as db:
            assert files.index.snapshot(db) == snap
        return snap['refresh_pending'], snap['warm_pending']
    read = _spy_scans(files, monkeypatch)
    signature = files.meta()['source_signature']
    assert pending() == (False, False)
    with files.index.connection() as db:
        db.execute("UPDATE session_baseline SET verified_at=verified_at-? WHERE sid='a'", (ix.REVERIFY_SECONDS + 1,))
    assert files.index.snapshot_inputs()[0] == signature, 'the source was meant to stay as it was'
    assert pending() == (True, True)
    assert DeliverablesWarmer(lambda: [files.index], max_sessions=10).run_once() == 'idle'
    assert (read, pending()) == (['a'], (False, False))


# ── One session too large for a slice ────────────────────────────────────

def test_a_large_session_is_read_from_checkpoints_without_reading_the_others_again(files, monkeypatch):
    monkeypatch.setattr(ix, 'MAX_MESSAGES', 2)
    for part in range(5):
        files.deliver('b', f'part-{part}.png', create=False)
    with monkeypatch.context() as slow:
        slow.setattr(files.index, '_refresh_one_recent_session', lambda *a, **k: (False, False))
        files.index.refresh(max_sessions=10)
    assert files.index.snapshot()['warm_pending'], 'nobody was told to finish the large session'
    read = _spy_scans(files, monkeypatch)
    for _ in range(10):
        files.index.refresh(max_sessions=10)
        if not files.index.snapshot()['warm_pending']:
            break
    assert set(read) == {'b'}
    assert files.listed() == {'a.png', 'b.png', 'c.png', *(f'part-{p}.png' for p in range(5))}
    assert files.index.snapshot()['refresh_pending'] is False


def test_descendants_are_read_again_when_their_lineage_moves(files):
    files.sql("UPDATE sessions SET parent_session_id='a' WHERE id='b'")
    files.index.refresh(max_sessions=100)
    files.sql("UPDATE sessions SET end_reason='compression' WHERE id='a'")
    for _ in range(3):
        files.index.refresh(max_sessions=100)
    assert files.index.snapshot()['refresh_pending'] is False
    with files.index.connection(read_only=True) as db:
        assert files.index._lineage(db, 'b') == {'a', 'b'}
