"""Frozen admissions reconstruct from canonical storage, not display caches."""

import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from gateway import hosted_room_driver as driver
from gateway import hosted_rooms as rooms
from persistence.gateway.hosted_rooms import TaskConflictError
from persistence_assembly import open_persistence, profile_scope
from session_rules.hosted_tasks import normalize_task_payload
from tui_gateway.hosted_room_service import HostedRoomService


@pytest.fixture(name="store")
def store_fixture(tmp_path):
    """A store handle on the test home, closed at teardown."""
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


def service(store, placement="shared"):
    instance = HostedRoomService(SimpleNamespace(_methods={}, _sessions={},
                                 _sessions_lock=threading.Lock()), store=store, placement=placement)
    instance.local_profiles = lambda: ("writer", "reviewer")
    return instance


@pytest.mark.parametrize("placement", ["profile", "shared"])
def test_retained_tasks_recheck_only_unpublished_generations_and_still_validate_payloads(store, monkeypatch, placement):
    current = service(store, placement)
    db = current.db_path
    assert db is not None
    current.create_room(room_id="room", name="Room", members=[
        {"member_id": name, "profile": name, "handle": name} for name in current.local_profiles()])
    room = current._room("room")
    current._policy_snapshot(room)
    driver.list_tasks(store, placement=placement, room_id="room")  # initialize the driver
    _, encoded, digest = normalize_task_payload({"target_profile": "writer", "prompt": "work", "source_event_seq": 1})
    tasks = [(str(i), str(i), encoded, digest, "deferred", 2, i) for i in range(259)]
    tasks.extend([("a", "a", encoded, digest, "settled", 3, 260), ("b", "b", encoded, digest, "failed", 1, 261)])
    tasks.extend([("c", "c", encoded, digest, "settled", 3, 262), ("d", "d", encoded, digest, "failed", 1, 263)])
    receipts = [(str(i), "turn.deferred", 1 if i in (255, 256) else 2) for i in range(259)]
    receipts.extend([("a", "turn.cancelled", 0), ("b", "turn.deferred", 1)])
    receipts.extend([("c", "turn.failed", 0), ("d", "turn.settled", 0)])
    insert = """INSERT INTO hosted_room_policy_publications(room_id, task_id, kind, execution_generation, seq)
                VALUES ('room', ?, ?, ?, 2)"""
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("""INSERT INTO hosted_room_driver_tasks(
            room_id, task_id, thread_id, turn_id, source_event_seq, payload_json, payload_digest,
            status, execution_generation, created_at, updated_at)
            VALUES ('room', ?, ?, 'turn', 1, ?, ?, ?, ?, ?, 1)""", tasks)
        conn.executemany(insert, receipts)
    checkpoint = current.policy_checkpoint
    exists = checkpoint.publication_exists
    probes = []

    def race(**args):
        key = args["task_id"]
        probes.append(key)
        if key in ("255", "256", "b"):
            # Another worker indexed the receipt after the batch read.
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(insert, (key, "turn.failed", 0) if key == "b" else (key, "turn.deferred", 2))
        return exists(**args)

    monkeypatch.setattr(checkpoint, "publication_exists", race)
    assert not current._publish_terminal_tasks(room)
    assert probes == ["255", "256", "b"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE hosted_room_driver_tasks SET payload_digest='damaged' WHERE task_id='0'")
    with pytest.raises(TaskConflictError, match="integrity"):
        current._publish_terminal_tasks(room)


@pytest.mark.parametrize("partial", [False, True])
def test_terminal_reopen_uses_frozen_input_after_cache_loss(tmp_path, monkeypatch, partial, store):
    monkeypatch.setattr(rooms, "local_authority_gateway_id", lambda: "home")
    db = tmp_path / "shared-state.db"
    current = service(store)
    current.create_room(room_id="room", name="Room", members=[
        {"member_id": name, "profile": name, "handle": name}
        for name in ("writer", "reviewer")])
    current.send(room_id="room", event_id="input", payload={"text": "@writer original", "thread_id": "t"})
    task, = driver.list_tasks(store, placement="shared", room_id="room", status="queued")
    lease = driver.acquire_lease(store, placement="shared", room_id="room", gateway_id="home", authority_epoch=1,
        process_generation="test", ttl_seconds=300, clock=time.time)
    attempt = driver.start_task(store, task["identity"], lease, placement="shared", expected_cancel_generation=0, clock=time.time)
    settled = driver.settle_task(store, attempt, placement="shared", settlement_id="result", status="settled",
        result={"text": "original reply"}, clock=time.time)
    if partial:
        append = rooms.append_event
        def interrupted(*args, **kwargs):
            if kwargs.get("kind") == "turn.settled":
                raise OSError("lost terminal append")
            return append(*args, **kwargs)
        with monkeypatch.context() as crash:
            crash.setattr(rooms, "append_event", interrupted)
            with pytest.raises(OSError, match="lost terminal"):
                current._publish_terminal_tasks(current._room("room"))
    # Advance and evict the display projection without admitting any further work.
    for index in range(30):
        rooms.append_event(store, placement="shared", room_id="room", event_id=f"later-{index}", kind="message.user",
            actor={"kind": "user", "id": "home"}, authority_gateway_id="home", authority_epoch=1,
            payload={"text": "@reviewer later", "thread_id": "t" if partial else "other"})
    current.policy_checkpoint.snapshot(room_id="room", latest_seq=current._room("room")["latest_seq"])
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM hosted_room_policy_events WHERE room_id='room' AND seq=1")
        conn.execute("DELETE FROM hosted_room_policy_transcript WHERE room_id='room' AND seq=1")
    cold = service(store)
    monkeypatch.setattr(driver, "admit_task", lambda *a, **kw: pytest.fail("publication readmitted work"))
    assert cold._publish_terminal_tasks(cold._room("room"))
    cold.policy_checkpoint.sync(room_id="room", latest_seq=cold._room("room")["latest_seq"])
    own = [e for e in cold._events("room") if e["payload"].get("task_id") == task["identity"].task_id]
    assert [e["kind"] for e in own] == ["message.member", "turn.settled"]
    assert own[0]["payload"]["text"] == "original reply"
    assert driver.get_task(store, task["identity"], placement="shared") == settled
    assert not cold._publish_terminal_tasks(cold._room("room"))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hosted_room_driver_tasks").fetchone()[0] == 1
        conn.execute("DELETE FROM hosted_room_events WHERE room_id='room' AND seq=1")
    with pytest.raises(RuntimeError, match="input event is missing"):
        cold.policy_checkpoint.events_for_task(room_id="room", source_event_seq=1,
            input_context=task["payload"]["input_context"], task_id=task["identity"].task_id)
