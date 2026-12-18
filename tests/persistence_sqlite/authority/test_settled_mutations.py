"""U2 tests: Sidebar settled mutations, require_idle guards, authority queued settle, auto-unsettle, ask disarm, and thread:* cascade."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from persistence.authority import runtime as rt
from persistence.core.errors import AuthorityRefusal
from persistence.core.identity import SessionId
from persistence.sqlite.authority._settle import (
    format_admission_fence,
    format_lease_fence,
    should_reopen_settled_admission,
)
from persistence.sqlite.conversation._store.core import CANONICAL_BOT_CHAT_TITLE
from tests.persistence_sqlite.authority.test_binding_local import seed as seed_store

PRINCIPAL = "user-1"


def _mutate(
    store: Any,
    command: Any,
    *,
    session_id: str,
    request_id: str = "req-1",
    expected_revision: int = 0,
    epoch: int = 1,
    **kwargs: Any,
) -> rt.MutationOutcome:
    return store.runtime.mutate(
        epoch,
        principal_id=PRINCIPAL,
        session_id=session_id,
        request_id=request_id,
        expected_revision=expected_revision,
        command=command,
        owner=None,
        **kwargs,
    )


def _row(store: Any, session_id: str) -> dict[str, Any]:
    with sqlite3.connect(store.store_path) as conn:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        assert r is not None
        return dict(r)


def _live_holder() -> str:
    return f"pid={os.getpid()}:turn=test-turn"


# ── Idle settle, Undo, idempotent retry, Bot Chat protection, archive clear ──


def test_idle_settle_clears_pin_stamps_read_and_supports_atomic_undo(store):
    seed_store(store, lambda db: db.create_session("s-1", source="gui"))
    _mutate(store, rt.Sidebar(pinned=True, unread=True), session_id="s-1", request_id="r-pin", expected_revision=0)

    before = _row(store, "s-1")
    assert before["pinned"] == 1
    assert before["last_read_at"] == 0.0

    outcome = _mutate(store, rt.Sidebar(settled=True), session_id="s-1", request_id="r-settle", expected_revision=1)
    assert outcome.result["settled"] is True
    assert outcome.result["settled_at"] > 0
    assert outcome.result["pinned"] is False
    assert outcome.result["unread"] is False
    assert outcome.result["settle_after_run"] is False
    assert outcome.result["previous_pinned"] is True
    assert outcome.result["previous_last_read_at"] == 0.0

    after = _row(store, "s-1")
    assert after["settled"] == 1
    assert after["settled_at"] == outcome.result["settled_at"]
    assert after["pinned"] == 0
    assert after["last_read_at"] >= after["settled_at"]
    assert after["settle_after_run"] is None

    # Idempotent short-circuit with a NEW request_id must not clobber settled_at or previous_pinned.
    retry_new_req = _mutate(
        store,
        rt.Sidebar(settled=True),
        session_id="s-1",
        request_id="r-settle-lost-response-retry",
        expected_revision=after["runtime_revision"],
    )
    assert retry_new_req.result["already_settled"] is True
    assert retry_new_req.result["settled_at"] == after["settled_at"]
    assert retry_new_req.result["previous_pinned"] is False

    # Atomic Undo restores settled=False, pinned=True, unread=True in one sidebar write.
    after2 = _row(store, "s-1")
    undo = _mutate(
        store,
        rt.Sidebar(settled=False, pinned=True, unread=True),
        session_id="s-1",
        request_id="r-undo",
        expected_revision=after2["runtime_revision"],
    )
    assert undo.result["settled"] is False
    assert undo.result["settled_at"] is None
    assert undo.result["unsettled_at"] > 0
    restored = _row(store, "s-1")
    assert restored["settled"] == 0
    assert restored["settled_at"] is None
    assert restored["unsettled_at"] == undo.result["unsettled_at"]
    assert restored["pinned"] == 1
    assert restored["last_read_at"] == 0.0


def test_canonical_bot_chat_refuses_settle_and_archive_clears_settled(store):
    def _seed(db: Any) -> None:
        db.create_session("s-bot", source="gui", title=CANONICAL_BOT_CHAT_TITLE)
        db._execute_write(lambda conn: conn.execute("UPDATE sessions SET hidden = 1 WHERE id = 's-bot'"))
        db.create_session("s-normal", source="gui")

    seed_store(store, _seed)

    with pytest.raises(AuthorityRefusal, match="^bot_chat_protected$"):
        _mutate(store, rt.Sidebar(settled=True), session_id="s-bot", request_id="r-bot-1", expected_revision=0)

    with pytest.raises(AuthorityRefusal, match="^bot_chat_protected$"):
        _mutate(store, rt.Sidebar(when_done=True), session_id="s-bot", request_id="r-bot-2", expected_revision=0)

    # Settle normal chat, then archive via sidebar -> archived clears settled & unarchive restores Active.
    _mutate(store, rt.Sidebar(settled=True), session_id="s-normal", request_id="r-s1", expected_revision=0)
    assert _row(store, "s-normal")["settled"] == 1

    rev = _row(store, "s-normal")["runtime_revision"]
    _mutate(store, rt.Sidebar(archived=True), session_id="s-normal", request_id="r-arch", expected_revision=rev)
    archived_row = _row(store, "s-normal")
    assert archived_row["archived"] == 1
    assert archived_row["settled"] == 0
    assert archived_row["settled_at"] is None
    assert archived_row["settle_after_run"] is None

    # Cannot settle an archived session directly.
    with pytest.raises(AuthorityRefusal, match="^invalid_params$"):
        _mutate(
            store,
            rt.Sidebar(settled=True),
            session_id="s-normal",
            request_id="r-settle-archived",
            expected_revision=archived_row["runtime_revision"],
        )

    # Unarchive restores to Active (settled=0).
    _mutate(
        store,
        rt.Sidebar(archived=False),
        session_id="s-normal",
        request_id="r-unarch",
        expected_revision=archived_row["runtime_revision"],
    )
    restored = _row(store, "s-normal")
    assert restored["archived"] == 0
    assert restored["settled"] == 0


def test_sidebar_validation_rejects_contradictory_settle_payloads():
    for bad in (
        {"archived": True, "settled": True},
        {"archived": True, "when_done": True},
        {"settled": False, "when_done": True},
        {"settled": False, "settle_after_run": True},
        {"settled": True, "pinned": True},
        {"settled": True, "unread": True},
        {"cascade_children": True},
        {"when_done": False},
    ):
        with pytest.raises(AuthorityRefusal, match="^invalid_params$"):
            rt.parse_mutation("sidebar", bad)

    # Valid standalone / combined forms.
    assert rt.parse_mutation("sidebar", {"when_done": True}) == rt.Sidebar(when_done=True)
    assert rt.parse_mutation("sidebar", {"settle_after_run": False}) == rt.Sidebar(settle_after_run=False)
    assert rt.parse_mutation("sidebar", {"settled": True, "cascade_children": True}) == rt.Sidebar(
        settled=True, cascade_children=True,
    )


# ── require_idle & queued settle (authority path + compression survival) ─────


def test_authority_queued_settle_fires_on_clean_completion_and_survives_compression(store):
    seed_store(store, lambda db: db.create_session("s-run", source="gui"))

    adm, created = store.admissions.admit(
        epoch=1, principal_id=PRINCIPAL, session_id="s-run", request_id="turn-1", payload={"text": "go"},
    )
    assert created is True
    claimed = store.admissions.claim(epoch=1, session_id="s-run")
    assert claimed is not None and claimed.admission_id == adm.admission_id
    gen = claimed.generation
    assert gen is not None

    # Immediate settle while running refuses session_busy.
    rev = _row(store, "s-run")["runtime_revision"]
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        _mutate(store, rt.Sidebar(settled=True), session_id="s-run", request_id="r-imm", expected_revision=rev)

    # when_done=True arms the adm:<gen>:<admission_id> fence!
    armed = _mutate(store, rt.Sidebar(when_done=True), session_id="s-run", request_id="r-arm", expected_revision=rev)
    assert armed.result["settled"] is False
    assert armed.result["settle_after_run"] is True
    expected_fence = format_admission_fence(gen, adm.admission_id)
    assert _row(store, "s-run")["settle_after_run"] == expected_fence

    # Simulate mid-run compression: publish_compression_child copies settle_after_run onto child tip!
    from persistence.sqlite.conversation._store.compression import publish_compression_child

    publish_compression_child(
        store.holder(),
        parent_session_id="s-run",
        child_session_id="s-run-c1",
        source="gui",
        messages=[{"role": "user", "content": "compressed mid-turn"}],
        require_compression_lease=False,
    )
    assert _row(store, "s-run-c1")["settle_after_run"] == expected_fence

    # Clean completion inside settle_session_input settles BOTH parent and compressed child tip atomically!
    store.admissions.settle(
        epoch=1,
        admission_id=adm.admission_id,
        generation=gen,
        outcome="completed",
        result={"result": {"final_response": "done", "messages": []}, "usage": {}},
    )
    parent = _row(store, "s-run")
    child = _row(store, "s-run-c1")
    assert parent["settled"] == 1
    assert parent["settle_after_run"] is None
    assert parent["pinned"] == 0
    assert parent["last_read_at"] >= parent["settled_at"]
    assert child["settled"] == 1
    assert child["settle_after_run"] is None
    assert child["settled_at"] == parent["settled_at"]


def test_authority_queued_settle_disarms_on_failure_interrupt_unknown_cancel_and_queued_followup(store):
    seed_store(
        store,
        lambda db: [db.create_session(sid, source="gui") for sid in ("s-fail", "s-q", "s-unk", "s-rec", "s-dis")],
    )

    # 1. Failed turn clears fence and does NOT settle (and reopens if previously settled).
    adm, _ = store.admissions.admit(
        epoch=1, principal_id=PRINCIPAL, session_id="s-fail", request_id="t-fail", payload={"text": "hi"},
    )
    claimed = store.admissions.claim(epoch=1, session_id="s-fail")
    rev = _row(store, "s-fail")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-fail", request_id="r-arm-f", expected_revision=rev)
    assert _row(store, "s-fail")["settle_after_run"] is not None
    store.admissions.settle(epoch=1, admission_id=adm.admission_id, generation=claimed.generation, outcome="failed")
    assert _row(store, "s-fail")["settled"] == 0
    assert _row(store, "s-fail")["settle_after_run"] is None

    # 2. Queued follow-up prevents settling at first turn's completion and clears stale fence.
    adm1, _ = store.admissions.admit(
        epoch=1, principal_id=PRINCIPAL, session_id="s-q", request_id="t-q1", payload={"text": "1"},
    )
    claimed1 = store.admissions.claim(epoch=1, session_id="s-q")
    rev = _row(store, "s-q")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-q", request_id="r-arm-q", expected_revision=rev)
    # Quiet automation queued behind it (doesn't reopen on admit, but blocks clean idle settle!).
    store.admissions.admit(
        epoch=1, principal_id="cron-owner", session_id="s-q", request_id="cron:j1:e1", payload={"text": "cron"},
    )
    store.admissions.settle(epoch=1, admission_id=adm1.admission_id, generation=claimed1.generation, outcome="completed")
    assert _row(store, "s-q")["settled"] == 0
    assert _row(store, "s-q")["settle_after_run"] is None

    # 3. _mark_unknown clears settle_after_run; unknown blocks both settled=True and when_done=True.
    adm_u, _ = store.admissions.admit(
        epoch=1, principal_id=PRINCIPAL, session_id="s-unk", request_id="t-u1", payload={"text": "u"},
    )
    claimed_u = store.admissions.claim(epoch=1, session_id="s-unk")
    rev = _row(store, "s-unk")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-unk", request_id="r-arm-u", expected_revision=rev)
    assert _row(store, "s-unk")["settle_after_run"] is not None
    store.admissions.mark_unknown(epoch=1, admission_id=adm_u.admission_id, generation=claimed_u.generation)
    assert _row(store, "s-unk")["settle_after_run"] is None
    rev2 = _row(store, "s-unk")["runtime_revision"]
    with pytest.raises(AuthorityRefusal, match="^unknown_execution$"):
        _mutate(store, rt.Sidebar(when_done=True), session_id="s-unk", request_id="r-arm-u2", expected_revision=rev2)

    # 4. recover_session_inputs (new epoch) clears settle_after_run for all started sessions turning unknown.
    store.admissions.admit(
        epoch=1, principal_id=PRINCIPAL, session_id="s-rec", request_id="t-r1", payload={"text": "r"},
    )
    store.admissions.claim(epoch=1, session_id="s-rec")
    rev = _row(store, "s-rec")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-rec", request_id="r-arm-r", expected_revision=rev)
    assert _row(store, "s-rec")["settle_after_run"] is not None
    new_epoch = store.runtime.begin_epoch(instance_id="inst-2")
    assert store.admissions.recover(epoch=new_epoch) >= 1
    assert _row(store, "s-rec")["settle_after_run"] is None

    # 5. Manual disarm (settle_after_run=False) clears armed fence.
    store.admissions.admit(
        epoch=new_epoch, principal_id=PRINCIPAL, session_id="s-dis", request_id="t-d1", payload={"text": "d"},
    )
    store.admissions.claim(epoch=new_epoch, session_id="s-dis")
    rev = _row(store, "s-dis")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-dis", request_id="r-arm-d", expected_revision=rev, epoch=new_epoch)
    assert _row(store, "s-dis")["settle_after_run"] is not None
    rev2 = _row(store, "s-dis")["runtime_revision"]
    disarmed = _mutate(
        store, rt.Sidebar(settle_after_run=False), session_id="s-dis", request_id="r-dis-d", expected_revision=rev2, epoch=new_epoch,
    )
    assert disarmed.result["settle_after_run"] is False
    assert _row(store, "s-dis")["settle_after_run"] is None


# ── Exact admission auto-unsettle truth table (R6 / KTD6) ────────────────────


@pytest.mark.parametrize(
    ("principal_id", "request_id", "payload", "expected"),
    [
        # Rule 1: thread_update: ALWAYS reopens, even with internal_notification / local_automation_v1!
        ("uid:501", "thread_update:child-1:rev-2", {"display_kind": "internal_notification"}, True),
        ("automation:sess-1", "thread_update:child-2", {"local_automation_v1": {"owner": "s"}}, True),
        ("local_automation_v1", "thread_update:child-3", None, True),
        # Rule 2: Quiet automation stays settled.
        ("cron-owner", "cron:job-1:exec-1", {"text": "tick"}, False),
        ("local_automation_v1", "heartbeat:1", {"text": "hb"}, False),
        ("automation:sess-1", "loop-tick:1", {"text": "loop", "local_automation_v1": {"owner": "s"}}, False),
        ("uid:501", "automation:quiet-1", {"text": "auto"}, False),
        ("uid:501", "req-hb", {"native_text_v1": {"automation": {"kind": "heartbeat"}}}, False),
        # Rule 3: All human / conversational / thread follow-ups reopen.
        ("uid:501", "gui-msg-1", {"text": "hello"}, True),
        ("telegram:12345", "tg-msg-1", {"text": "hi"}, True),
        ("api", "api-req-1", {"text": "hi"}, True),
        ("uid:501", "thread-follow-1", {"text": "next task"}, True),
    ],
)
def test_auto_unsettle_truth_table(principal_id, request_id, payload, expected):
    assert should_reopen_settled_admission(principal_id=principal_id, request_id=request_id, payload=payload) is expected


def test_admit_session_input_reopens_human_and_thread_update_but_keeps_quiet_automation_settled(store):
    seed_store(store, lambda db: db.create_session("s-auto", source="gui"))
    _mutate(store, rt.Sidebar(settled=True), session_id="s-auto", request_id="r-settle", expected_revision=0)
    assert _row(store, "s-auto")["settled"] == 1

    # Quiet cron/automation admission keeps settled=1.
    adm_q, _ = store.admissions.admit(
        epoch=1, principal_id="cron-owner", session_id="s-auto", request_id="cron:job:1", payload={"text": "tick"},
    )
    assert _row(store, "s-auto")["settled"] == 1
    claimed = store.admissions.claim(epoch=1, session_id="s-auto")
    store.admissions.settle(epoch=1, admission_id=adm_q.admission_id, generation=claimed.generation, outcome="completed")
    assert _row(store, "s-auto")["settled"] == 1

    # Quiet automation that FAILS reopens settled=0!
    adm_f, _ = store.admissions.admit(
        epoch=1, principal_id="local_automation_v1", session_id="s-auto", request_id="automation:hb:2", payload={"text": "hb"},
    )
    assert _row(store, "s-auto")["settled"] == 1
    claimed_f = store.admissions.claim(epoch=1, session_id="s-auto")
    store.admissions.settle(epoch=1, admission_id=adm_f.admission_id, generation=claimed_f.generation, outcome="failed")
    assert _row(store, "s-auto")["settled"] == 0

    # Re-settle, then thread_update: wake reopens immediately on admit!
    rev = _row(store, "s-auto")["runtime_revision"]
    _mutate(store, rt.Sidebar(settled=True), session_id="s-auto", request_id="r-settle-2", expected_revision=rev)
    assert _row(store, "s-auto")["settled"] == 1
    store.admissions.admit(
        epoch=1,
        principal_id="automation:s-auto",
        session_id="s-auto",
        request_id="thread_update:worker-1:done",
        payload={"text": "worker done", "display_kind": "internal_notification"},
    )
    assert _row(store, "s-auto")["settled"] == 0
    assert _row(store, "s-auto")["settled_at"] is None


# ── Sidecar turn-lease fencing & conditional commit ──────────────────────────


def test_sidecar_turn_lease_arming_and_conditional_commit(store):
    seed_store(store, lambda db: db.create_session("s-lease", source="gui"))
    holder = _live_holder()
    assert store.coordination.try_acquire_turn_lease(session_id=SessionId("s-lease"), holder=holder, ttl_seconds=120.0)
    info = store.coordination.turn_lease_info(session_id=SessionId("s-lease"), holder=holder)
    assert info is not None
    acquired_at, _expires = info

    # Immediate settle while lease is held refuses session_busy.
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        _mutate(store, rt.Sidebar(settled=True), session_id="s-lease", request_id="r-l-imm", expected_revision=0)

    # when_done=True arms lease:<holder>:<acquired_at> read inside the arming transaction!
    armed = _mutate(store, rt.Sidebar(when_done=True), session_id="s-lease", request_id="r-l-arm", expected_revision=0)
    assert armed.result["settle_after_run"] is True
    assert _row(store, "s-lease")["settle_after_run"] == format_lease_fence(holder, acquired_at)

    # Wrong fence / wrong acquired_at does NOT fire.
    assert not store.coordination.finalize_sidecar_settle_after_run(
        session_id=SessionId("s-lease"), holder=holder, acquired_at=acquired_at + 1.0, clean=True,
    )
    assert _row(store, "s-lease")["settled"] == 0

    # Matching held lease row fires atomically BEFORE release!
    assert store.coordination.finalize_sidecar_settle_after_run(
        session_id=SessionId("s-lease"), holder=holder, acquired_at=acquired_at, clean=True,
    )
    row = _row(store, "s-lease")
    assert row["settled"] == 1
    assert row["settled_at"] > 0
    assert row["settle_after_run"] is None
    assert row["last_read_at"] >= row["settled_at"]
    store.coordination.release_turn_lease(session_id=SessionId("s-lease"), holder=holder)


def test_sidecar_finalize_does_not_fire_after_lease_released(store):
    seed_store(store, lambda db: db.create_session("s-stale", source="gui"))
    holder = _live_holder()
    assert store.coordination.try_acquire_turn_lease(session_id=SessionId("s-stale"), holder=holder, ttl_seconds=120.0)
    acquired_at, _ = store.coordination.turn_lease_info(session_id=SessionId("s-stale"), holder=holder)
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-stale", request_id="r-st-arm", expected_revision=0)

    # Lease released BEFORE finalize -> conditional JOIN on session_turn_leases MUST NOT settle!
    store.coordination.release_turn_lease(session_id=SessionId("s-stale"), holder=holder)
    assert not store.coordination.finalize_sidecar_settle_after_run(
        session_id=SessionId("s-stale"), holder=holder, acquired_at=acquired_at, clean=True,
    )
    assert _row(store, "s-stale")["settled"] == 0
    assert _row(store, "s-stale")["settle_after_run"] is None


# ── Parent-child thread:* cascade (same-profile atomic + cross-profile list) ─


def test_parent_settle_cascades_eligible_same_profile_thread_children_and_lists_cross_profile(store):
    now = time.time()
    own_prof = store.scope.name or "default"

    def _seed(db: Any) -> None:
        for sid in ("parent", "c-idle", "c-pinned", "c-busy", "c-helper"):
            db.create_session(sid, source="gui")
        db._execute_write(lambda conn: conn.execute("UPDATE sessions SET pinned = 1 WHERE id = 'c-pinned'"))

        def _insert_launches(conn):
            for lid, kind, cprof, csid in (
                ("thread:lane-1", "lane", own_prof, "c-idle"),
                ("thread:lane-2", "lane", own_prof, "c-pinned"),
                ("thread:lane-3", "lane", own_prof, "c-busy"),
                ("thread:teammate-1", "teammate", "matisse", "c-remote-1"),
                ("helper:non-thread", "helper", own_prof, "c-helper"),
            ):
                conn.execute(
                    "INSERT INTO work_launches "
                    "(launch_id, kind, launcher_profile, launcher_session_id, child_profile, child_session_id, created_at) "
                    "VALUES (?, ?, ?, 'parent', ?, ?, ?)",
                    (lid, kind, own_prof, cprof, csid, now),
                )

        db._execute_write(_insert_launches)

    seed_store(store, _seed)
    # Mark c-busy as actively running via admission.
    store.admissions.admit(epoch=1, principal_id=PRINCIPAL, session_id="c-busy", request_id="busy-1", payload={"text": "run"})
    store.admissions.claim(epoch=1, session_id="c-busy")

    outcome = _mutate(
        store,
        rt.Sidebar(settled=True, cascade_children=True),
        session_id="parent",
        request_id="r-cascade",
        expected_revision=0,
    )
    assert outcome.result["settled"] is True
    assert [t["session_id"] for t in outcome.result["cascaded_targets"]] == ["c-idle"]
    assert outcome.result["pending_cross_profile_children"] == [{"profile": "matisse", "session_id": "c-remote-1"}]

    assert _row(store, "parent")["settled"] == 1
    assert _row(store, "c-idle")["settled"] == 1
    assert _row(store, "c-idle")["last_read_at"] >= _row(store, "c-idle")["settled_at"]
    # Pinned, busy, and non-thread:* helper children are NOT settled.
    assert _row(store, "c-pinned")["settled"] == 0
    assert _row(store, "c-busy")["settled"] == 0
    assert _row(store, "c-helper")["settled"] == 0


# ── Ask-open disarm via gateway/session_prompt_hooks ─────────────────────────


def test_gateway_prompt_hook_disarms_settled_and_armed_off_stream_lock(store):
    from gateway import session_prompt_hooks

    seed_store(store, lambda db: db.create_session("s-ask", source="gui"))
    _mutate(store, rt.Sidebar(settled=True), session_id="s-ask", request_id="r-ask-s", expected_revision=0)
    assert _row(store, "s-ask")["settled"] == 1

    # Direct dispatch (the exact worker-thread path off event_stream.lock) clears settled=0.
    fake_authority = SimpleNamespace(persistence=store, profile_id=store.scope.name or "default", home=store.scope.profile_dir)
    session_prompt_hooks._disarm_settled_for_ask(fake_authority, "s-ask")
    assert _row(store, "s-ask")["settled"] == 0
    assert _row(store, "s-ask")["settled_at"] is None
    assert _row(store, "s-ask")["settle_after_run"] is None

    # Also clears armed settle_after_run when running.
    adm, _ = store.admissions.admit(epoch=1, principal_id=PRINCIPAL, session_id="s-ask", request_id="t-ask", payload={"text": "x"})
    store.admissions.claim(epoch=1, session_id="s-ask")
    rev = _row(store, "s-ask")["runtime_revision"]
    _mutate(store, rt.Sidebar(when_done=True), session_id="s-ask", request_id="r-ask-arm", expected_revision=rev)
    assert _row(store, "s-ask")["settle_after_run"] is not None

    session_prompt_hooks._disarm_settled_for_ask(fake_authority, "s-ask")
    assert _row(store, "s-ask")["settle_after_run"] is None
    assert adm.admission_id  # keep reference alive


def test_gateway_mutation_live_guard_blocks_settle_when_human_ask_open(store):
    from gateway.session_mutations import _has_open_human_ask
    from gateway.session_pending_controls import PendingControls

    class _FakeEvents:
        def __init__(self):
            self.lock = threading.Lock()
            self.published = []

        def publish(self, sid, payload, *, event_type):
            self.published.append((sid, event_type, payload))

    events = _FakeEvents()
    controls = PendingControls(events)
    controls.pending["p-1"] = (SimpleNamespace(event=threading.Event()), {"kind": "clarify", "prompt_id": "p-1"})
    live = SimpleNamespace(controls=controls, event_stream=events)
    authority = SimpleNamespace(sessions={"s-open-ask": live})
    ref = SimpleNamespace(session_id="s-open-ask")

    assert _has_open_human_ask(authority, ref, ref) is True
    # Answering the clarify event unblocks!
    controls.pending["p-1"][0].event.set()
    assert _has_open_human_ask(authority, ref, ref) is False
