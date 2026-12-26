"""Query-plan and behavioral contracts for detached-result lineage deduplication.

``_LINEAGE_MATCH_SQL`` joins the recursive ``lineage`` CTE against ``messages``.
Without ``CROSS JOIN`` pinning ``lineage`` as the outer loop, SQLite's query
planner (including SQLite 3.53.1 once ``ANALYZE`` stats exist on a multi-session
store) flips the join order to a full-table ``SCAN m`` plus bloom filter /
automatic covering index on ``l``.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.errors import (
    CompressionSessionClosedError,
    SessionTurnLeaseLostError,
)
from persistence.sqlite.conversation._store.detached_results import (
    _DELEGATION_DELIVERY_MATCH,
    _LINEAGE_MATCH_SQL,
    append_completion_note,
    append_delegation_delivery,
)
from persistence.sqlite.conversation._store.sessions import create_session, end_session


def _seed_bulk_messages(
    path: Path,
    *,
    n_sessions: int,
    n_messages: int,
    analyze: bool,
) -> None:
    """Populate unrelated sessions/messages using the real StoreHolder schema."""
    holder = StoreHolder(path)
    try:
        def _seed(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                WITH RECURSIVE s(n) AS (
                    SELECT 0 UNION ALL SELECT n + 1 FROM s WHERE n < ?
                )
                INSERT INTO sessions(id, source, started_at)
                SELECT 'bulk-' || n, 'cli', n * 1.0 FROM s
                """,
                (n_sessions - 1,),
            )
            conn.execute(
                """
                WITH RECURSIVE m(n) AS (
                    SELECT 0 UNION ALL SELECT n + 1 FROM m WHERE n < ?
                )
                INSERT INTO messages(
                    session_id, role, content, timestamp, active, message_uid, display_order
                )
                SELECT
                    'bulk-' || (n % ?),
                    'user',
                    '',
                    n * 1.0,
                    1,
                    'bulk-uid-' || n,
                    n + 1
                FROM m
                """,
                (n_messages - 1, n_sessions),
            )
            if analyze:
                conn.execute("ANALYZE")

        holder._execute_write(_seed)
    finally:
        holder.close()


def _trace_lineage_queries(path: Path, monkeypatch: pytest.MonkeyPatch, action):
    """Run ``action(holder)`` and return ``(result, lineage_sql_statements)``."""
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with monkeypatch.context() as mp:
        mp.setattr(sqlite3, "connect", traced_connect)
        holder = StoreHolder(path)
        try:
            statements.clear()
            result = action(holder)
        finally:
            holder.close()
    lineage_queries = [
        sql
        for sql in statements
        if re.match(r"\s*WITH\s+RECURSIVE\s+lineage\b", sql, re.IGNORECASE)
        or re.match(r"\s*SELECT\s+m\.id\s+FROM\s+messages\s+m\b", sql, re.IGNORECASE)
    ]
    return result, lineage_queries


def _explain_plan(path: Path, sql: str) -> list[str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
    finally:
        conn.close()


def _assert_indexed_messages_lookup(plan: list[str]) -> None:
    assert any(re.match(r"^SEARCH m\b", step) for step in plan), plan
    assert not any(re.match(r"^SCAN m\b", step) for step in plan), plan


def _message_count(holder: StoreHolder, session_id: str) -> int:
    with holder._read_ctx() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return int(row[0])


@pytest.mark.parametrize("analyze", [False, True], ids=["no-stats", "analyzed"])
@pytest.mark.parametrize("kind", ["delegation_delivery", "completion_note"])
def test_detached_result_lookup_uses_indexed_search_not_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    analyze: bool,
) -> None:
    path = tmp_path / "state.db"
    _seed_bulk_messages(path, n_sessions=50, n_messages=1_000, analyze=analyze)

    holder = StoreHolder(path)
    try:
        create_session(holder, "lin-parent", "cli")
        end_session(holder, "lin-parent", "compression")
        create_session(holder, "lin-child", "cli", parent_session_id="lin-parent")
    finally:
        holder.close()

    if kind == "delegation_delivery":
        def _action(h: StoreHolder) -> int:
            return append_delegation_delivery(
                h,
                "lin-child",
                "delegation done",
                {"delegation_id": "del-plan-1"},
            )
    else:
        def _action(h: StoreHolder) -> int:
            return append_completion_note(
                h,
                "lin-child",
                "adm-plan-1",
                "job finished",
                "completion_note",
                {"job": "j1"},
            )

    msg_id, lineage_queries = _trace_lineage_queries(path, monkeypatch, _action)
    assert isinstance(msg_id, int) and msg_id > 0
    assert len(lineage_queries) >= 1, lineage_queries
    for sql in lineage_queries:
        _assert_indexed_messages_lookup(_explain_plan(path, sql))


