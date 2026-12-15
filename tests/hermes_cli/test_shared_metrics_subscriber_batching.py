"""Regression tests for batched SharedMetricsSubscriber writes and persistent WAL handle reuse."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from hermes_cli.observability.shared_metrics import SharedMetricsStore
from hermes_cli.observability.shared_metrics_contract import (
    SCHEMA_KEY,
    SCHEMA_VERSION,
    TOOL_CALL_METRIC,
    TOOL_CALL_SCOPE,
    TOOL_CATEGORIES,
    TOOL_LATENCY_BUCKETS,
    TOOL_OUTCOMES,
)
from hermes_cli.observability.shared_metrics_subscriber import SharedMetricsSubscriber
from tests.waiting import wait_until


def _tool_event(
    tool_name: str = "read_file",
    *,
    outcome: str = "success",
    latency_bucket: str = "lt_100ms",
    tool_category: str = "file",
) -> SimpleNamespace:
    return SimpleNamespace(
        kind="scope",
        scope_category="end",
        category="tool",
        name=TOOL_CALL_SCOPE,
        category_profile={},
        data={
            "tool_name": tool_name,
            "tool_category": tool_category,
            "outcome": outcome,
            "latency_bucket": latency_bucket,
            "retry_count_bucket": "0",
            "approval_outcome": "not_required",
            "error_class": "none",
        },
        metadata={SCHEMA_KEY: SCHEMA_VERSION},
    )


def _raw_counter_sum(db_path, metric_name: str) -> int:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT COALESCE(SUM(value), 0) FROM counter_aggregates WHERE metric_name = ?",
            (metric_name,),
        ).fetchone()
        return int(rows[0] if rows else 0)


def test_subscriber_buffers_events_and_flushes_in_one_batched_wal_txn(tmp_path, monkeypatch):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 60.0)

    batch_sizes = []
    orig_batch = store.record_counters_batch

    def spy_batch(rows, **kwargs):
        batch_sizes.append(len(rows))
        return orig_batch(rows, **kwargs)

    monkeypatch.setattr(store, "record_counters_batch", spy_batch)

    try:
        for _ in range(15):
            subscriber(_tool_event("read_file"))
        assert batch_sizes == []
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 0

        snap = {row["metric_name"]: row["value"] for row in store.counter_snapshot()}
        assert snap[TOOL_CALL_METRIC] == 15
        assert len(batch_sizes) == 1 and batch_sizes[0] >= 1
    finally:
        subscriber.deactivate()
        store.close()


def test_subscriber_reuses_persistent_write_conn_and_flushes_at_threshold(tmp_path, monkeypatch):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 60.0)

    opened = []
    orig_open_write = store._open_write_conn_locked

    def spy_write_conn(busy_timeout_ms: int):
        had_conn = store._write_conn is not None
        conn = orig_open_write(busy_timeout_ms)
        opened.append((had_conn, id(conn)))
        return conn

    monkeypatch.setattr(store, "_open_write_conn_locked", spy_write_conn)

    try:
        subscriber(_tool_event("read_file"))
        subscriber.flush()
        subscriber(_tool_event("write_file"))
        subscriber.flush()
        assert len(opened) >= 2
        assert len({conn_id for _, conn_id in opened}) == 1
        assert all(had for had, _ in opened)

        sent = 0
        for cat in sorted(TOOL_CATEGORIES):
            for outcome in sorted(TOOL_OUTCOMES):
                for lbucket in sorted(TOOL_LATENCY_BUCKETS):
                    subscriber(_tool_event("read_file", tool_category=cat, outcome=outcome, latency_bucket=lbucket))
                    sent += 1
                    if len(subscriber._counter_buffer) == 0:
                        break
                if len(subscriber._counter_buffer) == 0:
                    break
            if len(subscriber._counter_buffer) == 0:
                break
        assert sent >= 80
        assert len(subscriber._counter_buffer) == 0
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 2 + sent
    finally:
        subscriber.deactivate()
        store.close()
        assert store._write_conn is None


def test_subscriber_background_timer_flushes_after_interval(tmp_path, monkeypatch):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 0.05)

    try:
        for _ in range(3):
            subscriber(_tool_event("read_file"))
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 0
        wait_until(
            lambda: _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 3,
            timeout=5.0,
            what="background timer flush of buffered counters",
        )
        assert len(subscriber._counter_buffer) == 0
    finally:
        subscriber.deactivate()
        store.close()


def test_subscriber_flushes_before_package_export_and_close(tmp_path, monkeypatch):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 60.0)

    try:
        subscriber(_tool_event("read_file"))
        subscriber(_tool_event("read_file"))
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 0
        packages = store.create_and_export_package()
        assert len(packages) == 1
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 2

        subscriber(_tool_event("read_file"))
        store.close()
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 3
    finally:
        subscriber.deactivate()
        store.close()


def test_drain_deferred_preserves_contended_subscriber_batch(tmp_path, monkeypatch):
    """P1-3: drain_deferred uses non-raising flush so busy subscriber batches defer and drain under 5s timeout."""
    import threading

    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 60.0)

    blocker = sqlite3.connect(store.database_path, isolation_level=None, check_same_thread=False)
    try:
        for _ in range(5):
            subscriber(_tool_event("read_file"))
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 0

        # Hold an exclusive write lock so the initial non-raising flush hook defers into _deferred,
        # then release as soon as drain_deferred enters its long-timeout write transaction.
        entered_drain_write = threading.Event()
        orig_write = store._write

        def spy_write(*, busy_timeout_ms=None):
            if busy_timeout_ms == 5000:
                entered_drain_write.set()
            return orig_write(busy_timeout_ms=busy_timeout_ms) if busy_timeout_ms is not None else orig_write()

        monkeypatch.setattr(store, "_write", spy_write)
        blocker.execute("BEGIN IMMEDIATE")

        def _release_on_drain():
            assert entered_drain_write.wait(timeout=5.0)
            blocker.execute("ROLLBACK")

        releaser = threading.Thread(target=_release_on_drain, daemon=True)
        releaser.start()
        store.drain_deferred(busy_timeout_ms=5000)
        releaser.join(timeout=5.0)

        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 5
    finally:
        try:
            blocker.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        blocker.close()
        subscriber.deactivate()
        store.close()


def test_ticketed_busy_flush_does_not_drop_prior_non_ticketed_counters(tmp_path, monkeypatch):
    """P1-3: a busy raising flush on a ticketed event must not discard prior buffered non-ticketed counters."""
    from hermes_cli.observability.shared_metrics_contract import COMMIT_TICKET_KEY

    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    monkeypatch.setattr(subscriber, "_COUNTER_FLUSH_INTERVAL_S", 60.0)

    blocker = sqlite3.connect(store.database_path, isolation_level=None)
    try:
        # Buffer non-ticketed counters first.
        for _ in range(4):
            subscriber(_tool_event("read_file"))
        assert len(subscriber._counter_buffer) >= 1

        # Hold DB lock so ticketed flush fails with SQLITE_BUSY.
        blocker.execute("BEGIN IMMEDIATE")
        ticket_event = _tool_event("write_file", tool_category="file")
        ticket_event.metadata[COMMIT_TICKET_KEY] = "ticket-busy-1"
        with subscriber.awaiting("ticket-busy-1", 1) as wait:
            subscriber(ticket_event)
            saved = wait(2.0)
        assert saved == 0

        # Release lock and drain deferred writes: the 4 prior non-ticketed counters MUST survive!
        blocker.execute("ROLLBACK")
        store.drain_deferred(busy_timeout_ms=5000)
        assert _raw_counter_sum(store.database_path, TOOL_CALL_METRIC) == 4
    finally:
        try:
            blocker.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        blocker.close()
        subscriber.deactivate()
        store.close()
