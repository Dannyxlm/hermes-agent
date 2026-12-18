"""U11 tests: Unified Inbox (`All | Chats | Scheduled`), pending-ask pinning, `_authorize_control` auth guard,
read_all non-settling invariant, Clear read guards (`skipped_ids`), and atomic Undo."""

from __future__ import annotations

import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

# Preload before home_io_guard activates (matches test_inbox_settled_and_batch.py).
import gateway.session_managed_worker as _preload_worker
from cron.inbox import INBOX_MARKER
from gateway import session_inbox
from gateway.config import Platform
from gateway.session_authority import LiveSession
from gateway.session_contract import SessionActor
from gateway.session_controls import AuthorityConnection
from gateway.session_local import commit_local_session
from gateway.session_policy import build_policy
from persistence.authority.bindings import local_session_id
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import claim_session_input
from persistence.sqlite.conversation._store.core import CANONICAL_BOT_CHAT_TITLE
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.core._fork_runtime import admit_session_input


def _connection(
    owner,
    *,
    user_id: str = "desktop-user",
    capabilities=("session:read", "session:control", "session:submit", "session:create"),
):
    assert _preload_worker is not None
    if not hasattr(owner.runner, "adapters"):
        owner.runner.adapters = {}
    actor = SessionActor(user_id, owner.profile_id, frozenset(capabilities), f"t-{user_id}")
    owner._native_legacy_transports = {**getattr(owner, "_native_legacy_transports", {}), actor.transport_id: actor}
    return SimpleNamespace(authority=owner, actor=actor, transport=SimpleNamespace(desktop_local=True))


def _seed_scheduled(
    owner,
    sid: str,
    *,
    started_at: float,
    delivered_at: float,
    unread: bool = True,
    ended: bool = True,
) -> str:
    store = owner.persistence
    cfg = {
        INBOX_MARKER: {
            "job_id": f"job-{sid}",
            "job_name": f"Scheduled {sid}",
            "delivered_at": delivered_at,
            "preview": f"Cron preview {sid}",
        }
    }
    store.sessions.create(NewSession(session_id=sid, source="cron", model="test-model", model_config=cfg))
    store.messages.append(sid, NewMessage(role="assistant", content=f"cron out {sid}", timestamp=delivered_at))
    raw_holder(store)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET started_at=?, last_activity_at=?, ended_at=?, end_reason=?, "
            "last_read_at=?, settled=0 WHERE id=?",
            (
                started_at,
                delivered_at,
                (delivered_at + 1.0) if ended else None,
                "cron_complete" if ended else None,
                0.0 if unread else (delivered_at + 100.0),
                sid,
            ),
        )
    )
    return sid