def test_single_session_hit_miss_and_notice_discriminator(tmp_path: Path) -> None:
    holder = StoreHolder(tmp_path / "state.db")
    try:
        create_session(holder, "solo", "cli")

        first_deliv = append_delegation_delivery(
            holder,
            "solo",
            "initial payload",
            {"delegation_id": "d-1"},
        )
        assert (
            append_delegation_delivery(
                holder,
                "solo",
                "changed payload",
                {"delegation_id": "d-1"},
            )
            == first_deliv
        )
        assert (
            append_delegation_delivery(
                holder,
                "solo",
                "explicit empty notice",
                {"delegation_id": "d-1", "delivery_notice": ""},
            )
            == first_deliv
        )

        retry_deliv = append_delegation_delivery(
            holder,
            "solo",
            "retry notice",
            {"delegation_id": "d-1", "delivery_notice": "retry"},
        )
        assert retry_deliv != first_deliv
        assert (
            append_delegation_delivery(
                holder,
                "solo",
                "retry replay",
                {"delegation_id": "d-1", "delivery_notice": "retry"},
            )
            == retry_deliv
        )

        other_deliv = append_delegation_delivery(
            holder,
            "solo",
            "second delegation",
            {"delegation_id": "d-2"},
        )
        assert other_deliv not in {first_deliv, retry_deliv}

        first_note = append_completion_note(
            holder,
            "solo",
            "adm-1",
            "first note",
            "completion_note",
            {"job": "a"},
        )
        assert (
            append_completion_note(
                holder,
                "solo",
                "adm-1",
                "different text",
                "other_kind",
                {},
            )
            == first_note
        )
        second_note = append_completion_note(
            holder,
            "solo",
            "adm-2",
            "second note",
            "completion_note",
            {"job": "b"},
        )
        assert second_note != first_note
        assert _message_count(holder, "solo") == 5
    finally:
        holder.close()


def test_multi_hop_compression_lineage_and_non_compression_boundary(
    tmp_path: Path,
) -> None:
    holder = StoreHolder(tmp_path / "state.db")
    try:
        create_session(holder, "grand", "cli")
        grand_deliv = append_delegation_delivery(
            holder,
            "grand",
            "from grand",
            {"delegation_id": "d-chain"},
        )
        grand_note = append_completion_note(
            holder,
            "grand",
            "adm-chain",
            "note from grand",
            "completion_note",
            {},
        )

        # Open parent boundary: while grand is still open, parent does NOT see grand's rows.
        create_session(holder, "open-child", "cli", parent_session_id="grand")
        open_deliv = append_delegation_delivery(
            holder,
            "open-child",
            "own delivery",
            {"delegation_id": "d-chain"},
        )
        open_note = append_completion_note(
            holder,
            "open-child",
            "adm-chain",
            "own note",
            "completion_note",
            {},
        )
        assert open_deliv != grand_deliv
        assert open_note != grand_note

        # Multi-hop compression lineage: grand (compression) -> mid (compression) -> leaf.
        end_session(holder, "grand", "compression")
        create_session(holder, "mid", "cli", parent_session_id="grand")
        end_session(holder, "mid", "compression")
        create_session(holder, "leaf", "cli", parent_session_id="mid")

        assert (
            append_delegation_delivery(
                holder,
                "leaf",
                "replay on leaf",
                {"delegation_id": "d-chain"},
            )
            == grand_deliv
        )
        assert (
            append_completion_note(
                holder,
                "leaf",
                "adm-chain",
                "note replay on leaf",
                "completion_note",
                {},
            )
            == grand_note
        )
        assert _message_count(holder, "leaf") == 0

        # Miss on leaf inserts into leaf.
        leaf_new = append_delegation_delivery(
            holder,
            "leaf",
            "fresh on leaf",
            {"delegation_id": "d-leaf-only"},
        )
        assert leaf_new != grand_deliv
        assert _message_count(holder, "leaf") == 1

        # Non-compression ended parent ("idle") breaks ancestry back to grand.
        end_session(holder, "leaf", "idle")
        create_session(holder, "after-idle", "cli", parent_session_id="leaf")
        after_idle_deliv = append_delegation_delivery(
            holder,
            "after-idle",
            "after idle",
            {"delegation_id": "d-chain"},
        )
        after_idle_note = append_completion_note(
            holder,
            "after-idle",
            "adm-chain",
            "note after idle",
            "completion_note",
            {},
        )
        assert after_idle_deliv != grand_deliv
        assert after_idle_note != grand_note
        assert _message_count(holder, "after-idle") == 2
    finally:
        holder.close()


