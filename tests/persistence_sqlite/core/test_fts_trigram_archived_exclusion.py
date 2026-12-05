"""Archived sessions stay out of the trigram FTS index (v34) with transition triggers + LIKE fallback."""

from __future__ import annotations

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import SCHEMA_VERSION
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session, set_session_archived


@pytest.fixture
def db(tmp_path):
    holder = StoreHolder(db_path=tmp_path / "state.db")
    if not holder._trigram_available:
        holder.close()
        pytest.skip("trigram tokenizer unavailable in this SQLite build")
    yield holder
    holder.close()


def _trigram_rowids(db: StoreHolder) -> set[int]:
    return {
        row[0]
        for row in db._conn.execute("SELECT id FROM messages_fts_trigram_docsize").fetchall()
    }


def _check_trigram_integrity(db: StoreHolder) -> None:
    db._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('integrity-check')")


def test_archived_transition_syncs_trigram_and_falls_back_to_like(db: StoreHolder):
    create_session(db, "chat-live", source="cli")
    create_session(db, "chat-arch", source="telegram")
    create_session(db, "cron-arch", source="cron")

    live_id = append_message(db, "chat-live", role="user", content="实时会话检索内容 active-word")
    arch_id = append_message(db, "chat-arch", role="user", content="归档状态测试文本 修改youer服务端")
    cron_id = append_message(db, "cron-arch", role="user", content="归档状态测试文本 cron-word")

    assert _trigram_rowids(db) == {live_id, arch_id}
    _check_trigram_integrity(db)

    # Archive 0 -> 1 removes chat-arch rows from messages_fts_trigram and preserves integrity.
    set_session_archived(db, "chat-arch", True)
    assert _trigram_rowids(db) == {live_id}
    _check_trigram_integrity(db)

    # Cron remains archived & excluded even if unarchived=False test is checked, and archive 0->1 on cron is no-op.
    set_session_archived(db, "cron-arch", True)
    assert _trigram_rowids(db) == {live_id}
    _check_trigram_integrity(db)

    # CJK >= 3 chars still finds archived non-excluded session via LIKE fallback, without leaking cron.
    hits = search_messages(db, "归档状态测试")
    assert [h["session_id"] for h in hits] == ["chat-arch"]
    assert [h["id"] for h in hits] == [arch_id]

    # Mixed Latin-inside-CJK fallback ("youer") also reaches archived non-excluded session.
    mixed_hits = search_messages(db, "youer")
    assert [h["session_id"] for h in mixed_hits] == ["chat-arch"]

    # Explicit source_filter=["cron"] still reaches cron via LIKE.
    cron_hits = search_messages(db, "归档状态测试", source_filter=["cron"])
    assert [h["id"] for h in cron_hits] == [cron_id]

    # Unarchive 1 -> 0 re-inserts chat-arch rows into messages_fts_trigram and preserves integrity.
    set_session_archived(db, "chat-arch", False)
    assert _trigram_rowids(db) == {live_id, arch_id}
    _check_trigram_integrity(db)

    # Unarchive 1 -> 0 on cron keeps cron excluded from trigram.
    set_session_archived(db, "cron-arch", False)
    assert _trigram_rowids(db) == {live_id, arch_id}
    _check_trigram_integrity(db)


def test_v33_upgrade_purges_archived_rows_and_installs_triggers(tmp_path):
    db_path = tmp_path / "state.db"
    old = StoreHolder(db_path=db_path)
    if not old._trigram_available:
        old.close()
        pytest.skip("trigram tokenizer unavailable in this SQLite build")

    # Simulate v33 view/triggers without archived exclusion or sessions triggers.
    old._conn.executescript(
        """
        DROP TRIGGER IF EXISTS sessions_fts_trigram_archive;
        DROP TRIGGER IF EXISTS sessions_fts_trigram_unarchive;
        DROP TRIGGER IF EXISTS messages_fts_trigram_insert;
        DROP TRIGGER IF EXISTS messages_fts_trigram_delete;
        DROP TRIGGER IF EXISTS messages_fts_trigram_update;
        DROP VIEW IF EXISTS messages_fts_trigram_src;
        CREATE VIEW messages_fts_trigram_src AS
            SELECT m.id, m.role, m.content, m.tool_name
            FROM messages AS m JOIN sessions AS s ON s.id = m.session_id
            WHERE m.role <> 'tool' AND s.source NOT IN ('cron', 'subagent');
        CREATE TRIGGER messages_fts_trigram_insert AFTER INSERT ON messages
        WHEN new.role <> 'tool'
           AND EXISTS (SELECT 1 FROM sessions WHERE id = new.session_id AND source NOT IN ('cron', 'subagent'))
        BEGIN
            INSERT INTO messages_fts_trigram(rowid, content, tool_name)
            VALUES (new.id, new.content, new.tool_name);
        END;
        """
    )
    create_session(old, "live-s", source="cli")
    create_session(old, "arch-s", source="cli")
    live_mid = append_message(old, "live-s", role="user", content="活跃消息内容")
    arch_mid = append_message(old, "arch-s", role="user", content="旧版已归档消息")
    old._conn.execute("UPDATE sessions SET archived = 1 WHERE id = 'arch-s'")
    old._conn.execute("UPDATE schema_version SET version = 33")
    old._conn.commit()
    assert _trigram_rowids(old) == {live_mid, arch_mid}
    old.close()

    migrated = StoreHolder(db_path=db_path)
    try:
        assert migrated._conn.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION
        assert _trigram_rowids(migrated) == {live_mid}
        _check_trigram_integrity(migrated)
        trigs = {
            r[0]
            for r in migrated._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'sessions_fts_trigram_%'"
            ).fetchall()
        }
        assert trigs == {"sessions_fts_trigram_archive", "sessions_fts_trigram_unarchive"}
    finally:
        migrated.close()


def test_archived_latin_trigram_top_up_and_operator_only_guard(db: StoreHolder):
    create_session(db, "chat-live", source="cli")
    create_session(db, "chat-arch", source="telegram")
    live_id = append_message(db, "chat-live", role="user", content="修改youer服务端 live")
    arch_id = append_message(db, "chat-arch", role="user", content="修改youer服务端 archived")
    set_session_archived(db, "chat-arch", True)

    hits = search_messages(db, "youer", limit=10)
    assert {h["id"] for h in hits} == {live_id, arch_id}
    assert search_messages(db, "OR") == []
