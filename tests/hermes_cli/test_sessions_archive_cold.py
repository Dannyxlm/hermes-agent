"""Tests for reasoning deduplication, state_meta TTL pruning, and cold-archive compaction."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

import subprocess
import sys
from hermes_cli.sessions_archive_cold import export_and_compact_cold_archive, main as cold_main
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.messages import (
    append_message, get_messages, get_messages_as_conversation, set_latest_matching_message_display_kind,
)
from persistence.sqlite.conversation._store.sessions import create_session, end_session, set_session_archived
from persistence.sqlite.conversation._store.terminal import RESULT_PREFIX
from persistence.sqlite.housekeeping._retirement import prune_expired_state_meta


def test_reasoning_dedup_round_trip_and_sentinel(tmp_path):
    db = StoreHolder(db_path=tmp_path / "state.db")
    try:
        create_session(db, "s1", source="cli")
        # 1. Identical non-empty reasoning & reasoning_content -> deduplicated on disk, restored on read
        m1 = append_message(
            db, "s1", "assistant", content="answer 1",
            reasoning="deep thought " * 20,
            reasoning_content="deep thought " * 20,
        )
        # 2. Only reasoning (reasoning_content=None) -> NOT reconstructed as reasoning_content
        m2 = append_message(
            db, "s1", "assistant", content="answer 2",
            reasoning="only reasoning",
            reasoning_content=None,
        )
        # 3. DeepSeek/Kimi empty-string sentinel (reasoning_content == "") -> preserved verbatim
        m3 = append_message(
            db, "s1", "assistant", content="answer 3",
            reasoning=None,
            reasoning_content="",
        )
        # 4. Different reasoning vs reasoning_content -> both preserved verbatim
        m4 = append_message(
            db, "s1", "assistant", content="answer 4",
            reasoning="r-a",
            reasoning_content="rc-b",
        )

        raw = {
            r["id"]: dict(r)
            for r in db._conn.execute(
                "SELECT id, reasoning, reasoning_content, display_metadata FROM messages WHERE id IN (?,?,?,?)",
                (m1, m2, m3, m4),
            ).fetchall()
        }
        assert raw[m1]["reasoning"] is None
        assert raw[m1]["reasoning_content"] == "deep thought " * 20
        assert json.loads(raw[m1]["display_metadata"]) == {"_r_dedup": 1}
        assert raw[m2]["reasoning"] == "only reasoning" and raw[m2]["reasoning_content"] is None
        assert raw[m3]["reasoning"] is None and raw[m3]["reasoning_content"] == ""
        assert raw[m4]["reasoning"] == "r-a" and raw[m4]["reasoning_content"] == "rc-b"

        msgs = get_messages(db, "s1")
        assert msgs[0]["reasoning"] == "deep thought " * 20
        assert msgs[0]["reasoning_content"] == "deep thought " * 20
        assert msgs[0]["display_metadata"] is None
        assert msgs[1]["reasoning"] == "only reasoning"
        assert msgs[1]["reasoning_content"] is None
        assert msgs[2]["reasoning_content"] == ""
        assert msgs[3]["reasoning"] == "r-a" and msgs[3]["reasoning_content"] == "rc-b"

        conv = get_messages_as_conversation(db, "s1")
        assert conv[0]["reasoning"] == "deep thought " * 20
        assert conv[0]["reasoning_content"] == "deep thought " * 20
        assert "display_metadata" not in conv[0]
        assert conv[1]["reasoning"] == "only reasoning"
        assert "reasoning_content" not in conv[1]
        assert conv[2]["reasoning_content"] == ""
        assert conv[3]["reasoning"] == "r-a" and conv[3]["reasoning_content"] == "rc-b"
    finally:
        db.close()


def test_state_meta_ttl_pruning(tmp_path):
    db = StoreHolder(db_path=tmp_path / "state.db")
    try:
        now = time.time()
        old_ts = now - 10 * 86400
        create_session(db, "cron-old", source="cron")
        end_session(db, "cron-old", "done")
        set_session_archived(db, "cron-old", True)
        db._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = 'cron-old'", (old_ts,))

        create_session(db, "tui-arch", source="tui")
        end_session(db, "tui-arch", "done")
        set_session_archived(db, "tui-arch", True)
        db._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = 'tui-arch'", (old_ts,))

        create_session(db, "live-chat", source="cli")

        # Admission rows
        db._conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
            "lineage_json, payload_json, payload_digest, intent, status, outcome) "
            "VALUES ('adm-old', 'r1', 'p1', 'cron-old', '[]', '{}', 'd1', 'queue', 'terminal', 'completed'), "
            "('adm-fresh', 'r2', 'p1', 'live-chat', '[]', '{}', 'd2', 'queue', 'terminal', 'completed')"
        )
        db._conn.executemany(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            [
                (RESULT_PREFIX + "adm-orphan", json.dumps({"result": {"final_response": "x"}})),
                (RESULT_PREFIX + "adm-old", json.dumps({"_settled_at": old_ts, "result": {"final_response": "old"}})),
                (RESULT_PREFIX + "adm-fresh", json.dumps({"_settled_at": now, "result": {"final_response": "fresh"}})),
                (POLICY_PREFIX + "missing-owner", json.dumps({"session_id": "missing-owner", "entry": {"session_id": "missing-owner"}})),
                (POLICY_PREFIX + "cron-old", json.dumps({"session_id": "cron-old", "entry": {"session_id": "cron-old"}})),
                (POLICY_PREFIX + "tui-arch", json.dumps({"session_id": "tui-arch", "entry": {"session_id": "tui-arch"}})),
                (POLICY_PREFIX + "live-chat", json.dumps({"session_id": "live-chat", "entry": {"session_id": "live-chat"}})),
            ],
        )
        db._conn.commit()

        stats = prune_expired_state_meta(db._conn, older_than=7 * 86400)
        db._conn.commit()
        assert stats["admission_results_deleted"] == 2
        assert stats["local_policies_deleted"] == 2

        remaining = {r[0] for r in db._conn.execute("SELECT key FROM state_meta").fetchall()}
        assert RESULT_PREFIX + "adm-fresh" in remaining
        assert RESULT_PREFIX + "adm-orphan" not in remaining
        assert RESULT_PREFIX + "adm-old" not in remaining
        assert POLICY_PREFIX + "tui-arch" in remaining
        assert POLICY_PREFIX + "live-chat" in remaining
        assert POLICY_PREFIX + "missing-owner" not in remaining
        assert POLICY_PREFIX + "cron-old" not in remaining
    finally:
        db.close()


def test_cold_archive_export_and_compaction_zero_data_loss(tmp_path):
    db_path = tmp_path / "state.db"
    db = StoreHolder(db_path=db_path)
    try:
        old_ts = time.time() - 10 * 86400
        create_session(db, "cron-1", source="cron")
        append_message(db, "cron-1", "user", "cron prompt")
        append_message(db, "cron-1", "assistant", "cron reply")
        end_session(db, "cron-1", "done")
        set_session_archived(db, "cron-1", True)
        db._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = 'cron-1'", (old_ts,))

        create_session(db, "sub-1", source="subagent")
        append_message(db, "sub-1", "assistant", "sub reply")
        end_session(db, "sub-1", "done")
        set_session_archived(db, "sub-1", True)
        db._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = 'sub-1'", (old_ts,))

        # Active cron (archived=0) MUST be retained
        create_session(db, "cron-active", source="cron")
        append_message(db, "cron-active", "user", "active cron")

        # Retained active user chat with legacy duplicated reasoning & DeepSeek sentinel
        create_session(db, "user-1", source="cli")
        m_dup = append_message(db, "user-1", "assistant", "u reply", reasoning="legacy-same", reasoning_content="legacy-same")
        m_sent = append_message(db, "user-1", "assistant", "u sentinel", reasoning=None, reasoning_content="")
        # Simulate pre-dedup legacy row
        db._conn.execute(
            "UPDATE messages SET reasoning = 'legacy-same', reasoning_content = 'legacy-same', display_metadata = NULL WHERE id = ?",
            (m_dup,),
        )

        # conversation_generations MUST NEVER be deleted
        db._conn.execute(
            "INSERT INTO conversation_generations(source, session_key, generation) VALUES ('cli', 'k1', 7)"
        )
        # Orphaned admission result
        db._conn.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            (RESULT_PREFIX + "orphan-1", json.dumps({"result": {"final_response": "gone"}})),
        )
        db._conn.commit()
    finally:
        db.close()

    # Must refuse without --offline
    with pytest.raises(RuntimeError, match="--offline"):
        export_and_compact_cold_archive(db_path, archive_out=tmp_path / "cold.sqlite3")

    dry = export_and_compact_cold_archive(db_path, dry_run=True)
    assert dry["exportable_sessions"] == 2
    assert dry["exportable_messages"] == 3

    archive_out = tmp_path / "archive" / "cold.sqlite3"
    backup_out = tmp_path / "archive" / "backup.sqlite3"
    res = export_and_compact_cold_archive(
        db_path,
        archive_out=archive_out,
        backup_out=backup_out,
        offline=True,
    )
    assert res["deleted_sessions"] == 2
    assert res["deleted_messages"] == 3
    assert res["deduped_reasoning_rows"] == 1
    assert res["conversation_generations_retained"] == 1
    assert res["unarchived_sessions_retained"] == 2
    assert res["ttl_pruned"]["admission_results_deleted"] >= 1
    assert archive_out.exists() and backup_out.exists()
    assert (archive_out.stat().st_mode & 0o777) == 0o400

    # Verify cold archive contents & integrity
    arch_conn = sqlite3.connect(str(archive_out))
    try:
        assert arch_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert {r[0] for r in arch_conn.execute("SELECT id FROM sessions").fetchall()} == {"cron-1", "sub-1"}
        assert arch_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
    finally:
        arch_conn.close()

    # Reopen live DB with StoreHolder and verify sentinel + dedup + conversation_generations
    reopened = StoreHolder(db_path=db_path)
    try:
        assert reopened._conn.execute("SELECT generation FROM conversation_generations WHERE session_key = 'k1'").fetchone()[0] == 7
        msgs = get_messages(reopened, "user-1")
        assert msgs[0]["reasoning"] == "legacy-same" and msgs[0]["reasoning_content"] == "legacy-same"
        assert msgs[1]["reasoning_content"] == ""
        assert reopened._conn.execute("SELECT COUNT(*) FROM sessions WHERE id IN ('cron-1', 'sub-1')").fetchone()[0] == 0
        assert reopened._conn.execute("SELECT COUNT(*) FROM sessions WHERE id = 'cron-active'").fetchone()[0] == 1
    finally:
        reopened.close()


def test_set_latest_matching_display_kind_preserves_reasoning_dedup(tmp_path):
    db = StoreHolder(db_path=tmp_path / "state.db")
    try:
        create_session(db, "s1", source="cli")
        append_message(
            db, "s1", "assistant", content="final answer",
            reasoning="shared thought", reasoning_content="shared thought",
        )
        assert set_latest_matching_message_display_kind(
            db, "s1", role="assistant", content="final answer",
            display_kind="final", display_metadata={"producer": "cron"},
        ) is True
        msgs = get_messages(db, "s1")
        assert msgs[0]["display_kind"] == "final"
        assert msgs[0]["display_metadata"] == {"producer": "cron"}
        assert msgs[0]["reasoning"] == "shared thought"
        assert msgs[0]["reasoning_content"] == "shared thought"
    finally:
        db.close()


def test_cold_archive_refuses_active_holder_and_accepts_allow_offline(tmp_path):
    db_path = tmp_path / "state.db"
    db = StoreHolder(db_path=db_path)
    try:
        create_session(db, "cron-1", source="cron")
        end_session(db, "cron-1", "done")
        set_session_archived(db, "cron-1", True)
    finally:
        db.close()

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1]); c.execute('SELECT COUNT(*) FROM sessions').fetchone(); print('READY', flush=True); time.sleep(30)", str(db_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "READY"
        with pytest.raises(RuntimeError, match="active process|exclusive lock"):
            export_and_compact_cold_archive(
                db_path, archive_out=tmp_path / "cold1.sqlite3", offline=True, skip_backup=True,
            )
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    archive_out = tmp_path / "cold2.sqlite3"
    rc = cold_main(["--db", str(db_path), "--archive-out", str(archive_out), "--allow-offline", "--skip-backup"])
    assert rc == 0
    assert archive_out.exists()


def test_cold_archive_include_other_older_than_days_and_system_prompts(tmp_path):
    db_path = tmp_path / "state.db"
    db = StoreHolder(db_path=db_path)
    now = time.time()
    try:
        db._conn.executemany(
            "INSERT INTO system_prompts(hash, prompt) VALUES (?, ?)",
            [
                ("h-live", "live prompt"),
                ("h-old", "old prompt"),
                ("h-orphan", "orphan prompt"),
            ],
        )
        create_session(db, "tg-ancestor", source="telegram")
        append_message(db, "tg-ancestor", "user", "ancestor msg")
        end_session(db, "tg-ancestor", "done")
        set_session_archived(db, "tg-ancestor", True)
        db._conn.execute(
            "UPDATE sessions SET started_at = ?, ended_at = ?, system_prompt_hash = ? WHERE id = ?",
            (now - 40 * 86400, now - 30 * 86400, "h-old", "tg-ancestor"),
        )

        create_session(db, "tg-ancestor-kept", source="telegram")
        append_message(db, "tg-ancestor-kept", "user", "must stay for recent child")
        end_session(db, "tg-ancestor-kept", "done")
        set_session_archived(db, "tg-ancestor-kept", True)
        db._conn.execute(
            "UPDATE sessions SET started_at = ?, ended_at = ? WHERE id = ?",
            (now - 40 * 86400, now - 30 * 86400, "tg-ancestor-kept"),
        )

        create_session(db, "tg-recent-child", source="telegram", parent_session_id="tg-ancestor-kept")
        append_message(db, "tg-recent-child", "user", "recent archived msg")
        end_session(db, "tg-recent-child", "done")
        set_session_archived(db, "tg-recent-child", True)
        db._conn.execute(
            "UPDATE sessions SET started_at = ?, ended_at = ?, parent_session_id = ?, system_prompt_hash = ? WHERE id = ?",
            (now - 3 * 86400, now - 2 * 86400, "tg-ancestor-kept", "h-live", "tg-recent-child"),
        )

        create_session(db, "cli-unarch-old", source="cli")
        append_message(db, "cli-unarch-old", "user", "unarchived old")
        db._conn.execute(
            "UPDATE sessions SET started_at = ?, system_prompt_hash = ? WHERE id = ?",
            (now - 60 * 86400, "h-live", "cli-unarch-old"),
        )

        create_session(db, "cron-recent", source="cron")
        append_message(db, "cron-recent", "user", "cron recent")
        end_session(db, "cron-recent", "done")
        set_session_archived(db, "cron-recent", True)
        db._conn.commit()
    finally:
        db.close()

    dry_default = export_and_compact_cold_archive(db_path, dry_run=True)
    assert dry_default["exportable_sessions"] == 1

    archive_out = tmp_path / "cold-14d.sqlite3"
    rc = cold_main([
        "--db", str(db_path),
        "--archive-out", str(archive_out),
        "--include-other-older-than-days", "14",
        "--offline",
        "--skip-backup",
    ])
    assert rc == 0

    arch = sqlite3.connect(str(archive_out))
    try:
        assert {r[0] for r in arch.execute("SELECT id FROM sessions").fetchall()} == {"cron-recent", "tg-ancestor"}
        assert {r[0] for r in arch.execute("SELECT hash FROM system_prompts").fetchall()} == {"h-old"}
    finally:
        arch.close()

    live = sqlite3.connect(str(db_path))
    try:
        assert {r[0] for r in live.execute("SELECT id FROM sessions").fetchall()} == {
            "tg-recent-child", "tg-ancestor-kept", "cli-unarch-old",
        }
        assert {r[0] for r in live.execute("SELECT hash FROM system_prompts").fetchall()} == {"h-live"}
    finally:
        live.close()
