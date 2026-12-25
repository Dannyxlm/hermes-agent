"""Characterize canonical history pages before replacing full-lineage payload reads."""
import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from tests.persistence_sqlite.core._fork_store import SessionDB
from hermes_cli.web_routers import sessions


@pytest.fixture(scope='module')
def lineage_seed(tmp_path_factory):
    """Create the same long, compressed history once. No test shares its writable store."""
    path = tmp_path_factory.mktemp("lineage-seed") / 'state.db'
    with SessionDB(db_path=path) as db:
        for sid, parent in [('root', None), ('middle', 'root'), ('tip', 'middle')]:
            db.create_session(sid, 'desktop', parent_session_id=parent)
        expected = []
        for n in range(2000):
            sid = ['root', 'middle', 'tip'][min(n // 700, 2)]
            row_id = db.append_message(sid, 'assistant', f'row-{n}', timestamp=2000-n)
            expected.append((row_id, f'row-{n}'))
        # A copied protected tail wins representation but retains first-row order.
        db._conn.execute("UPDATE messages SET active=0, compacted=1 WHERE id=?", (expected[699][0],))
        clone = db.append_message('middle', 'assistant', 'row-699', timestamp=1301)
        expected[699] = (clone, 'row-699')
        db.create_session('sibling', 'desktop', parent_session_id='root', model_config={'_branched_from': 'root'})
        db.append_message('sibling', 'assistant', 'must-not-leak')
        db._conn.execute("UPDATE sessions SET end_reason='compression', ended_at=1 WHERE id IN ('root', 'middle')")
    return path, expected


@pytest.fixture
def lineage(lineage_seed, tmp_path):
    seed, expected = lineage_seed
    path = tmp_path / 'state.db'
    with closing(sqlite3.connect(seed)) as source, closing(sqlite3.connect(path)) as fresh:
        source.backup(fresh)
    with SessionDB(db_path=path) as db:
        yield db, list(expected)


@pytest.fixture
def legacy_lineage(tmp_path):
    path = tmp_path / 'legacy.db'
    with SessionDB(db_path=path) as db:
        db.create_session('root', 'desktop')
        db.append_message('root', 'user', 'old', timestamp=10)
        db._write_sql('UPDATE messages SET active=0, compacted=1')
        db.create_session('tip', 'desktop', parent_session_id='root')
        copied = db.append_message('tip', 'user', 'old', timestamp=10)
        newest = db.append_message('tip', 'assistant', 'new', timestamp=11)
        db._write_sql("UPDATE sessions SET end_reason='compression', ended_at=12 WHERE id='root'")
    with sqlite3.connect(path) as conn:
        dependent = conn.execute("SELECT type,name FROM sqlite_master WHERE type IN ('trigger','index') "
                                 "AND (sql LIKE '%display_identity%' OR sql LIKE '%display_order%')").fetchall()
        for kind, name in dependent:
            conn.execute(f'DROP {kind} "{name}"')
        for column in ('display_identity', 'display_order'):
            conn.execute(f'ALTER TABLE messages DROP COLUMN {column}')
    with SessionDB(db_path=path, read_only=True) as db:
        yield db, [(copied, 'old'), (newest, 'new')]
        assert 'display_identity' not in {row[1] for row in db._conn.execute('PRAGMA table_info(messages)')}


def test_readonly_legacy_lineage_pages_use_computed_identity(legacy_lineage):
    db, expected = legacy_lineage
    rows = db.get_messages('tip', include_ancestors=True, include_compacted=True, limit=50)
    assert [(row['id'], row['content']) for row in rows] == expected
    latest = db.get_messages('tip', include_ancestors=True, include_compacted=True, latest=True, limit=1)
    assert [(row['id'], row['content']) for row in latest] == expected[-1:]


@pytest.mark.parametrize('size', [50, 100, 500])
@pytest.mark.parametrize('offset', [0, 100, 650])
@pytest.mark.parametrize('latest', [False, True])
def test_long_lineage_exact_pages(lineage, size, offset, latest):
    db, expected = lineage
    rows = db.get_messages('tip', include_ancestors=True, include_compacted=True,
                           limit=size, offset=offset, latest=latest)
    page = expected[::-1][offset:][:size][::-1] if latest else expected[offset:][:size]
    assert [(row['id'], row['content']) for row in rows] == page
    assert db.get_messages('sibling', include_ancestors=True)[0]['content'] == 'must-not-leak'


def _with_persistence(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    def run(_profile, fn, **_kw):
        with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
            return fn(store)
    return run


def test_rest_page_and_default_detail(lineage, monkeypatch, tmp_path):
    db, expected = lineage
    monkeypatch.setattr(sessions, '_with_db', _with_persistence(tmp_path))
    monkeypatch.setattr(sessions, '_history_profile_home', lambda profile: tmp_path)
    page = asyncio.run(sessions.get_session_messages('tip', limit=100, offset=100, order='latest',
                           include_compacted=True, inline_images=False, display_only=False))
    assert [(row['id'], row['content']) for row in page['messages']] == expected[-200:-100]
    detail = asyncio.run(sessions.get_session_detail('tip'))
    original = db.get_session('tip')
    # REST exposes a boolean, never the internal settle fence.
    original.update(profile='default', is_default_profile=True, thread_parent_id=None,
                    settle_after_run=bool(original['settle_after_run']))
    assert detail['settle_after_run'] is False
    assert {k: v for k, v in detail.items() if k in original} == original
    assert {'last_active', 'preview', 'unread', 'is_active'} <= detail.keys()


def test_compact_detail_omits_blobs_and_preserves_metadata(lineage, monkeypatch, tmp_path):
    db, _ = lineage
    db._conn.execute("UPDATE sessions SET system_prompt=?, model_config=?, tool_names=?, cwd=?, model=? WHERE id='tip'",
                     ('large prompt', '{"max_tokens":123}', '["terminal"]', '/fixture', 'fixture-model'))
    db._conn.commit()
    monkeypatch.setattr(sessions, '_with_db', _with_persistence(tmp_path))
    full = asyncio.run(sessions.get_session_detail('tip'))
    compact = asyncio.run(sessions.get_session_detail('tip', compact=True))
    omitted = {'system_prompt', 'model_config', 'tool_names', 'system_prompt_hash', 'git_metadata_generation'}
    assert omitted <= full.keys()
    assert compact == {k: v for k, v in full.items() if k not in omitted}
    assert compact['cwd'] == '/fixture'
    assert compact['model'] == 'fixture-model'
    assert compact['parent_session_id'] == 'middle'
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(sessions.manage_router)
    client = TestClient(app)
    assert client.get('/api/sessions/tip').content == client.get('/api/sessions/tip?compact=0').content
    assert client.get('/api/sessions/tip?compact=1').json() == compact


@pytest.mark.xfail(
    strict=True,
    reason="Pre-v1.0.0 fork two-phase lineage body projection (2fd8b9d52c/90d46f7405) was superseded by upstream v1.0.0 transcript_paging.py (HADESK-354)",
)
@pytest.mark.parametrize('rewound', [False, True])
def test_lineage_only_materializes_page_payloads(lineage, monkeypatch, rewound):
    from contextlib import contextmanager
    db, expected = lineage
    # Indexed rows can carry arbitrarily large tool arguments or presentation data.
    # Logical copies stay equivalent after payload enrichment and reindexing below.
    db._write_sql('UPDATE messages SET tool_calls=?, display_metadata=?',
                  (json.dumps([{'id': 'call', 'function': {'arguments': 'x' * 8192}}]),
                   json.dumps({'presentation': 'x' * 8192})))
    for sid in ('root', 'middle', 'tip'):
        assert db._ensure_display_order(sid)
    if rewound:
        removed = db.append_message('tip', 'user', 'rewound input', timestamp=3000)
        db._write_sql('UPDATE messages SET active=0, compacted=0 WHERE id=?', (removed,))
    payloads = []
    read_ctx = db._read_ctx
    @contextmanager
    def counted_read():
        with read_ctx() as conn:
            factory = conn.row_factory
            def count_payloads(cursor, row):
                columns = [col[0] for col in cursor.description]
                # A CASE-projected NULL is not a hydrated body. Count any real payload field,
                # including tool arguments and presentation metadata, not just named columns.
                if any(row[i] is not None for i, name in enumerate(columns)
                       if name in {'content', 'tool_calls', 'display_metadata'}):
                    payloads.append(1)
                return factory(cursor, row)
            conn.row_factory = count_payloads
            try:
                yield conn
            finally:
                conn.row_factory = factory
    monkeypatch.setattr(db, '_read_ctx', counted_read)
    rows = db.get_messages('tip', include_ancestors=True, include_compacted=True, latest=True, limit=100)
    assert [(m['id'], m['content']) for m in rows] == expected[-100:]
    assert len(payloads) == 100
