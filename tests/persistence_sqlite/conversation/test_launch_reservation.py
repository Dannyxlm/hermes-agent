"""Typed launch and receipt operations preserve their transaction and payload boundaries."""

import pytest

from persistence import PersistenceError
from tests.fixtures.storage_seed import seed_session


def reserve(store, kind):
    if kind == "helper":
        store.sessions.reserve_helper(
            parent_session_id="parent", child_session_id="child", metadata={"launch_id": "job", "title": "work"},
        )
        return "job"
    return store.sessions.reserve_background(
        parent_session_id="parent", child_session_id="child", title="work", source="tui", fallback_profile="fallback",
    )


@pytest.mark.parametrize("kind", ["helper", "background"])
def test_launch_binds_child_and_preserves_owner_and_lineage(backend, scope_a, kind):
    store = backend.open(scope_a)
    seed_session(store, "parent", "desktop", profile_name="owner")
    lid = reserve(store, kind)
    assert store.sessions.thread_launch(lid) == {
        "child_session_id": "child", "launcher_profile": "owner", "launcher_session_id": "parent",
    }
    child = store.sessions.get("child")
    assert child.profile_name == "owner"
    if kind == "helper":
        assert child.source == "subagent"
        assert child.parent_session_id == child.model_config["_delegate_from"] == "parent"
    else:
        assert lid == "background:child"
        assert child.source == "tui"
        assert child.parent_session_id is None
    store.sessions.finish_launch(lid, "success")
    store.sessions.finish_launch(lid, "error")
    assert store.holder()._read_one("SELECT terminal_cause FROM work_launches WHERE launch_id=?", (lid,))[0] == "success"


@pytest.mark.parametrize("kind", ["helper", "background"])
def test_failed_binding_rolls_back_both_inserts(backend, scope_a, kind):
    store = backend.open(scope_a)
    seed_session(store, "parent", "desktop", profile_name="owner")
    store.holder()._write_sql("""CREATE TRIGGER fail_bind BEFORE UPDATE OF child_session_id ON work_launches
                                  BEGIN SELECT RAISE(ABORT, 'injected bind failure'); END""")
    with pytest.raises(PersistenceError) as error:
        reserve(store, kind)
    assert "injected bind failure" in str(error.value.__cause__)
    assert store.sessions.get("child") is None
    assert store.holder()._read_one("SELECT COUNT(*) FROM work_launches")[0] == 0
    assert store.sessions.get("parent").profile_name == "owner"


def test_tui_background_uses_scope_if_parent_unowned(backend, scope_a):
    store = backend.open(scope_a)
    seed_session(store, "parent", "desktop")
    store.holder()._write_sql("UPDATE sessions SET profile_name=NULL WHERE id='parent'")
    lid = reserve(store, "background")
    assert store.sessions.get("child").profile_name == "fallback"
    assert store.sessions.thread_launch(lid)["launcher_profile"] == "fallback"


def test_receipt_metadata_excludes_executable_payload(backend, scope_a):
    store = backend.open(scope_a)
    seed_session(store, "parent", "desktop")
    epoch = store.runtime.begin_epoch(instance_id="receipt")
    admitted, created = store.admissions.admit(
        epoch=epoch, session_id="parent", principal_id="owner", request_id="turn", payload={"text": "fixture"},
    )
    assert created
    metadata = store.admissions.receipt_metadata(admission_id=admitted.admission_id)
    fields = ("admission_id", "target_session_id", "principal_id", "seq", "status", "outcome", "owner_epoch", "generation")
    assert metadata == {key: getattr(admitted, key) for key in fields}
    assert store.admissions.receipt_metadata(admission_id="missing") is None


def test_retention_protects_waiting_units_and_keeps_pending_disposition(backend, scope_a):
    store = backend.open(scope_a)
    holder = store.holder()
    for key, state, delivery, stamp in [
        ("expired", "completed", "delivered", 1), ("owed", "completed", "delivered", 2),
        ("inflight", "running", "pending", 3), ("old", "completed", "pending", 4),
        ("new", "completed", "pending", 5), ("first", "completed", "delivered", 6),
        ("last", "completed", "delivered", 7),
    ]:
        holder._write_sql("""INSERT INTO async_delegations
            (delegation_id, origin_session, state, dispatched_at, updated_at, delivery_state)
            VALUES (?, 'parent', ?, 0, ?, ?)""", (key, state, stamp, delivery))
    holder._write_sql("""INSERT INTO resumable_subagents
        (subagent_id, state, record_json, created_at, updated_at)
        VALUES ('child', 'resumable', '{"unit_id":"owed","auto_promised":true}', 0, 0)""")
    store.coordination.prune_delegation_history(now=10, cutoff=3, max_completed=1, max_pending=1)
    with holder._read_ctx() as conn:
        assert dict(conn.execute("SELECT delegation_id, delivery_state FROM async_delegations")) == {
            "owed": "delivered", "inflight": "pending", "old": "dropped", "new": "pending", "last": "delivered",
        }
    assert not store.coordination.claim_delivery(delegation_id="old", claim_id="retry")
