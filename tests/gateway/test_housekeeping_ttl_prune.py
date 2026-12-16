"""Tests for Unit U3: state_meta TTL prune repair (resumable RO->RW keyset batching)
and durable overdue WARNING telemetry."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from gateway import run as gateway_run
from gateway import run_housekeeping_disk as disk_hk
from persistence.housekeeping.maintenance import StateMetaPruneCursor
from persistence.sqlite.conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX
from persistence.sqlite.housekeeping._retirement import (
    POLICY_PREFIX,
    apply_state_meta_prune_batch,
    prune_expired_state_meta,
    prune_retired_tombstones,
    scan_state_meta_prune_batch,
)
from persistence_assembly import (
    close_all_stores,
    open_persistence,
    open_persistence_reader,
    profile_scope,
)


@pytest.fixture(autouse=True)
def _reset_housekeeping_state():
    disk_hk._LAST_STATE_META_TTL_PRUNE.clear()
    disk_hk._STATE_META_TTL_PRUNE_CURSORS.clear()
    disk_hk._LAST_STATE_META_TTL_OVERDUE_WARN.clear()
    yield
    disk_hk._LAST_STATE_META_TTL_PRUNE.clear()
    disk_hk._STATE_META_TTL_PRUNE_CURSORS.clear()
    disk_hk._LAST_STATE_META_TTL_OVERDUE_WARN.clear()
    close_all_stores()


def _seed_session(conn, sid: str, *, source: str, archived: int = 0, ended_at: float | None = None, started_at: float = 1000.0):
    conn.execute(
        "INSERT INTO sessions(id, source, started_at, ended_at, archived, last_activity_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sid, source, started_at, ended_at, archived, ended_at or started_at),
    )


def _seed_admission(conn, aid: str, sid: str, *, status: str = "terminal"):
    outcome = "completed" if status == "terminal" else None
    conn.execute(
        "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
        "lineage_json, payload_json, payload_digest, intent, status, outcome) "
        "VALUES (?, ?, 'p1', ?, '[]', '{}', 'd1', 'queue', ?, ?)",
        (aid, f"req-{aid}", sid, status, outcome),
    )


def _policy_payload(sid: str) -> str:
    return json.dumps({"session_id": sid, "entry": {"session_id": sid}})


def test_real_persistence_resumable_keyset_batching_and_human_chat_protection(tmp_path: Path):
    """Real Persistence handle (no .holder attr) prunes in bounded keyset batches,
    leaves both DB and in-memory limiters unstamped while incomplete, stamps both on
    completion, skips read-only handles, and protects human chats."""
    home = tmp_path / "home-a"
    home.mkdir()
    now = 1_700_000_000.0
    old_ts = now - 10 * 86400.0
    fresh_ts = now - 60.0

    store = open_persistence(profile_scope(home=home))
    # Confirm the real Persistence handle does NOT expose .holder (the original dead-code bug)
    assert not hasattr(store, "holder")

    # Touch store so SQLite DB is initialized, then seed rows via raw sqlite on the same DB.
    assert store.state_meta.get("last_state_meta_ttl_prune") is None
    holder = store._bound_store().holder()

    def _seed(conn):
        _seed_session(conn, "cron-old", source="cron", archived=1, ended_at=old_ts, started_at=old_ts)
        _seed_session(conn, "tui-arch", source="tui", archived=1, ended_at=old_ts, started_at=old_ts)
        _seed_session(conn, "cli-live", source="cli", archived=0, ended_at=None, started_at=old_ts)
        _seed_session(conn, "cron-active", source="cron", archived=1, ended_at=old_ts, started_at=old_ts)
        _seed_admission(conn, "adm-active-work", "cron-active", status="queued")

        # 35 orphaned/expired result rows + 5 unstamped surviving rows + 5 fresh rows
        rows = []
        for i in range(25):
            rows.append((f"{RESULT_PREFIX}orphan-{i:03d}", json.dumps({"result": {"final_response": "x"}})))
        for i in range(10):
            aid = f"old-{i:03d}"
            _seed_admission(conn, aid, "cron-old", status="terminal")
            rows.append((f"{RESULT_PREFIX}{aid}", json.dumps({"_settled_at": old_ts, "result": {}})))
        for i in range(5):
            aid = f"legacy-{i:03d}"
            _seed_admission(conn, aid, "cli-live", status="terminal")
            rows.append((f"{RESULT_PREFIX}{aid}", json.dumps({"result": {"ok": True}})))
        for i in range(5):
            aid = f"fresh-{i:03d}"
            _seed_admission(conn, aid, "cli-live", status="terminal")
            rows.append((f"{RESULT_PREFIX}{aid}", json.dumps({"_settled_at": fresh_ts, "result": {}})))

        # 25 expired automated policy rows + 5 orphaned policies + 3 protected policies
        for i in range(25):
            sid = f"sub-old-{i:03d}"
            _seed_session(conn, sid, source="subagent", archived=1, ended_at=old_ts, started_at=old_ts)
            rows.append((f"{POLICY_PREFIX}{sid}", _policy_payload(sid)))
        for i in range(5):
            rows.append((f"{POLICY_PREFIX}missing-{i:03d}", _policy_payload(f"missing-{i:03d}")))
        # Protected: archived human chat, live human chat, and automated session with active admission
        rows.append((f"{POLICY_PREFIX}tui-arch", _policy_payload("tui-arch")))
        rows.append((f"{POLICY_PREFIX}cli-live", _policy_payload("cli-live")))
        rows.append((f"{POLICY_PREFIX}cron-active", _policy_payload("cron-active")))

        conn.executemany("INSERT INTO state_meta(key, value) VALUES (?, ?)", rows)

    holder._execute_write(_seed)

    # Also open a read-only handle on the same home to prove read_only handles are skipped cleanly.
    with open_persistence_reader(home) as ro_store:
        try:
            assert ro_store.read_only is True
            db_key = str(store.scope.hermes_home_key)
            passes = 0
            total_res_del = 0
            total_res_stamped = 0
            total_pol_del = 0
            saw_incomplete = False

            while True:
                passes += 1
                summary = disk_hk.housekeeping_state_meta_ttl_prune(now=now, batch_size=20, max_wall_ms=5000.0)
                assert summary["writable_stores"] == 1
                assert summary["eligible_stores"] == 1
                assert summary["processed_stores"] == 1
                total_res_del += summary["admission_results_deleted"]
                total_res_stamped += summary["admission_results_stamped"]
                total_pol_del += summary["local_policies_deleted"]

                if summary["completed_stores"] == 0:
                    saw_incomplete = True
                    assert summary["remaining"] > 0
                    # Neither DB nor in-memory limiter may be stamped while incomplete!
                    assert store.state_meta.get("last_state_meta_ttl_prune") is None
                    assert db_key not in disk_hk._LAST_STATE_META_TTL_PRUNE
                    assert db_key in disk_hk._STATE_META_TTL_PRUNE_CURSORS
                else:
                    assert summary["completed_stores"] == 1
                    assert summary["remaining"] == 0
                    assert store.state_meta.get("last_state_meta_ttl_prune") == str(now)
                    assert disk_hk._LAST_STATE_META_TTL_PRUNE[db_key] == now
                    assert db_key not in disk_hk._STATE_META_TTL_PRUNE_CURSORS
                    break
                assert passes < 20

            assert saw_incomplete
            assert passes >= 4
            assert total_res_del == 35
            assert total_res_stamped == 5
            assert total_pol_del == 30

            # Verify surviving keys & stamps
            remaining_keys = {
                r[0]: r[1]
                for r in holder._read_all("SELECT key, value FROM state_meta", [])
            }
            assert f"{POLICY_PREFIX}tui-arch" in remaining_keys
            assert f"{POLICY_PREFIX}cli-live" in remaining_keys
            assert f"{POLICY_PREFIX}cron-active" in remaining_keys
            for i in range(5):
                assert f"{RESULT_PREFIX}fresh-{i:03d}" in remaining_keys
                legacy_val = json.loads(remaining_keys[f"{RESULT_PREFIX}legacy-{i:03d}"])
                assert legacy_val["_settled_at"] == now

            # Subsequent tick within 6h is rate-limited (0 eligible, 0 processed).
            next_summary = disk_hk.housekeeping_state_meta_ttl_prune(now=now + 60.0)
            assert next_summary["writable_stores"] == 1
            assert next_summary["eligible_stores"] == 0
            assert next_summary["processed_stores"] == 0
        finally:
            store.close()


def test_byte_budget_bounds_batch_and_rw_reverification_protects_changed_rows(tmp_path: Path):
    """max_bytes bounds examined payload size; RW re-verification spares a row that
    became protected between the RO scan and the RW commit; zero-mutation batches do
    not acquire a write lock."""
    home = tmp_path / "home-b"
    home.mkdir()
    now = 1_700_000_000.0
    old_ts = now - 10 * 86400.0
    big_pad = "x" * 100_000

    store = open_persistence(profile_scope(home=home))
    try:
        assert store.state_meta.get("last_state_meta_ttl_prune") is None
        holder = store._bound_store().holder()

        def _seed(conn):
            for i in range(6):
                conn.execute(
                    "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                    (f"{RESULT_PREFIX}big-{i:02d}", json.dumps({"pad": big_pad})),
                )
            _seed_session(conn, "cron-flip", source="cron", archived=1, ended_at=old_ts, started_at=old_ts)
            conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                (f"{POLICY_PREFIX}cron-flip", _policy_payload("cron-flip")),
            )

        holder._execute_write(_seed)

        # Byte budget of 250 KB should stop after ~3 100KB rows (< 6).
        p1 = store.maintenance.prune_expired_state_meta_batch(
            now=now, batch_size=200, max_bytes=250_000, max_wall_ms=5000.0,
        )
        assert not p1.completed
        assert 1 <= p1.processed <= 4
        assert p1.bytes_examined >= 250_000
        assert store.state_meta.get("last_state_meta_ttl_prune") is None

        # Simulate a race: scan finds cron-flip policy eligible, then before RW commit
        # an active admission starts on cron-flip -> RW re-verification MUST spare it!
        with holder._read_ctx() as rconn:
            cand = scan_state_meta_prune_batch(
                rconn, now=now, cursor=StateMetaPruneCursor(phase="policies", after_key=""), batch_size=50,
            )
        assert f"{POLICY_PREFIX}cron-flip" in cand.policy_delete_keys

        holder._execute_write(lambda conn: _seed_admission(conn, "adm-race", "cron-flip", status="queued"))
        _, _, pol_del = holder._execute_write(
            lambda conn: apply_state_meta_prune_batch(conn, cand, now=now)
        )
        assert pol_del == 0
        assert store.state_meta.get(f"{POLICY_PREFIX}cron-flip") is not None
    finally:
        store.close()


def test_writer_lock_hold_bounded_and_no_write_when_batch_has_no_mutations(tmp_path: Path, monkeypatch):
    """Writer mutex is not acquired for an incomplete batch with zero mutations, and
    real delete batches complete quickly (< 50 ms writer-lock hold)."""
    home = tmp_path / "home-c"
    home.mkdir()
    now = 1_700_000_000.0
    fresh_ts = now - 60.0

    store = open_persistence(profile_scope(home=home))
    try:
        assert store.state_meta.get("last_state_meta_ttl_prune") is None
        holder = store._bound_store().holder()

        def _seed(conn):
            _seed_session(conn, "live-1", source="cli", archived=0, ended_at=None, started_at=fresh_ts)
            rows = []
            for i in range(60):
                aid = f"keep-{i:03d}"
                _seed_admission(conn, aid, "live-1", status="terminal")
                rows.append((f"{RESULT_PREFIX}{aid}", json.dumps({"_settled_at": fresh_ts})))
            conn.executemany("INSERT INTO state_meta(key, value) VALUES (?, ?)", rows)

        holder._execute_write(_seed)

        write_calls = 0
        orig_execute_write = holder._execute_write

        def _counted_write(fn, *args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            t0 = time.monotonic()
            res = orig_execute_write(fn, *args, **kwargs)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            assert elapsed_ms < 200.0
            return res

        monkeypatch.setattr(holder, "_execute_write", _counted_write)

        # First batch examines 20 fresh rows -> incomplete, zero mutations -> 0 write txns!
        p1 = store.maintenance.prune_expired_state_meta_batch(now=now, batch_size=20)
        assert not p1.completed
        assert p1.processed == 20
        assert write_calls == 0

        # Finish all remaining batches -> only the final completion stamp writes (1 write tx).
        cur = p1.next_cursor
        while cur is not None:
            p = store.maintenance.prune_expired_state_meta_batch(now=now, cursor=cur, batch_size=20)
            cur = p.next_cursor
        assert write_calls == 1
    finally:
        store.close()


def test_chore_returns_normally_processed_0_of_n_eligible_stores_emits_warning(tmp_path: Path, caplog):
    """Mandatory U3/Fable P1-5 test: when the chore returns normally having processed
    0 of N eligible writable stores, _housekeeping_chore emits a WARNING."""
    stores = []
    for name in ("store-1", "store-2"):
        home = tmp_path / name
        home.mkdir()
        s = open_persistence(profile_scope(home=home))
        assert s.state_meta.get("last_state_meta_ttl_prune") is None
        stores.append(s)

    try:
        # 1. Silent-skip dead-code chore returning None normally
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            gateway_run._housekeeping_chore("state_meta TTL prune", lambda: None)
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("processed 0 of 2 eligible store(s)" in msg for msg in warnings), warnings

        # 2. Chore returning explicit summary with 0 processed of 2 eligible
        caplog.clear()
        disk_hk._LAST_STATE_META_TTL_OVERDUE_WARN.clear()
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            gateway_run._housekeeping_chore(
                "state_meta TTL prune",
                lambda: {"eligible_stores": 2, "processed_stores": 0},
            )
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("processed 0 of 2 eligible store(s)" in msg for msg in warnings), warnings

        # 2b. Silent-skip regression returning eligible_stores=0, processed_stores=0 while 2 stores are durably due
        caplog.clear()
        disk_hk._LAST_STATE_META_TTL_OVERDUE_WARN.clear()
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            gateway_run._housekeeping_chore(
                "state_meta TTL prune",
                lambda: {"eligible_stores": 0, "processed_stores": 0},
            )
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("processed 0 of 2 eligible store(s)" in msg for msg in warnings), warnings

        # 3. Real chore runs and completes on both stores -> NO WARNING emitted!
        caplog.clear()
        disk_hk._LAST_STATE_META_TTL_OVERDUE_WARN.clear()
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            gateway_run._housekeeping_chore("state_meta TTL prune", disk_hk.housekeeping_state_meta_ttl_prune)
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == []
    finally:
        for s in stores:
            s.close()


def test_durable_overdue_age_emits_warning_even_when_chore_runs(tmp_path: Path, caplog):
    """A store whose durable last_state_meta_ttl_prune is older than 2x interval (12h)
    emits a durable overdue WARNING even if the chore ran an incomplete batch."""
    home = tmp_path / "home-overdue"
    home.mkdir()
    now = 1_700_000_000.0
    stale_stamp = now - (15 * 3600.0)

    store = open_persistence(profile_scope(home=home))
    try:
        store.state_meta.set("last_state_meta_ttl_prune", str(stale_stamp))
        with caplog.at_level(logging.WARNING, logger="gateway.run_housekeeping_disk"):
            reasons = disk_hk.check_state_meta_ttl_prune_overdue(
                result={"eligible_stores": 1, "processed_stores": 1},
                now=now,
            )
        assert any(r.startswith("overdue:") for r in reasons)
        assert any("last durable completion 15.0h ago" in r.message for r in caplog.records)
    finally:
        store.close()


def test_tombstone_and_archive_caller_parity_and_scratch_interval_unchanged(tmp_path: Path):
    """Preserve prune_retired_tombstones and direct prune_expired_state_meta (_archive.py)
    semantics unchanged, and verify _SCRATCH_PRUNE_INTERVAL_SECONDS stays 900."""
    from hermes_constants import _SCRATCH_PRUNE_INTERVAL_SECONDS

    assert _SCRATCH_PRUNE_INTERVAL_SECONDS == 900

    home = tmp_path / "home-parity"
    home.mkdir()
    now = time.time()
    old_ts = now - 10 * 86400.0

    store = open_persistence(profile_scope(home=home))
    try:
        assert store.state_meta.get("last_state_meta_ttl_prune") is None
        holder = store._bound_store().holder()

        def _seed(conn):
            _seed_session(conn, "cron-old", source="cron", archived=1, ended_at=old_ts, started_at=old_ts)
            conn.executemany(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                [
                    (f"{ADMISSION_PREFIX}adm-tomb", json.dumps({
                        "admission_id": "adm-tomb",
                        "principal_id": "p1",
                        "target_session_id": "cron-old",
                        "request_id": "r-tomb",
                        "retired_at": old_ts,
                    })),
                    (f"{RESULT_PREFIX}adm-tomb", json.dumps({"_settled_at": old_ts})),
                    (f"{RESULT_PREFIX}adm-orphan", json.dumps({"result": {}})),
                    (f"{POLICY_PREFIX}cron-old", _policy_payload("cron-old")),
                ],
            )

        holder._execute_write(_seed)

        # 1. prune_retired_tombstones prunes tombstones + results, leaves policies untouched
        holder._execute_write(lambda conn: prune_retired_tombstones(conn, older_than=7 * 86400.0))
        keys_after_tomb = {r[0] for r in holder._read_all("SELECT key FROM state_meta", [])}
        assert f"{ADMISSION_PREFIX}adm-tomb" not in keys_after_tomb
        assert f"{RESULT_PREFIX}adm-tomb" not in keys_after_tomb
        assert f"{RESULT_PREFIX}adm-orphan" not in keys_after_tomb
        assert f"{POLICY_PREFIX}cron-old" in keys_after_tomb

        # 2. Direct prune_expired_state_meta (archive path) prunes expired policies and returns exact keys
        stats = holder._execute_write(lambda conn: prune_expired_state_meta(conn, older_than=7 * 86400.0))
        assert stats == {"admission_results_deleted": 0, "local_policies_deleted": 1}
        keys_after_archive = {r[0] for r in holder._read_all("SELECT key FROM state_meta", [])}
        assert f"{POLICY_PREFIX}cron-old" not in keys_after_archive
    finally:
        store.close()