def _seed_user_chat(
    owner,
    tmp_path,
    label: str,
    *,
    user_id: str = "desktop-user",
    source: str = "gui",
    title: str = "User Chat",
    project_id: str | None = None,
    cwd: str | None = None,
    reply_at: float,
    last_read_at: float | None,
    reply_text: str = "Assistant reply body",
    pinned: bool = False,
    settled: bool = False,
    archived: bool = False,
    hidden: bool = False,
    commit_routed: bool = True,
) -> str:
    store = owner.persistence
    resolved_cwd = cwd or str(tmp_path)
    if commit_routed:
        from pathlib import Path
        Path(resolved_cwd).mkdir(parents=True, exist_ok=True)
        if not hasattr(owner.runner, "adapters"):
            owner.runner.adapters = {}
        req_id = f"req-{label}"
        sid = local_session_id(owner.profile_id, user_id, req_id)
        policy = build_policy({"source": "gui", "request_id": req_id, "toolsets": [], "cwd": resolved_cwd}, {})
        route = f"agent:main:local:dm:{sid}"
        origin = {"platform": "local", "chat_id": sid, "user_id": user_id, "chat_type": "dm", "profile": None}
        entry = {
            "session_key": route,
            "session_id": sid,
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
            "origin": origin,
            "platform": "local",
        }
        commit_local_session(
            store,
            epoch=owner.epoch,
            receipt={
                "profile_id": owner.profile_id,
                "principal_id": user_id,
                "request_id": req_id,
                "session_id": sid,
                "route": route,
                "entry": entry,
                "policy": asdict(policy),
            },
        )
        raw_holder(store)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET source=?, user_id=?, title=?, project_id=?, cwd=? WHERE id=?",
                (source, user_id, title, project_id, resolved_cwd, sid),
            )
        )
    else:
        sid = label
        store.sessions.create(
            NewSession(session_id=sid, source=source, model="test-model", user_id=user_id)
        )
        raw_holder(store)._execute_write(
            lambda conn: conn.execute("UPDATE sessions SET title=? WHERE id=?", (title, sid))
        )
    store.messages.append(sid, NewMessage(role="user", content="prompt", timestamp=reply_at - 5.0))
    if reply_text:
        store.messages.append(sid, NewMessage(role="assistant", content=reply_text, timestamp=reply_at))
    raw_holder(store)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET started_at=?, last_activity_at=?, last_read_at=?, "
            "pinned=?, settled=?, settled_at=?, archived=?, hidden=?, project_id=?, cwd=? WHERE id=?",
            (
                reply_at - 10.0,
                reply_at,
                last_read_at,
                1 if pinned else 0,
                1 if settled else 0,
                (reply_at + 1.0) if settled else None,
                1 if archived else 0,
                1 if hidden else 0,
                project_id,
                resolved_cwd,
                sid,
            ),
        )
    )
    return sid


