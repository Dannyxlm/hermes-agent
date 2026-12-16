"""Tests for U4B: create_exclusive pooled-only RO pre-check, total_changes guard, and atomic hosted-room prune."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from persistence import PermanentStoreError, ProfileScope, RetiredSessionError, StoreContention
from persistence.conversation.sessions import SessionExists, TitleConflict
from persistence.gateway.hosted_rooms import HostedTaskIdentity
from persistence.sqlite import SQLiteBackend
from persistence.sqlite._state.write import maintain_after_commit
from persistence.sqlite.conversation import sessions as sessions_mod
from persistence.sqlite.gateway import hosted_room_driver as driver_mod
from tui_gateway import hosted_room_service as service_mod
from tui_gateway.hosted_room_service import HostedRoomBinding, HostedRoomService


@contextmanager
def _open_store(tmp_path, name: str = "state.db", *, read_only: bool = False):
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    backend = SQLiteBackend({scope.hermes_home_key: tmp_path / name}, read_only=read_only)
    try:
        yield backend.open(scope)
    finally:
        backend.close()


def _setup_hosted_room_with_publications(store, room_id: str = "room-1") -> None:
    """Create the hosted_rooms, driver, and policy_publications tables with one room row."""
    store.hosted_rooms.create_room(
        placement="profile",
        room_id=room_id,
        name="Test Room",
        members=[{"member_id": "m1", "profile": "p1"}],
        authority_gateway_id="gw-1",
        now=100.0,
    )
    store.hosted_room_driver.list_tasks(placement="profile", room_id=room_id)
    holder = store.holder()

    def _create_pubs(conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS hosted_room_policy_publications (
                   room_id TEXT NOT NULL,
                   task_id TEXT NOT NULL,
                   kind TEXT NOT NULL,
                   PRIMARY KEY (room_id, task_id, kind)
               )"""
        )

    holder._execute_write(_create_pubs)


