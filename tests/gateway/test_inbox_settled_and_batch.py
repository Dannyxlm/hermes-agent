"""U5 tests: Scheduled Inbox CTE settled exclusion + atomic inbox.read_all, inbox.settle, inbox.unsettle."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

# Preload before home_io_guard activates (same pattern as test_session_inbox.py).
import gateway.session_managed_worker as _preload_worker
from cron.inbox import INBOX_MARKER
from gateway import session_inbox
from gateway.session_authority import LiveSession
from gateway.session_contract import SessionActor
from gateway.session_controls import AuthorityConnection
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import claim_session_input
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.core._fork_runtime import admit_session_input


def _connection(owner, *, capabilities=("session:read", "session:control", "session:submit")):
    assert _preload_worker is not None
    actor = SessionActor("desktop-user", owner.profile_id, frozenset(capabilities), "t1")
    return SimpleNamespace(authority=owner, actor=actor, transport=SimpleNamespace(desktop_local=True))


def _seed_inbox_item(
    owner,
    sid: str,
    *,
    started_at: float,
    delivered_at: float | None = None,
    ended: bool = True,
    unread: bool = True,
    settled: bool = False,
    pinned: bool = False,
    continued: bool = False,
    compressed_parent: str | None = None,
) -> str:
    store = owner.persistence
    marker = {
        "job_id": f"job-{sid}",
        "job_name": f"Job {sid}",
        "delivered_at": delivered_at if delivered_at is not None else started_at + 1.0,
        "preview": f"Summary for {sid}",
    }
    cfg: dict = {INBOX_MARKER: marker}
    if continued:
        cfg[session_inbox.CONTINUED] = True

    if compressed_parent is not None:
        store.sessions.create(
            NewSession(
                session_id=compressed_parent,
                source="cron",
                model="test-model",
                model_config=cfg,
            )
        )
        raw_holder(store)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET started_at=?, ended_at=?, end_reason='compression', "
                "last_read_at=? WHERE id=?",
                (started_at - 10.0, started_at - 1.0, 0.0 if unread else started_at + 50.0, compressed_parent),
            )
        )

    store.sessions.create(
        NewSession(
            session_id=sid,
            source="cron",
            model="test-model",
            parent_session_id=compressed_parent,
            model_config=cfg,
        )
    )
    store.messages.append(sid, NewMessage(role="assistant", content=f"output {sid}", timestamp=started_at + 2.0))
    raw_holder(store)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET started_at=?, last_activity_at=?, ended_at=?, end_reason=?, "
            "last_read_at=?, settled=?, settled_at=?, pinned=? WHERE id=?",
            (
                started_at,
                started_at + 2.0,
                (started_at + 3.0) if ended else None,
                "cron_complete" if ended else None,
                0.0 if unread else (started_at + 100.0),
                1 if settled else 0,
                (started_at + 5.0) if settled else None,
                1 if pinned else 0,
                sid,
            ),
        )
    )
    return sid


@pytest.mark.asyncio
async def test_inbox_cte_excludes_settled_before_limit_preventing_window_starvation(owner):
    """250 newer settled cron rows + 10 older active cron rows MUST still return all 10 active rows."""
    session_inbox.invalidate_inbox_cache()
    base = 1_700_000_000.0
    # 10 older active items
    active_ids = [
        _seed_inbox_item(owner, f"active-{i:02d}", started_at=base + i * 10.0, unread=True, settled=False)
        for i in range(10)
    ]
    # 250 newer settled items (> LIST_MAX=200!)
    for i in range(250):
        _seed_inbox_item(
            owner,
            f"settled-{i:03d}",
            started_at=base + 10_000.0 + i * 10.0,
            unread=False,
            settled=True,
        )

    conn = _connection(owner)
    listed = await session_inbox.list_items(conn, None, {"limit": 50})
    returned_ids = [item["session_id"] for item in listed["items"]]
    assert set(returned_ids) == set(active_ids)
    assert len(returned_ids) == 10
    assert listed["unread_count"] == 10


@pytest.mark.asyncio
async def test_inbox_read_all_stamps_full_compression_lineages_in_one_tx(owner):
    """inbox.read_all marks all unread non-settled inbox rows read across their compression families."""
    session_inbox.invalidate_inbox_cache()
    base = 1_700_100_000.0
    _seed_inbox_item(owner, "u1", started_at=base + 10.0, unread=True, compressed_parent="u1-root")
    _seed_inbox_item(owner, "u2", started_at=base + 20.0, unread=True)
    _seed_inbox_item(owner, "already-read", started_at=base + 30.0, unread=False)
    _seed_inbox_item(owner, "already-settled", started_at=base + 40.0, unread=True, settled=True)

    conn = _connection(owner)
    before = await session_inbox.list_items(conn, None, {})
    assert before["unread_count"] == 2

    res = await session_inbox.read_all_items(conn, None, {})
    assert set(res["updated_ids"]) == {"u1", "u2"}
    assert res["unread_count"] == 0

    # Full compression lineage for u1 (both root and tip) got stamped read
    rec_root = owner.persistence.sessions.get("u1-root")
    rec_tip = owner.persistence.sessions.get("u1")
    assert rec_root is not None and rec_root.last_read_at is not None and rec_root.last_read_at > 0
    assert rec_tip is not None and rec_tip.last_read_at is not None and rec_tip.last_read_at > 0

    # Immediate inbox.list sees cache invalidated and unread_count == 0
    after = await session_inbox.list_items(conn, None, {})
    assert after["unread_count"] == 0
    assert all(not item["unread"] for item in after["items"])


@pytest.mark.asyncio
async def test_inbox_settle_single_and_batch_respect_markers_running_continued_mid_turn_and_undo(owner):
    """inbox.settle enforces _item markers, skips running cron jobs, skips continued chats mid-turn
    (active admission / turn lease / open human ask), and inbox.unsettle restores exact batch + unread."""
    session_inbox.invalidate_inbox_cache()
    base = 1_700_200_000.0

    # Unmarked ordinary chat (MUST be refused by both inbox.settle and inbox.unsettle!)
    owner.persistence.sessions.create(NewSession(session_id="plain-chat", source="desktop"))

    # Eligible read idle item (pinned=True -> settle must clear pin)
    _seed_inbox_item(owner, "read-idle", started_at=base + 10.0, unread=False, pinned=True)
    # Eligible unread idle item (for single-item settle + Undo with restore_unread_ids)
    _seed_inbox_item(owner, "unread-idle", started_at=base + 20.0, unread=True, compressed_parent="unread-root")
    # Still-running cron job (ended_at=None, continued=False) -> MUST be skipped / refused
    _seed_inbox_item(owner, "cron-running", started_at=base + 30.0, ended=False, unread=False)
    # Continued inbox chat currently mid-turn via active admission -> MUST be skipped / refused
    _seed_inbox_item(owner, "continued-adm", started_at=base + 40.0, ended=False, unread=False, continued=True)
    admit_session_input(
        raw_holder(owner.persistence),
        epoch=owner.epoch,
        principal_id="desktop-user",
        session_id="continued-adm",
        request_id="req-cont-1",
        payload={"text": "still working"},
        intent="queue",
    )
    claimed = claim_session_input(raw_holder(owner.persistence), epoch=owner.epoch, session_id="continued-adm")
    assert isinstance(claimed, dict)

    # Continued inbox chat currently mid-turn via sidecar turn lease -> MUST be skipped / refused
    _seed_inbox_item(owner, "continued-lease", started_at=base + 50.0, ended=False, unread=False, continued=True)
    assert owner.persistence.coordination.try_acquire_turn_lease(
        session_id="continued-lease", holder="sidecar:active", ttl_seconds=120.0
    )

    # Continued inbox chat idle in DB but waiting on an open human ask -> MUST be skipped / refused
    _seed_inbox_item(owner, "continued-ask", started_at=base + 60.0, ended=False, unread=False, continued=True)
    live_ask = LiveSession(SimpleNamespace(platform=None, user_id="desktop-user", chat_id="continued-ask"), "ask-route")
    live_ask.controls = SimpleNamespace(waiting_kinds=lambda: ("approval",))
    owner.sessions["continued-ask"] = live_ask

    conn = _connection(owner)

    # 1. Unmarked session refused by inbox.settle
    with pytest.raises(AuthorityRefusal) as exc_info:
        await session_inbox.settle_items(conn, None, {"session_id": "plain-chat"})
    assert exc_info.value.reason == "not_found"

    # 2. Running cron job and continued mid-turn / ask-open chats refused by single inbox.settle
    for busy_sid in ("cron-running", "continued-adm", "continued-lease", "continued-ask"):
        with pytest.raises(AuthorityRefusal) as busy_exc:
            await session_inbox.settle_items(conn, None, {"session_id": busy_sid})
        assert busy_exc.value.reason == "session_busy", busy_sid

    # 3. mode="read" (Clear read) settles ONLY read-idle, skipping unread-idle and all 4 busy items!
    batch_res = await session_inbox.settle_items(conn, None, {"mode": "read"})
    assert batch_res["settled_ids"] == ["read-idle"]
    assert batch_res["previous_unread_ids"] == []
    assert batch_res["unread_count"] == 1

    rec_cleared = owner.persistence.sessions.get("read-idle")
    assert rec_cleared is not None and rec_cleared.settled is True and rec_cleared.pinned is False

    # 4. Single-item settle on unread-idle clears it across lineage and reports previous_unread_ids
    single_res = await session_inbox.settle_items(conn, None, {"session_id": "unread-idle"})
    assert single_res["settled_ids"] == ["unread-idle"]
    assert single_res["previous_unread_ids"] == ["unread-idle"]
    assert single_res["unread_count"] == 0

    assert owner.persistence.sessions.get("unread-idle").settled is True
    assert owner.persistence.sessions.get("unread-root").settled is True

    # 5. inbox.unsettle refuses if ANY ID lacks the inbox marker (atomic, nothing mutated!)
    with pytest.raises(AuthorityRefusal) as unmarked_exc:
        await session_inbox.unsettle_items(conn, None, {"session_ids": ["read-idle", "plain-chat"]})
    assert unmarked_exc.value.reason == "not_found"
    assert owner.persistence.sessions.get("read-idle").settled is True

    # 6. inbox.unsettle restores both items + restores unread watermark ONLY for restore_unread_ids
    undo_res = await session_inbox.unsettle_items(
        conn, None, {"session_ids": ["read-idle", "unread-idle"], "restore_unread_ids": ["unread-idle"]}
    )
    assert undo_res["unsettled_ids"] == ["read-idle", "unread-idle"]
    assert undo_res["unread_count"] == 1

    restored_read = owner.persistence.sessions.get("read-idle")
    restored_unread = owner.persistence.sessions.get("unread-idle")
    restored_root = owner.persistence.sessions.get("unread-root")
    assert restored_read.settled is False and restored_read.unsettled_at is not None
    assert restored_unread.settled is False and restored_unread.last_read_at == 0.0
    assert restored_root.settled is False and restored_root.last_read_at == 0.0

    listed_final = await session_inbox.list_items(conn, None, {})
    by_id = {item["session_id"]: item for item in listed_final["items"]}
    assert by_id["read-idle"]["unread"] is False
    assert by_id["unread-idle"]["unread"] is True


@pytest.mark.asyncio
async def test_inbox_batch_rpcs_wired_on_authority_connection_and_enforce_validation(owner):
    """AuthorityConnection dispatches inbox.read_all, inbox.settle, inbox.unsettle and validates params/perms."""
    session_inbox.invalidate_inbox_cache()
    _seed_inbox_item(owner, "rpc-item", started_at=1_700_300_000.0, unread=True)
    transport = SimpleNamespace(write=lambda frame: None, desktop_local=True)
    conn = AuthorityConnection(owner, transport, {"user_id": "desktop-user"})

    # Invalid settle params (both or neither)
    bad1 = await conn.dispatch({"id": 1, "method": "inbox.settle", "params": {}})
    assert bad1["error"]["data"]["reason"] == "invalid_params"
    bad2 = await conn.dispatch(
        {"id": 2, "method": "inbox.settle", "params": {"session_id": "rpc-item", "mode": "read"}}
    )
    assert bad2["error"]["data"]["reason"] == "invalid_params"

    # Read all via dispatch
    r_all = await conn.dispatch({"id": 3, "method": "inbox.read_all", "params": {}})
    assert r_all["result"] == {"updated_ids": ["rpc-item"], "unread_count": 0}

    # Clear read via dispatch
    r_set = await conn.dispatch({"id": 4, "method": "inbox.settle", "params": {"mode": "read"}})
    assert r_set["result"] == {"settled_ids": ["rpc-item"], "previous_unread_ids": [], "unread_count": 0}

    # Unsettle via dispatch
    r_unset = await conn.dispatch(
        {"id": 5, "method": "inbox.unsettle", "params": {"session_ids": ["rpc-item"], "restore_unread_ids": ["rpc-item"]}}
    )
    assert r_unset["result"] == {"unsettled_ids": ["rpc-item"], "unread_count": 1}

    # Permission check: read-only actor refused
    ro_conn = _connection(owner, capabilities=("session:read",))
    with pytest.raises(AuthorityRefusal) as perm_exc:
        await session_inbox.read_all_items(ro_conn, None, {})
    assert perm_exc.value.reason == "permission_denied"