def test_hidden_and_inactive_rows_still_dedupe_across_lineage(tmp_path: Path) -> None:
    holder = StoreHolder(tmp_path / "state.db")
    try:
        create_session(holder, "parent", "cli")
        hidden_deliv = append_delegation_delivery(
            holder,
            "parent",
            "suppressed result",
            {"delegation_id": "d-hidden", "presentation_suppressed": True},
        )
        active_deliv = append_delegation_delivery(
            holder,
            "parent",
            "will be rewound",
            {"delegation_id": "d-inactive"},
        )
        inactive_note = append_completion_note(
            holder,
            "parent",
            "adm-inactive",
            "note to deactivate",
            "completion_note",
            {},
        )

        # Verify hidden row stored with display_kind = 'hidden' and mark rows inactive.
        def _deactivate(conn: sqlite3.Connection) -> str:
            kind = conn.execute(
                "SELECT display_kind FROM messages WHERE id = ?",
                (hidden_deliv,),
            ).fetchone()[0]
            conn.execute(
                "UPDATE messages SET active = 0 WHERE id IN (?, ?, ?)",
                (hidden_deliv, active_deliv, inactive_note),
            )
            return str(kind)

        assert holder._execute_write(_deactivate) == "hidden"

        # Same-session replay still hits hidden and inactive rows.
        assert (
            append_delegation_delivery(
                holder,
                "parent",
                "unsuppressed replay",
                {"delegation_id": "d-hidden"},
            )
            == hidden_deliv
        )
        assert (
            append_delegation_delivery(
                holder,
                "parent",
                "inactive replay",
                {"delegation_id": "d-inactive"},
            )
            == active_deliv
        )
        assert (
            append_completion_note(
                holder,
                "parent",
                "adm-inactive",
                "inactive note replay",
                "completion_note",
                {},
            )
            == inactive_note
        )
        assert _message_count(holder, "parent") == 3

        # Compression-child replay also finds hidden and inactive ancestor rows.
        end_session(holder, "parent", "compression")
        create_session(holder, "child", "cli", parent_session_id="parent")
        assert (
            append_delegation_delivery(
                holder,
                "child",
                "child replay hidden",
                {"delegation_id": "d-hidden"},
            )
            == hidden_deliv
        )
        assert (
            append_delegation_delivery(
                holder,
                "child",
                "child replay inactive",
                {"delegation_id": "d-inactive"},
            )
            == active_deliv
        )
        assert (
            append_completion_note(
                holder,
                "child",
                "adm-inactive",
                "child replay note",
                "completion_note",
                {},
            )
            == inactive_note
        )
        assert _message_count(holder, "child") == 0
    finally:
        holder.close()


def test_replay_after_compression_rotation_and_lease_guard_ordering(
    tmp_path: Path,
) -> None:
    holder = StoreHolder(tmp_path / "state.db")
    try:
        create_session(holder, "rot-parent", "cli")
        parent_deliv = append_delegation_delivery(
            holder,
            "rot-parent",
            "before rotate",
            {"delegation_id": "d-rot"},
        )
        parent_note = append_completion_note(
            holder,
            "rot-parent",
            "adm-rot",
            "note before rotate",
            "completion_note",
            {},
        )
        end_session(holder, "rot-parent", "compression")
        create_session(holder, "rot-child", "cli", parent_session_id="rot-parent")

        # Existence check precedes guard refusal: replaying on closed parent still returns hit.
        assert (
            append_delegation_delivery(
                holder,
                "rot-parent",
                "replay on closed",
                {"delegation_id": "d-rot"},
            )
            == parent_deliv
        )
        assert (
            append_completion_note(
                holder,
                "rot-parent",
                "adm-rot",
                "note replay on closed",
                "completion_note",
                {},
            )
            == parent_note
        )

        # A miss on the closed compression parent is refused.
        with pytest.raises(CompressionSessionClosedError):
            append_delegation_delivery(
                holder,
                "rot-parent",
                "new on closed",
                {"delegation_id": "d-new-closed"},
            )
        with pytest.raises(CompressionSessionClosedError):
            append_completion_note(
                holder,
                "rot-parent",
                "adm-new-closed",
                "new note on closed",
                "completion_note",
                {},
            )

        # Acquire a live turn lease on the conversation root (rot-parent -> rot-child).
        now = time.time()
        live_holder = f"pid:{os.getpid()}:turn"
        holder._execute_write(
            lambda conn: conn.execute(
                "INSERT INTO session_turn_leases(conversation_id, holder, acquired_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                ("rot-parent", live_holder, now, now + 300.0),
            )
        )

        # Existing lineage hits still succeed under an active turn lease.
        assert (
            append_delegation_delivery(
                holder,
                "rot-child",
                "replay under lease",
                {"delegation_id": "d-rot"},
            )
            == parent_deliv
        )
        assert (
            append_completion_note(
                holder,
                "rot-child",
                "adm-rot",
                "note replay under lease",
                "completion_note",
                {},
            )
            == parent_note
        )

        # New inserts under an active turn lease are refused.
        with pytest.raises(SessionTurnLeaseLostError):
            append_delegation_delivery(
                holder,
                "rot-child",
                "new under lease",
                {"delegation_id": "d-new-lease"},
            )
        with pytest.raises(SessionTurnLeaseLostError):
            append_completion_note(
                holder,
                "rot-child",
                "adm-new-lease",
                "new note under lease",
                "completion_note",
                {},
            )
        assert _message_count(holder, "rot-child") == 0
    finally:
        holder.close()