def _seed_terminal_tasks(
    store,
    *,
    room_id: str,
    rows: list[tuple[str, str, float | None, str | None]],
) -> None:
    """Bulk-insert driver tasks and optional policy publications directly for scale tests."""
    holder = store.holder()
    def _insert(conn: sqlite3.Connection) -> None:
        from session_rules.hosted_tasks import normalize_task_payload

        for idx, (task_id, status, terminal_at, pub_kind) in enumerate(rows, start=1):
            _, encoded_payload, payload_digest = normalize_task_payload(
                {"target_profile": "p1", "prompt": "hi", "source_event_seq": idx}
            )
            conn.execute(
                """INSERT INTO hosted_room_driver_tasks (
                       room_id, task_id, thread_id, turn_id, source_event_seq,
                       payload_json, payload_digest, status,
                       created_at, updated_at, terminal_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    room_id,
                    task_id,
                    f"thread-{idx}",
                    f"turn-{idx}",
                    idx,
                    encoded_payload,
                    payload_digest,
                    status,
                    10.0,
                    10.0,
                    terminal_at,
                ),
            )
            if pub_kind is not None:
                conn.execute(
                    "INSERT INTO hosted_room_policy_publications (room_id, task_id, kind) VALUES (?, ?, ?)",
                    (room_id, task_id, pub_kind),
                )

    holder._execute_write(_insert)


# ── 1. create_exclusive pooled-only RO pre-check & transactional parity ───────


@pytest.mark.requires_wal
def test_create_exclusive_existing_row_hits_pooled_ro_without_write_lock(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        created = store.sessions.create_exclusive("sess-live", source="cli", title="Alpha")
        holder = store.holder()
        write_count_before = holder._write_count
        write_calls = 0
        orig_execute_write = holder._execute_write

        def spy_write(*args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            return orig_execute_write(*args, **kwargs)

        monkeypatch.setattr(holder, "_execute_write", spy_write)

        with pytest.raises(SessionExists) as exc_info:
            store.sessions.create_exclusive("sess-live", source="other", title="Beta")

        assert exc_info.value.existing.session_id == created.session_id
        assert exc_info.value.existing.title == "Alpha"
        assert write_calls == 0
        assert holder._write_count == write_count_before
        assert getattr(holder._thread_read_conn, "conn", None) is None


@pytest.mark.requires_wal
def test_create_exclusive_retired_id_hits_pooled_ro_without_write_lock(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        store.sessions.create_exclusive("sess-ret", source="cli")
        store.sessions.delete("sess-ret", media_root=str(tmp_path / "media"))
        holder = store.holder()
        write_count_before = holder._write_count
        write_calls = 0
        orig_execute_write = holder._execute_write

        def spy_write(*args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            return orig_execute_write(*args, **kwargs)

        monkeypatch.setattr(holder, "_execute_write", spy_write)

        with pytest.raises(RetiredSessionError) as exc_info:
            store.sessions.create_exclusive("sess-ret", source="cli")

        assert exc_info.value.reason == "session_deleted"
        assert write_calls == 0
        assert holder._write_count == write_count_before
        assert getattr(holder._thread_read_conn, "conn", None) is None


@pytest.mark.requires_wal
def test_create_exclusive_releases_read_lease_before_write_tx(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        holder = store.holder()
        observed_read_conn = []
        orig_execute_write = holder._execute_write

        def spy_write(fn, *args, **kwargs):
            observed_read_conn.append(getattr(holder._thread_read_conn, "conn", None))
            return orig_execute_write(fn, *args, **kwargs)

        monkeypatch.setattr(holder, "_execute_write", spy_write)

        record = store.sessions.create_exclusive("sess-fresh", source="cli", title="Fresh")
        assert record.session_id == "sess-fresh"
        assert observed_read_conn == [None]
        assert getattr(holder._thread_read_conn, "conn", None) is None


@pytest.mark.requires_wal
def test_create_exclusive_title_conflict_and_oversized_rollback_without_write_count(tmp_path):
    with _open_store(tmp_path) as store:
        store.sessions.create_exclusive("sess-holder", source="cli", title="Shared Name")
        holder = store.holder()
        write_count_before = holder._write_count

        with pytest.raises(TitleConflict) as exc_info:
            store.sessions.create_exclusive("sess-loser", source="cli", title="Shared Name")
        assert exc_info.value.holder == "sess-holder"
        assert store.sessions.get("sess-loser") is None
        assert holder._write_count == write_count_before

        with pytest.raises(ValueError, match="Title too long"):
            store.sessions.create_exclusive("sess-long", source="cli", title="x" * 200)
        assert store.sessions.get("sess-long") is None
        assert holder._write_count == write_count_before


@pytest.mark.requires_wal
def test_create_exclusive_unavailable_pooled_reader_falls_back_cleanly(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        store.sessions.create_exclusive("sess-existing", source="cli", title="Existing")
        store.sessions.create_exclusive("sess-deleted", source="cli")
        store.sessions.delete("sess-deleted", media_root=str(tmp_path / "media"))
        holder = store.holder()
        orig_read_ctx = holder._read_ctx

        @contextmanager
        def no_pooled_reader(*, reopen: bool = True, pooled_only: bool = False):
            if pooled_only:
                yield None
                return
            with orig_read_ctx(reopen=reopen, pooled_only=False) as conn:
                yield conn

        monkeypatch.setattr(holder, "_read_ctx", no_pooled_reader)

        fresh = store.sessions.create_exclusive("sess-fallback-new", source="cli")
        assert fresh.session_id == "sess-fallback-new"

        write_count_before = holder._write_count
        with pytest.raises(SessionExists) as exc_info:
            store.sessions.create_exclusive("sess-existing", source="cli")
        assert exc_info.value.existing.session_id == "sess-existing"
        assert holder._write_count == write_count_before

        with pytest.raises(RetiredSessionError):
            store.sessions.create_exclusive("sess-deleted", source="cli")
        assert holder._write_count == write_count_before


@pytest.mark.requires_wal
def test_create_exclusive_concurrent_create_create_race(tmp_path):
    with _open_store(tmp_path) as store:
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker(tag: str) -> None:
            barrier.wait(timeout=5)
            try:
                store.sessions.create_exclusive("sess-race-cc", source=tag)
                outcome = "created"
            except SessionExists as exc:
                assert exc.existing.session_id == "sess-race-cc"
                outcome = "exists"
            with lock:
                outcomes.append(outcome)

        t1 = threading.Thread(target=worker, args=("cli",))
        t2 = threading.Thread(target=worker, args=("api",))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert sorted(outcomes) == ["created", "exists"]


@pytest.mark.requires_wal
def test_create_exclusive_concurrent_create_delete_race(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        store.sessions.create_exclusive("sess-race-cd", source="cli")
        holder = store.holder()
        orig_get_session = sessions_mod.get_session

        def delete_before_get(h, sid):
            store.sessions.delete(sid, media_root=str(tmp_path / "media"))
            return orig_get_session(h, sid)

        monkeypatch.setattr(sessions_mod, "get_session", delete_before_get)

        with pytest.raises(RetiredSessionError) as exc_info:
            store.sessions.create_exclusive("sess-race-cd", source="cli")
        assert exc_info.value.reason == "session_deleted"
        assert getattr(holder._thread_read_conn, "conn", None) is None


@pytest.mark.requires_wal
def test_create_exclusive_busy_store_falls_through_to_write_patience(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        holder = store.holder()
        orig_read_ctx = holder._read_ctx

        @contextmanager
        def busy_ro(*, reopen: bool = True, pooled_only: bool = False):
            if pooled_only:
                raise sqlite3.OperationalError("database is locked")
            with orig_read_ctx(reopen=reopen, pooled_only=False) as conn:
                yield conn

        monkeypatch.setattr(holder, "_read_ctx", busy_ro)

        rec = store.sessions.create_exclusive("sess-ro-busy-ok", source="cli")
        assert rec.session_id == "sess-ro-busy-ok"

        def locked_write(*args, **kwargs):
            err = sqlite3.OperationalError("database is locked")
            err.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise err

        monkeypatch.setattr(holder, "_execute_write", locked_write)
        with pytest.raises(StoreContention):
            store.sessions.create_exclusive("sess-both-busy", source="cli")


# ── 2. total_changes guard (_holder.py & _state/write.py) ─────────────────────


@pytest.mark.requires_wal
def test_total_changes_guard_skips_noop_and_rollback_maintenance(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        holder = store.holder()
        checkpoints = 0
        fts_merges = 0

        def _inc():
            nonlocal checkpoints
            checkpoints += 1

        def _inc_fts():
            nonlocal fts_merges
            fts_merges += 1

        monkeypatch.setattr(holder, "_try_wal_checkpoint", _inc)
        monkeypatch.setattr(holder, "_try_incremental_merge_fts", _inc_fts)

        before = holder._write_count

        for _ in range(holder._CHECKPOINT_EVERY_N_WRITES + 10):
            holder._execute_write(lambda conn: conn.execute("SELECT 1").fetchone())
            holder._execute_write(
                lambda conn: conn.execute("DELETE FROM sessions WHERE id = 'does-not-exist'").rowcount
            )

        assert holder._write_count == before
        assert checkpoints == 0
        assert fts_merges == 0

        def _insert_then_fail(conn):
            conn.execute("INSERT INTO sessions (id, source, started_at) VALUES ('rb-1', 'cli', 1.0)")
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            holder._execute_write(_insert_then_fail)

        assert holder._write_count == before
        assert store.sessions.get("rb-1") is None

        store.sessions.create_exclusive("real-mut", source="cli")
        assert holder._write_count == before + 1


def test_maintain_after_commit_mutated_flag():
    db = SimpleNamespace(
        _write_count=49,
        _CHECKPOINT_EVERY_N_WRITES=50,
        _FTS_MERGE_EVERY_N_WRITES=100,
        _try_wal_checkpoint=MagicMock(),
        _try_incremental_merge_fts=MagicMock(),
    )
    maintain_after_commit(db, mutated=False)
    assert db._write_count == 49
    db._try_wal_checkpoint.assert_not_called()
    db._try_incremental_merge_fts.assert_not_called()

    maintain_after_commit(db)
    assert db._write_count == 50
    db._try_wal_checkpoint.assert_called_once()
    db._try_incremental_merge_fts.assert_not_called()


# ── 3. Atomic portable hosted-room prune & caller gate ────────────────────────


@pytest.mark.requires_wal
def test_hosted_room_driver_terminal_index_init_readiness_and_migration(tmp_path):
    with _open_store(tmp_path) as store:
        _setup_hosted_room_with_publications(store, "room-idx")
        holder = store.holder()

        with holder._read_ctx() as conn:
            idx = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_hosted_room_driver_tasks_terminal'"
            ).fetchone()
            assert idx is not None
            assert driver_mod._schema_ready(conn, holder.db_path) is True

        _seed_terminal_tasks(store, room_id="room-idx", rows=[("t-keep", "settled", 500.0, "turn.settled")])
        holder._execute_write(lambda conn: conn.execute("DROP INDEX idx_hosted_room_driver_tasks_terminal"))
        with holder._read_ctx() as conn:
            assert driver_mod._schema_ready(conn, holder.db_path) is False

        tasks = store.hosted_room_driver.list_tasks(placement="profile", room_id="room-idx")
        assert len(tasks) == 1
        assert tasks[0]["identity"].task_id == "t-keep"
        with holder._read_ctx() as conn:
            assert driver_mod._schema_ready(conn, holder.db_path) is True


@pytest.mark.requires_wal
def test_hosted_room_prune_1_old_unpublished_plus_921_retained_executes_zero_writes(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        _setup_hosted_room_with_publications(store, "room-zero")
        rows: list[tuple[str, str, float | None, str | None]] = [
            ("old-unpublished", "settled", 1.0, None),
        ]
        for i in range(921):
            rows.append((f"retained-{i:04d}", "settled", 10_000.0 + i, "turn.settled"))
        _seed_terminal_tasks(store, room_id="room-zero", rows=rows)

        holder = store.holder()
        write_count_before = holder._write_count
        hosted_write_calls = 0
        orig_hosted_write = store.hosted_room_driver._files._hosted_write

        def spy_hosted_write(*args, **kwargs):
            nonlocal hosted_write_calls
            hosted_write_calls += 1
            return orig_hosted_write(*args, **kwargs)

        monkeypatch.setattr(store.hosted_room_driver._files, "_hosted_write", spy_hosted_write)

        pruned = store.hosted_room_driver.prune_published_terminal_tasks(
            placement="profile",
            room_id="room-zero",
            now=12_000.0,
            retention_seconds=3600.0,
            retain=2048,
        )
        assert pruned == 0
        assert hosted_write_calls == 0
        assert holder._write_count == write_count_before
        assert len(store.hosted_room_driver.list_tasks(placement="profile", room_id="room-zero")) == 922


@pytest.mark.requires_wal
def test_hosted_room_prune_overflow_published_deletes_atomically_in_batches(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        _setup_hosted_room_with_publications(store, "room-batch")
        rows: list[tuple[str, str, float | None, str | None]] = [
            ("old-unpublished", "settled", 1.0, None),
            ("live-queued", "queued", None, None),
        ]
        for i in range(250):
            rows.append((f"pub-{i:04d}", "settled", 5000.0 + i, "turn.settled"))
        _seed_terminal_tasks(store, room_id="room-batch", rows=rows)

        first = store.hosted_room_driver.prune_published_terminal_tasks(
            placement="profile", room_id="room-batch", now=6000.0, retention_seconds=3600.0, retain=10
        )
        assert first == 200

        second = store.hosted_room_driver.prune_published_terminal_tasks(
            placement="profile", room_id="room-batch", now=6000.0, retention_seconds=3600.0, retain=10
        )
        assert second == 40

        hosted_write_calls = 0
        orig_hosted_write = store.hosted_room_driver._files._hosted_write

        def spy_hosted_write(*args, **kwargs):
            nonlocal hosted_write_calls
            hosted_write_calls += 1
            return orig_hosted_write(*args, **kwargs)

        monkeypatch.setattr(store.hosted_room_driver._files, "_hosted_write", spy_hosted_write)
        third = store.hosted_room_driver.prune_published_terminal_tasks(
            placement="profile", room_id="room-batch", now=6000.0, retention_seconds=3600.0, retain=10
        )
        assert third == 0
        assert hosted_write_calls == 0

        remaining_ids = {
            task["identity"].task_id
            for task in store.hosted_room_driver.list_tasks(placement="profile", room_id="room-batch")
        }
        expected_newest = {f"pub-{i:04d}" for i in range(240, 250)}
        assert remaining_ids == expected_newest | {"old-unpublished", "live-queued"}


@pytest.mark.requires_wal
def test_hosted_room_prune_reevaluates_predicates_inside_write_tx(tmp_path, monkeypatch):
    with _open_store(tmp_path) as store:
        _setup_hosted_room_with_publications(store, "room-race")
        _seed_terminal_tasks(
            store,
            room_id="room-race",
            rows=[("t-old", "settled", 10.0, "turn.settled")],
        )
        orig_hosted_write = store.hosted_room_driver._files._hosted_write
        holder = store.holder()

        def race_before_write(placement, fn, *, immediate):
            holder._execute_write(
                lambda conn: conn.execute(
                    "DELETE FROM hosted_room_policy_publications WHERE room_id='room-race' AND task_id='t-old'"
                )
            )
            return orig_hosted_write(placement, fn, immediate=immediate)

        monkeypatch.setattr(store.hosted_room_driver._files, "_hosted_write", race_before_write)

        pruned = store.hosted_room_driver.prune_published_terminal_tasks(
            placement="profile", room_id="room-race", now=5000.0, retention_seconds=100.0, retain=10
        )
        assert pruned == 0
        remaining = store.hosted_room_driver.list_tasks(placement="profile", room_id="room-race")
        assert [t["identity"].task_id for t in remaining] == ["t-old"]


@pytest.mark.requires_wal
def test_hosted_room_prune_refuses_read_only_store(tmp_path):
    with _open_store(tmp_path) as store:
        _setup_hosted_room_with_publications(store, "room-ro")

    with _open_store(tmp_path, read_only=True) as ro_store:
        with pytest.raises(PermanentStoreError):
            ro_store.hosted_room_driver.prune_published_terminal_tasks(
                placement="profile", room_id="room-ro", now=5000.0
            )


def test_prepare_room_gates_prune_after_live_statuses_on_changed_or_1800s(monkeypatch):
    service = object.__new__(HostedRoomService)
    service._policy_lock = threading.Lock()
    service._last_pruned_at = {}
    service.store = MagicMock()
    service.placement = "profile"
    service.policy_checkpoint = MagicMock()
    service.discussion_limits = MagicMock()
    now = [1000.0]
    service.runtime = SimpleNamespace(clock=lambda: now[0])

    changed_flag = [False]
    live_tasks: list[dict] = []
    snapshot = SimpleNamespace(events=(), watermarks={})
    service._room = lambda room_id: {"room_id": room_id}
    service._policy_snapshot = lambda room: snapshot
    service._publish_terminal_tasks = lambda room: changed_flag[0]
    service._list_tasks = lambda room_id, statuses: list(live_tasks)
    service.room_profiles = lambda room: ("default",)

    prune_calls: list[float] = []
    monkeypatch.setattr(
        service_mod.driver,
        "prune_published_terminal_tasks",
        lambda store, *, placement, room_id, clock: prune_calls.append(clock()),
    )
    monkeypatch.setattr(
        service_mod.discussion,
        "plan_next_task",
        lambda *args, **kwargs: SimpleNamespace(status="idle", task=None, discussion_event_id=None),
    )

    binding = HostedRoomBinding(room_id="room-gate", gateway_id="gw-1", authority_epoch=1)

    # 1) Live task present -> returns early, prune NOT called even on first run or when changed=True.
    live_tasks.append({"identity": HostedTaskIdentity("room-gate", "t1", "th1", "tu1"), "status": "running"})
    changed_flag[0] = True
    service.prepare_room(binding)
    assert prune_calls == []

    # 2) Idle, first eligible run -> prunes once at t=1000.
    live_tasks.clear()
    changed_flag[0] = False
    service.prepare_room(binding)
    assert prune_calls == [1000.0]

    # 3) Idle, changed=False, elapsed=10s < 1800s -> skipped.
    now[0] = 1010.0
    service.prepare_room(binding)
    assert prune_calls == [1000.0]

    # 4) Idle, changed=True -> runs immediately and resets timer to t=1020.
    now[0] = 1020.0
    changed_flag[0] = True
    service.prepare_room(binding)
    assert prune_calls == [1000.0, 1020.0]

    # 5) Idle, changed=False, elapsed=1799s < 1800s -> skipped.
    changed_flag[0] = False
    now[0] = 2819.0
    service.prepare_room(binding)
    assert prune_calls == [1000.0, 1020.0]

    # 6) Idle, changed=False, elapsed=1800s >= 1800s -> runs at t=2820.
    now[0] = 2820.0
    service.prepare_room(binding)
    assert prune_calls == [1000.0, 1020.0, 2820.0]
