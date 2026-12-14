"""A quiet queue needs a consistent snapshot. A repair still requires the writer."""

import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from persistence.conversation.sessions import NewSession
from persistence.sqlite._state.common import LEGACY_QUEUE_RECEIPT_PREFIX


def _receipt(status, *, session_id="chat", input_id="one"):
    return {"session_id": session_id, "input_id": input_id, "status": status, "outcome": None}


@pytest.mark.parametrize("status", [None, "terminal", "unknown"])
def test_settled_or_empty_receipts_do_not_take_the_writer(store, monkeypatch, status):
    runtime = store.runtime
    runtime.accept_local_receipt(_receipt("queued", session_id="other"))
    expected = []
    if status:
        expected.append(_receipt(status))
        runtime.accept_local_receipt(expected[0])
    holder = store.holder()
    with holder.transcript_read_snapshot() as snapshot:
        if not snapshot.pinned:
            pytest.skip("No independent WAL reader available")

    def forbidden(*args, **kwargs):
        pytest.fail("a quiet receipt projection requested the writer")

    monkeypatch.setattr(holder, "_execute_write", forbidden)
    assert runtime.reconcile_local_receipts("chat", lambda _: "lost") == expected


def test_repair_reloads_receipts_after_competing_completion_and_insert(store, monkeypatch):
    runtime = store.runtime
    store.sessions.create(NewSession(session_id="chat", source="desktop"))
    runtime.accept_local_receipt(_receipt("transferred"))
    holder = store.holder()
    original = holder._execute_write
    completed = {**_receipt("terminal"), "outcome": "completed"}
    late = _receipt("queued", input_id="two", session_id="next")

    def before_write(fn, *args, **kwargs):
        # Commit between the optimistic snapshot and the actual repair transaction.
        monkeypatch.setattr(holder, "_execute_write", original)
        assert runtime.settle_local_receipt(completed) == completed
        store.sessions.create(NewSession(session_id="next", source="desktop", parent_session_id="chat"))
        store.sessions.end("chat", "compression")
        runtime.accept_local_receipt(late)
        return original(fn, *args, **kwargs)

    monkeypatch.setattr(holder, "_execute_write", before_write)
    results = runtime.reconcile_local_receipts("chat", lambda _: "lost")
    assert {r["input_id"]: r for r in results} == {
        "one": completed, "two": {**late, "status": "terminal", "outcome": "cancelled", "reason": "backend_restart"},
    }
    assert runtime.reconcile_local_receipts("chat", lambda _: "live") == results


def test_snapshot_uses_metadata_session_id_and_preserves_inputs(store):
    unusual = "id:with:_glob*?[]%"
    receipt = _receipt("unknown", session_id=unusual)
    store.holder()._execute_write(lambda conn: conn.execute(
        "INSERT INTO state_meta(key, value) VALUES (?, ?)",
        (LEGACY_QUEUE_RECEIPT_PREFIX + "unexpected:one", json.dumps(receipt)),
    ))
    assert store.runtime.reconcile_local_receipts("unexpected", lambda _: "lost") == []
    assert store.runtime.reconcile_local_receipts(unusual, lambda _: "lost") == [receipt]


def test_unavailable_reader_still_resolves_lost_owner_in_writer(store, monkeypatch):
    receipt = _receipt("transferred")
    store.runtime.accept_local_receipt(receipt)
    holder = store.holder()
    original = holder._read_ctx

    @contextmanager
    def no_reader(*args, **kwargs):
        if kwargs.get("pooled_only"):
            yield None
        else:
            with original(*args, **kwargs) as conn:
                yield conn

    monkeypatch.setattr(holder, "_read_ctx", no_reader)
    [lost] = store.runtime.reconcile_local_receipts("chat", lambda _: "lost")
    assert lost == {**receipt, "status": "unknown", "reason": "backend_restart_after_dispatch"}
    assert store.runtime.reconcile_local_receipts("chat", lambda _: "live") == [lost]


def test_quiet_queue_uses_committed_snapshot_while_a_writer_is_busy(store, monkeypatch):
    runtime = store.runtime
    runtime.accept_local_receipt(_receipt("unknown"))
    holder = store.holder()
    with holder.transcript_read_snapshot() as snapshot:
        if not snapshot.pinned:
            pytest.skip("No independent WAL reader available")
    monkeypatch.setattr(holder, "_WRITE_PATIENCE_S", 0.05)
    with closing(sqlite3.connect(holder.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        receipt = _receipt("unknown", input_id="two")
        writer.execute("INSERT INTO state_meta(key,value) VALUES (?,?)",
                       (LEGACY_QUEUE_RECEIPT_PREFIX + "chat:two", json.dumps(receipt)))
        assert runtime.reconcile_local_receipts("chat", lambda _: "lost") == [_receipt("unknown")]
        writer.commit()
    assert {r["input_id"] for r in runtime.reconcile_local_receipts("chat", lambda _: "lost")} == {"one", "two"}


def test_outer_transcript_snapshot_cannot_hide_a_newly_committed_receipt(store):
    runtime = store.runtime
    holder = store.holder()
    with holder.transcript_read_snapshot() as snapshot:
        if not snapshot.pinned:
            pytest.skip("No independent WAL reader available")
        with holder._read_ctx() as reader:
            reader.execute("SELECT count(*) FROM state_meta").fetchone()
        runtime.accept_local_receipt(_receipt("transferred"))
        [lost] = runtime.reconcile_local_receipts("chat", lambda _: "lost")
        assert lost["status"] == "unknown"


def test_receipts_use_literal_prefix_and_keep_family_insertion_order(store):
    runtime = store.runtime
    store.sessions.create(NewSession(session_id="parent", source="desktop"))
    store.sessions.create(NewSession(session_id="child", source="desktop", parent_session_id="parent"))
    store.sessions.end("parent", "compression")
    first = _receipt("terminal", session_id="parent", input_id="z")
    second = _receipt("unknown", session_id="child", input_id="a")
    runtime.accept_local_receipt(first)
    runtime.accept_local_receipt(second)
    unrelated = _receipt("queued", session_id="child", input_id="x")
    store.holder()._execute_write(lambda conn: conn.executemany(
        "INSERT INTO state_meta(key,value) VALUES (?,?)",
        [(key + "child:x", json.dumps(unrelated)) for key in
         (LEGACY_QUEUE_RECEIPT_PREFIX.replace("_", "X"), LEGACY_QUEUE_RECEIPT_PREFIX.upper())],
    ))
    for sid in ("parent", "child"):
        assert runtime.reconcile_local_receipts(sid, lambda _: "live") == [first, second]


def test_queue_proof_uses_only_the_literal_namespace_and_accepts_empty_old_metadata():
    with closing(sqlite3.connect(":memory:")) as conn:
        from persistence.sqlite.conversation._store.history_delta import _has_unsettled_local_receipt

        conn.execute("CREATE TABLE state_meta(key TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO state_meta VALUES ('legacyXqueueXreceipt:chat:one')")
        assert not _has_unsettled_local_receipt(conn, "chat")
        conn.execute("ALTER TABLE state_meta ADD COLUMN value TEXT")
        conn.execute("INSERT INTO state_meta VALUES ('LEGACY_QUEUE_RECEIPT:chat:two', 'not-json')")
        assert not _has_unsettled_local_receipt(conn, "chat")
        conn.execute("INSERT INTO state_meta VALUES ('legacy_queue_receipt:stale:key', ?)",
                     (json.dumps({"session_id": "chat", "status": "unknown"}),))
        assert _has_unsettled_local_receipt(conn, "chat")
        assert not _has_unsettled_local_receipt(conn, "other")