@pytest.mark.asyncio
async def test_unified_inbox_scopes_filtering_pinning_and_legacy_default(owner, tmp_path):
    """inbox.list supports scheduled/chats/all, pins pending asks on top, excludes internal/bot/settled/archived chats,
    and preserves exact legacy wire shape when scope is omitted."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_000_000.0

    _seed_scheduled(owner, "sched-unread", started_at=base + 100, delivered_at=base + 100, unread=True)
    _seed_scheduled(owner, "sched-read", started_at=base + 50, delivered_at=base + 50, unread=False)

    # Unread user chat (newest timestamp)
    chat_unread = _seed_user_chat(
        owner, tmp_path, "chat-unread",
        title="API Debug", project_id="proj-1", cwd=str(tmp_path / "repo"),
        reply_at=base + 200, last_read_at=base + 10, reply_text="Found the **race condition** in worker.",
    )
    # Pending-ask user chat (older timestamp, already read, MUST stay pinned at top!)
    chat_ask = _seed_user_chat(
        owner, tmp_path, "chat-ask",
        title="Deploy Prod", reply_at=base + 20, last_read_at=base + 500, reply_text="Ready to deploy?",
    )
    live_ask = LiveSession(SimpleNamespace(platform=None, user_id="desktop-user", chat_id=chat_ask), "ask-route")
    live_ask.controls = SimpleNamespace(waiting_kinds=lambda: ("approval",))
    owner.sessions[chat_ask] = live_ask

    # Exclusions: read chat, untracked (NULL watermark) chat, settled chat, archived chat, Bot Chat, internal sources
    _seed_user_chat(owner, tmp_path, "chat-read", title="Already Read", reply_at=base + 300, last_read_at=base + 400)
    _seed_user_chat(owner, tmp_path, "chat-null-read", title="Untracked", reply_at=base + 310, last_read_at=None)
    _seed_user_chat(owner, tmp_path, "chat-settled", title="Settled", reply_at=base + 320, last_read_at=0.0, settled=True)
    _seed_user_chat(owner, tmp_path, "chat-archived", title="Archived", reply_at=base + 330, last_read_at=0.0, archived=True)
    _seed_user_chat(
        owner, tmp_path, "bot-chat", title=CANONICAL_BOT_CHAT_TITLE,
        reply_at=base + 340, last_read_at=0.0, hidden=True,
    )
    for internal_src in ("kanban", "tool", "oneshot", "subagent"):
        _seed_user_chat(
            owner, tmp_path, f"internal-{internal_src}", source=internal_src,
            title=f"Internal {internal_src}", reply_at=base + 350, last_read_at=0.0, commit_routed=False,
        )

    conn = _connection(owner)

    # 1. Omitted scope -> exact legacy scheduled-only shape
    legacy = await session_inbox.list_items(conn, None, {})
    assert [it["session_id"] for it in legacy["items"]] == ["sched-unread", "sched-read"]
    assert legacy["unread_count"] == 1
    assert "kind" not in legacy["items"][0]
    assert "counts" not in legacy

    # 2. scope="scheduled"
    sched = await session_inbox.list_items(conn, None, {"scope": "scheduled"})
    assert [it["session_id"] for it in sched["items"]] == ["sched-unread", "sched-read"]
    assert all(it["kind"] == "scheduled" for it in sched["items"])
    assert sched["unread_count"] == 1
    assert sched["counts"] == {"all": 4, "chats": 2, "scheduled": 2}

    # 3. scope="chats" -> pending ask pinned first, followed by unread chat
    chats = await session_inbox.list_items(conn, None, {"scope": "chats"})
    assert [it["session_id"] for it in chats["items"]] == [chat_ask, chat_unread]
    assert chats["unread_count"] == 1
    assert chats["counts"] == {"all": 4, "chats": 2, "scheduled": 2}
    assert chats["items"][0]["kind"] == "chat"
    assert chats["items"][0]["attention"]["kind"] == "approval"
    assert chats["items"][0]["attention"]["count"] == 1
    assert chats["items"][1]["title"] == "API Debug"
    assert chats["items"][1]["project_id"] == "proj-1"
    assert chats["items"][1]["cwd"] == str(tmp_path / "repo")
    assert chats["items"][1]["preview"] == "Found the race condition in worker."

    # 4. scope="all" -> pending ask pinned first, then newest activity/delivery descending across chats + scheduled
    combined = await session_inbox.list_items(conn, None, {"scope": "all"})
    assert [it["session_id"] for it in combined["items"]] == [chat_ask, chat_unread, "sched-unread", "sched-read"]
    assert combined["unread_count"] == 2
    assert combined["counts"] == {"all": 4, "chats": 2, "scheduled": 2}


@pytest.mark.asyncio
async def test_unified_inbox_chat_mutations_enforce_authorize_control(owner, tmp_path):
    """Targeting a chat in inbox.read / inbox.settle / inbox.unsettle MUST authorize via _authorize_control."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_100_000.0
    alice_chat = _seed_user_chat(
        owner, tmp_path, "alice-chat", user_id="alice", title="Alice Private",
        reply_at=base + 100, last_read_at=0.0,
    )
    # Mount as live session owned by alice so authority.authorize checks exact principal ownership.
    owner.sessions[alice_chat] = LiveSession(
        SimpleNamespace(platform=Platform.LOCAL, user_id="alice", chat_id=alice_chat), "alice-route"
    )

    alice_conn = _connection(owner, user_id="alice")
    bob_conn = _connection(owner, user_id="bob")

    # Bob is refused permission_denied on inbox.read, inbox.settle, and inbox.unsettle!
    for fn, params in (
        (session_inbox.mark_read, {"session_id": alice_chat, "read": True, "scope": "chats"}),
        (session_inbox.settle_items, {"session_id": alice_chat, "scope": "chats"}),
        (session_inbox.unsettle_items, {"session_ids": [alice_chat], "scope": "chats"}),
    ):
        with pytest.raises(AuthorityRefusal) as exc_info:
            await fn(bob_conn, None, params)
        assert exc_info.value.reason == "permission_denied"

    # Legacy scheduled scope refuses unmarked chat with not_found even for owner
    with pytest.raises(AuthorityRefusal) as sched_exc:
        await session_inbox.settle_items(alice_conn, None, {"session_id": alice_chat})
    assert sched_exc.value.reason == "not_found"

    # Alice succeeds with scope="chats"
    read_res = await session_inbox.mark_read(alice_conn, None, {"session_id": alice_chat, "read": True, "scope": "chats"})
    assert read_res == {"session_id": alice_chat, "unread": False}
    settle_res = await session_inbox.settle_items(alice_conn, None, {"session_id": alice_chat, "scope": "chats"})
    assert settle_res["settled_ids"] == [alice_chat]
    assert owner.persistence.sessions.get(alice_chat).settled is True

    undo_res = await session_inbox.unsettle_items(
        alice_conn, None, {"session_ids": [alice_chat], "restore_unread_ids": [alice_chat], "scope": "chats"}
    )
    assert undo_res["unsettled_ids"] == [alice_chat]
    restored = owner.persistence.sessions.get(alice_chat)
    assert restored.settled is False and restored.last_read_at == 0.0


