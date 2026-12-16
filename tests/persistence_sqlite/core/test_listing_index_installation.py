"""Writable opens install partial indexes. Offline maintenance can prebuild the pin index."""
import sqlite3

import pytest

from tests.persistence_sqlite.core._fork_store import SessionDB

PINNED = 'idx_sessions_listing_pinned'
INDEXES = {
    PINNED,
    'idx_work_launches_thread_child',
    'idx_sessions_visible_msg1_source',
    'idx_sessions_delegate_from',
}


def index_names(path):
    with sqlite3.connect(path) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


@pytest.mark.parametrize('reopen', [False, True])
def test_writable_open_installs_partial_listing_indexes(tmp_path, reopen):
    path = tmp_path / 'state.db'
    with SessionDB(db_path=path) as db:
        db.create_session('chat', 'mobile')
        db.append_message('chat', 'user', 'hello')
    if reopen:
        with SessionDB(db_path=path) as db:
            db.append_message('chat', 'assistant', 'world')
    with SessionDB(db_path=path, read_only=True) as db:
        assert db.list_sessions_rich()[0]['preview'] == 'hello'
    names = index_names(path)
    assert INDEXES <= names
    assert 'idx_sessions_listing_scope' not in names


def remove_pin_index(path):
    # Simulate a drained store from before writable opens installed the pin index.
    with sqlite3.connect(path) as conn:
        conn.execute('DROP INDEX idx_sessions_listing_pinned')


def test_offline_install_is_idempotent_and_preserves_fallback_rows(tmp_path):
    from hermes_state_listing_indexes import install_listing_indexes

    path = tmp_path / 'state.db'
    with SessionDB(db_path=path) as db:
        db.create_session('chat', 'mobile')
        db.append_message('chat', 'user', 'hello')
        db.set_session_pinned('chat', True)
    remove_pin_index(path)
    with SessionDB(db_path=path, read_only=True) as db:
        before = db.list_sessions_rich(limit=0, include_pinned=True)
    assert [row['id'] for row in before] == ['chat']
    names = index_names(path)
    assert PINNED not in names
    install_listing_indexes(tmp_path)
    assert index_names(path) == names | {PINNED}
    install_listing_indexes(tmp_path)
    with SessionDB(db_path=path, read_only=True) as db:
        assert db.list_sessions_rich(limit=0, include_pinned=True) == before
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA quick_check').fetchall() == [('ok',)]


def test_offline_install_refuses_owned_profile_before_opening_database(tmp_path):
    from gateway.runtime_ownership import OwnershipConflict, ProfileOwnership
    from hermes_state_listing_indexes import install_listing_indexes

    owner = ProfileOwnership()
    owner.reserve([tmp_path])
    try:
        with pytest.raises(OwnershipConflict):
            install_listing_indexes(tmp_path)
        assert not (tmp_path / 'state.db').exists()
    finally:
        owner.release(tmp_path)


def test_offline_install_refuses_writer_and_rolls_back_partial_ddl(tmp_path, monkeypatch):
    import hermes_state_listing_indexes as indexes

    path = tmp_path / 'state.db'
    with SessionDB(db_path=path):
        pass
    remove_pin_index(path)
    before = index_names(path)
    with sqlite3.connect(path) as writer:
        writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            indexes.install_listing_indexes(tmp_path)
    assert index_names(path) == before
    monkeypatch.setattr(indexes, 'LISTING_INDEX_SQL', (*indexes.LISTING_INDEX_SQL, 'CREATE INDEX bad ON missing_table(x)'))
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        indexes.install_listing_indexes(tmp_path)
    assert index_names(path) == before


def test_offline_install_does_not_create_missing_store(tmp_path):
    from hermes_state_listing_indexes import install_listing_indexes

    with pytest.raises(sqlite3.OperationalError, match='unable to open'):
        install_listing_indexes(tmp_path)
    assert not (tmp_path / 'state.db').exists()


def test_offline_install_refuses_unknown_same_name_index_without_rebuilding(tmp_path):
    from hermes_state_listing_indexes import install_listing_indexes

    path = tmp_path / 'state.db'
    with SessionDB(db_path=path):
        pass
    with sqlite3.connect(path) as conn:
        conn.execute('DROP INDEX idx_sessions_listing_pinned')
        conn.execute('CREATE INDEX idx_sessions_listing_pinned ON sessions(id)')
    with pytest.raises(ValueError, match='Unexpected definition'):
        install_listing_indexes(tmp_path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA index_info('idx_sessions_listing_pinned')").fetchall() == [(0, 0, 'id')]