def test_large_table_seeded_lookup_plan_and_latency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With 50k unrelated messages + ANALYZE, both matchers stay indexed and fast."""
    path = tmp_path / "state.db"
    _seed_bulk_messages(path, n_sessions=500, n_messages=50_000, analyze=True)

    holder = StoreHolder(path)
    try:
        create_session(holder, "big-anc", "cli")
        anc_deliv = append_delegation_delivery(
            holder,
            "big-anc",
            "ancestor delivery",
            {"delegation_id": "d-big-hit"},
        )
        anc_note = append_completion_note(
            holder,
            "big-anc",
            "adm-big-hit",
            "ancestor note",
            "completion_note",
            {},
        )
        end_session(holder, "big-anc", "compression")
        create_session(holder, "big-leaf", "cli", parent_session_id="big-anc")
    finally:
        holder.close()

    # Verify the actual traced SQL for both matchers on the 50k-row analyzed DB.
    hit_deliv, deliv_sqls = _trace_lineage_queries(
        path,
        monkeypatch,
        lambda h: append_delegation_delivery(
            h, "big-leaf", "replay", {"delegation_id": "d-big-hit"}
        ),
    )
    assert hit_deliv == anc_deliv
    assert len(deliv_sqls) >= 1
    for sql in deliv_sqls:
        _assert_indexed_messages_lookup(_explain_plan(path, sql))

    hit_note, note_sqls = _trace_lineage_queries(
        path,
        monkeypatch,
        lambda h: append_completion_note(
            h, "big-leaf", "adm-big-hit", "replay", "completion_note", {}
        ),
    )
    assert hit_note == anc_note
    assert len(note_sqls) >= 1
    for sql in note_sqls:
        _assert_indexed_messages_lookup(_explain_plan(path, sql))

    # Sanity-check wall-clock lookup latency (bound >= 2s per tests/AGENTS.md; expected < 100 ms).
    deliv_probe_sql = _LINEAGE_MATCH_SQL + _DELEGATION_DELIVERY_MATCH + " LIMIT 1"
    note_probe_sql = (
        _LINEAGE_MATCH_SQL
        + "json_extract(m.display_metadata, '$.completion_admission') = ? LIMIT 1"
    )
    holder = StoreHolder(path)
    try:
        start = time.monotonic()
        for _ in range(5):
            assert (
                append_delegation_delivery(
                    holder, "big-leaf", "replay", {"delegation_id": "d-big-hit"}
                )
                == anc_deliv
            )
            assert (
                append_completion_note(
                    holder, "big-leaf", "adm-big-hit", "replay", "completion_note", {}
                )
                == anc_note
            )
            with holder._read_ctx() as conn:
                assert conn.execute(deliv_probe_sql, ("big-leaf", "d-big-miss", "")).fetchone() is None
                assert conn.execute(note_probe_sql, ("big-leaf", "adm-big-miss")).fetchone() is None
        elapsed = time.monotonic() - start
        assert elapsed < 2.0, f"20 detached-result lookups took {elapsed:.3f}s on 50k-row table"

        # Functional miss+insert on the large table still succeeds cleanly.
        fresh_d = append_delegation_delivery(
            holder, "big-leaf", "fresh", {"delegation_id": "d-big-fresh"}
        )
        fresh_n = append_completion_note(
            holder, "big-leaf", "adm-big-fresh", "fresh note", "completion_note", {}
        )
        assert fresh_d != anc_deliv and fresh_n != anc_note
    finally:
        holder.close()