@pytest.mark.asyncio
async def test_read_all_never_settles_and_clear_read_respects_pending_ask_busy_and_pinned(owner, tmp_path):
    """inbox.read_all(scope='chats'|'all') only updates read watermarks (never settles),
    and inbox.settle(mode='read') settles only read, idle, unpinned, ask-free chats while reporting skipped_ids."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_200_000.0

    _seed_scheduled(owner, "s-unread", started_at=base + 10, delivered_at=base + 10, unread=True)
    c_unread = _seed_user_chat(owner, tmp_path, "c-unread", title="Unread Chat", reply_at=base + 20, last_read_at=0.0)
    c_read_idle = _seed_user_chat(owner, tmp_path, "c-read-idle", title="Read Idle", reply_at=base + 30, last_read_at=base + 50)
    c_read_pinned = _seed_user_chat(
        owner, tmp_path, "c-read-pinned", title="Read Pinned", reply_at=base + 40, last_read_at=base + 50, pinned=True
    )
    c_read_busy = _seed_user_chat(owner, tmp_path, "c-read-busy", title="Read Busy", reply_at=base + 50, last_read_at=base + 60)
    c_read_ask = _seed_user_chat(owner, tmp_path, "c-read-ask", title="Read Ask", reply_at=base + 60, last_read_at=base + 70)
    bot_hidden = _seed_user_chat(
        owner, tmp_path, "bot-hidden", title=CANONICAL_BOT_CHAT_TITLE,
        reply_at=base + 70, last_read_at=base + 80, hidden=True,
    )

    # Mark c_read_busy mid-turn via active admission
    admit_session_input(
        raw_holder(owner.persistence),
        epoch=owner.epoch,
        principal_id="desktop-user",
        session_id=c_read_busy,
        request_id="req-busy-1",
        payload={"text": "working"},
        intent="queue",
    )
    assert isinstance(claim_session_input(raw_holder(owner.persistence), epoch=owner.epoch, session_id=c_read_busy), dict)

    # Mark c_read_ask as awaiting human approval
    live_ask = LiveSession(SimpleNamespace(platform=None, user_id="desktop-user", chat_id=c_read_ask), "ask-r2")
    live_ask.controls = SimpleNamespace(waiting_kinds=lambda: ("clarify",))
    owner.sessions[c_read_ask] = live_ask

    conn = _connection(owner)

    # Single settle refuses pending ask (pending_human_input), running chat (session_busy), and Bot Chat (not_found)
    with pytest.raises(AuthorityRefusal) as ask_exc:
        await session_inbox.settle_items(conn, None, {"session_id": c_read_ask, "scope": "chats"})
    assert ask_exc.value.reason == "pending_human_input"

    with pytest.raises(AuthorityRefusal) as busy_exc:
        await session_inbox.settle_items(conn, None, {"session_id": c_read_busy, "scope": "chats"})
    assert busy_exc.value.reason == "session_busy"

    with pytest.raises(AuthorityRefusal) as bot_exc:
        await session_inbox.settle_items(conn, None, {"session_id": bot_hidden, "scope": "chats"})
    assert bot_exc.value.reason == "not_found"

    # inbox.settle(mode="read", scope="chats") without session_ids is refused (never settles arbitrary sidebar chats)
    with pytest.raises(AuthorityRefusal) as no_ids_exc:
        await session_inbox.settle_items(conn, None, {"mode": "read", "scope": "chats"})
    assert no_ids_exc.value.reason == "invalid_params"

    # Non-inbox read sidebar chat (never passed in session_ids) MUST stay untouched by both scope="all" and scope="chats"!
    c_sidebar_only = _seed_user_chat(
        owner, tmp_path, "c-sidebar-only", title="Sidebar Read Chat", reply_at=base + 35, last_read_at=base + 50,
    )
    _seed_scheduled(owner, "s-read", started_at=base + 5, delivered_at=base + 5, unread=False)

    # inbox.settle(mode="read", scope="all") without session_ids settles ONLY read scheduled items, never sidebar chats
    cleared_sched_only = await session_inbox.settle_items(conn, None, {"mode": "read", "scope": "all"})
    assert cleared_sched_only["settled_ids"] == ["s-read"]
    assert owner.persistence.sessions.get(c_sidebar_only).settled is False
    assert owner.persistence.sessions.get(c_read_idle).settled is False

    # inbox.settle(mode="read", scope="chats", session_ids=[...]) settles ONLY c_read_idle,
    # skips pinned/busy/ask, leaves c_unread and non-requested c_sidebar_only active!
    cleared = await session_inbox.settle_items(
        conn,
        None,
        {
            "mode": "read",
            "scope": "chats",
            "session_ids": [c_read_idle, c_read_pinned, c_read_busy, c_read_ask, c_unread],
        },
    )
    assert cleared["settled_ids"] == [c_read_idle]
    assert set(cleared["skipped_ids"]) == {c_read_pinned, c_read_busy, c_read_ask}
    assert owner.persistence.sessions.get(c_read_idle).settled is True
    assert owner.persistence.sessions.get(c_read_pinned).settled is False
    assert owner.persistence.sessions.get(c_read_busy).settled is False
    assert owner.persistence.sessions.get(c_read_ask).settled is False
    assert owner.persistence.sessions.get(c_unread).settled is False
    assert owner.persistence.sessions.get(c_sidebar_only).settled is False
    assert owner.persistence.sessions.get(bot_hidden).settled is False

    # inbox.read_all(scope="chats") strictly marks c_unread read, NEVER settles, leaves scheduled item unread!
    read_chats = await session_inbox.read_all_items(conn, None, {"scope": "chats"})
    assert read_chats["updated_ids"] == [c_unread]
    assert read_chats["unread_count"] == 0
    rec_u = owner.persistence.sessions.get(c_unread)
    assert rec_u.settled is False and rec_u.last_read_at >= base + 20
    assert (await session_inbox.list_items(conn, None, {"scope": "scheduled"}))["unread_count"] == 1

    # inbox.read_all(scope="all") marks remaining scheduled item read too
    read_all = await session_inbox.read_all_items(conn, None, {"scope": "all"})
    assert read_all["updated_ids"] == ["s-unread"]
    assert read_all["unread_count"] == 0
    assert owner.persistence.sessions.get("s-unread").settled is False


@pytest.mark.asyncio
async def test_unified_inbox_rpcs_validate_through_authority_connection(owner, tmp_path):
    """AuthorityConnection validates all unified inbox RPC params & results against the canonical contract."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_300_000.0
    transport = SimpleNamespace(write=lambda frame: None, desktop_local=True)
    conn = AuthorityConnection(owner, transport, {"user_id": "desktop-user"})
    _seed_scheduled(owner, "rpc-sched", started_at=base + 10, delivered_at=base + 10, unread=True)
    rpc_chat = _seed_user_chat(
        owner, tmp_path, "rpc-chat", user_id=conn.actor.subject, title="RPC Chat", reply_at=base + 20, last_read_at=0.0
    )

    listed = await conn.dispatch({"id": 1, "method": "inbox.list", "params": {"scope": "all", "limit": 50}})
    assert "result" in listed, listed
    assert [it["session_id"] for it in listed["result"]["items"]] == [rpc_chat, "rpc-sched"]
    assert listed["result"]["counts"] == {"all": 2, "chats": 1, "scheduled": 1}

    # Mark all read across all scope
    r_all = await conn.dispatch({"id": 2, "method": "inbox.read_all", "params": {"scope": "all"}})
    assert set(r_all["result"]["updated_ids"]) == {"rpc-sched", rpc_chat}
    assert r_all["result"]["unread_count"] == 0

    # Clear read scoped to explicit visible session_ids settles both atomically
    r_set = await conn.dispatch({
        "id": 3,
        "method": "inbox.settle",
        "params": {"mode": "read", "scope": "all", "session_ids": [rpc_chat, "rpc-sched"]},
    })
    assert set(r_set["result"]["settled_ids"]) == {rpc_chat, "rpc-sched"}
    assert r_set["result"]["skipped_ids"] == []

    # Undo both (mixed scheduled + chat) in one inbox.unsettle(scope="all") call
    r_undo = await conn.dispatch({
        "id": 4,
        "method": "inbox.unsettle",
        "params": {
            "session_ids": [rpc_chat, "rpc-sched"],
            "restore_unread_ids": [rpc_chat],
            "scope": "all",
        },
    })
    assert set(r_undo["result"]["unsettled_ids"]) == {rpc_chat, "rpc-sched"}
    assert r_undo["result"]["unread_count"] == 1


@pytest.mark.asyncio
async def test_inbox_list_gates_chats_per_actor_in_multi_login_profile(owner, tmp_path):
    """P1-3: bob must never see alice's cold or live local chats in inbox.list(scope='chats'|'all') or counts."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_400_000.0
    alice_cold = _seed_user_chat(
        owner, tmp_path, "alice-cold", user_id="alice", title="Alice Cold", reply_at=base + 10, last_read_at=0.0,
    )
    alice_live = _seed_user_chat(
        owner, tmp_path, "alice-live", user_id="alice", title="Alice Live", reply_at=base + 20, last_read_at=base + 50,
    )
    live_ask = LiveSession(SimpleNamespace(platform=Platform.LOCAL, user_id="alice", chat_id=alice_live), "alice-r")
    live_ask.controls = SimpleNamespace(waiting_kinds=lambda: ("approval",))
    owner.sessions[alice_live] = live_ask
    bob_cold = _seed_user_chat(
        owner, tmp_path, "bob-cold", user_id="bob", title="Bob Cold", reply_at=base + 30, last_read_at=0.0,
    )

    alice_conn = _connection(owner, user_id="alice")
    bob_conn = _connection(owner, user_id="bob")

    bob_chats = await session_inbox.list_items(bob_conn, None, {"scope": "chats"})
    assert [it["session_id"] for it in bob_chats["items"]] == [bob_cold]
    assert bob_chats["unread_count"] == 1
    assert bob_chats["counts"] == {"all": 1, "chats": 1, "scheduled": 0}

    bob_all = await session_inbox.list_items(bob_conn, None, {"scope": "all"})
    assert [it["session_id"] for it in bob_all["items"]] == [bob_cold]
    assert bob_all["unread_count"] == 1

    alice_chats = await session_inbox.list_items(alice_conn, None, {"scope": "chats"})
    assert [it["session_id"] for it in alice_chats["items"]] == [alice_live, alice_cold]
    assert alice_chats["unread_count"] == 1
    assert alice_chats["counts"] == {"all": 2, "chats": 2, "scheduled": 0}


@pytest.mark.asyncio
async def test_batch_inbox_ops_never_hydrate_cold_sessions_or_publish_off_loop(owner, tmp_path, monkeypatch):
    """P1-5: inbox.list / read_all / settle / unsettle must authorize cold chats without restoring or publishing."""
    from gateway import session_local_recovery

    session_inbox.invalidate_inbox_cache()
    base = 1_710_500_000.0
    c1 = _seed_user_chat(owner, tmp_path, "cold-1", title="Cold 1", reply_at=base + 10, last_read_at=0.0)
    c2 = _seed_user_chat(owner, tmp_path, "cold-2", title="Cold 2", reply_at=base + 20, last_read_at=base + 50)
    assert owner.sessions == {}

    restore_calls: list[str] = []
    publish_calls: list[str] = []
    monkeypatch.setattr(
        session_local_recovery,
        "restore_local_session",
        lambda *_a, **_k: restore_calls.append("restore"),
    )
    monkeypatch.setattr(
        session_local_recovery,
        "publish_local_session",
        lambda *_a, **_k: publish_calls.append("publish"),
    )

    conn = _connection(owner)
    listed = await session_inbox.list_items(conn, None, {"scope": "all"})
    assert [it["session_id"] for it in listed["items"]] == [c1]
    await session_inbox.read_all_items(conn, None, {"scope": "all"})
    settled = await session_inbox.settle_items(conn, None, {"mode": "read", "scope": "chats", "session_ids": [c1, c2]})
    assert set(settled["settled_ids"]) == {c1, c2}
    unsettled = await session_inbox.unsettle_items(conn, None, {"session_ids": [c1, c2], "scope": "all"})
    assert set(unsettled["unsettled_ids"]) == {c1, c2}

    assert restore_calls == []
    assert publish_calls == []
    assert owner.sessions == {}


@pytest.mark.asyncio
async def test_single_done_on_pinned_chat_restores_pin_on_undo_and_excludes_delegates(owner, tmp_path):
    """Fixes 7 & 8: Undo restores pinned=1 after single Done on a pinned chat, and _delegate_from rows are excluded."""
    session_inbox.invalidate_inbox_cache()
    base = 1_710_600_000.0
    pinned_chat = _seed_user_chat(
        owner, tmp_path, "pinned-unread", title="Pinned Chat", reply_at=base + 10, last_read_at=0.0, pinned=True,
    )
    delegate_chat = _seed_user_chat(
        owner, tmp_path, "delegate-desktop", source="desktop", title="Delegated Child",
        reply_at=base + 20, last_read_at=0.0,
    )
    raw_holder(owner.persistence)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET model_config = ? WHERE id = ?",
            (json.dumps({"_delegate_from": "parent-1"}), delegate_chat),
        )
    )

    conn = _connection(owner)

    # Delegated child is excluded from list and refused on settle
    chats = await session_inbox.list_items(conn, None, {"scope": "chats"})
    assert [it["session_id"] for it in chats["items"]] == [pinned_chat]
    with pytest.raises(AuthorityRefusal) as del_exc:
        await session_inbox.settle_items(conn, None, {"session_id": delegate_chat, "scope": "chats"})
    assert del_exc.value.reason == "not_found"

    # Single Done on pinned chat clears pin and returns previous_pinned_ids
    settled = await session_inbox.settle_items(conn, None, {"session_id": pinned_chat, "scope": "chats"})
    assert settled["settled_ids"] == [pinned_chat]
    assert settled["previous_unread_ids"] == [pinned_chat]
    assert settled["previous_pinned_ids"] == [pinned_chat]
    after_done = owner.persistence.sessions.get(pinned_chat)
    assert after_done.settled is True and after_done.pinned is False

    # Undo restores settled=0, pinned=1, and unread watermark
    undone = await session_inbox.unsettle_items(
        conn,
        None,
        {
            "session_ids": [pinned_chat],
            "restore_unread_ids": settled["previous_unread_ids"],
            "restore_pinned_ids": settled["previous_pinned_ids"],
            "scope": "chats",
        },
    )
    assert undone["unsettled_ids"] == [pinned_chat]
    after_undo = owner.persistence.sessions.get(pinned_chat)
    assert after_undo.settled is False and after_undo.pinned is True and after_undo.last_read_at == 0.0
