"""An identified ``prompt.submit`` on the legacy bridge runs at most once, answers in time, and leaves a durable receipt.

Real: the store, ``prompt.submit`` and ``prompt.submission_receipt``, the legacy socket (``handle_ws``), the
attachment operations, and the owner (``SessionAuthority`` + ``AuthorityConnection``) of the forwarding cases.
Replaced: the agent's turn (recorded instead of run) and the owner's discovery and dial.
"""

import asyncio
import contextlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject
from persistence.authority.runtime import SubmissionKey
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.tui_gateway.test_attachment_operations import call, upload
from tests.tui_gateway.test_legacy_submit_forwards_to_owner import _legacy, _owner, _OwnerClient
from tests.tui_gateway.test_ws_read_lane import Socket, _close
from tests.waiting import async_wait_until, wait_until
from tui_gateway import owner_forward, server, submission_gate, submission_receipts
from tui_gateway import ws as ws_mod
from tui_gateway.attachment_operations import AttachmentOperations
from tui_gateway.turn_marker import record_turn_start

pytest_plugins = ["tests.tui_gateway.test_attachment_operations", "tests.tui_gateway.test_attachment_operation_admission"]

SID = "phone-sub-1"
GATE_S = 10.0  # a gate nobody releases fails the test instead of hanging it


class Bridge:
    def __init__(self, monkeypatch, db):
        self.monkeypatch, self.db = monkeypatch, db
        self.sid, self.key, self.turns, self.emitted = _legacy(monkeypatch, db)

    @property
    def session(self):
        return server._sessions[self.sid]

    def rpc(self, method, transport=None, **params):
        token = server.bind_transport(transport)
        try:
            return server.handle_request({"id": "r", "method": method, "params": params})
        finally:
            server.reset_transport(token)

    def submit(self, text="hello", submission_id=SID, **params):
        return self.rpc("prompt.submit", session_id=self.sid, text=text, submission_id=submission_id, **params)

    def receipt(self, submission_id=SID, **params):
        return self.rpc("prompt.submission_receipt", submission_id=submission_id, **params)["result"]

    def row(self, principal="local-owner"):
        return self.db.runtime.submission(SubmissionKey(principal, "default", SID))

    def store_row(self, writer="4194304:1.0:gone", **changes):
        """A receipt another (dead) backend left behind."""
        self.db.runtime.claim_submission(SubmissionKey("local-owner", "default", SID), {
            "session_id": self.key, "lineage_root_id": self.key, "staged_op_ids": [], "state": "accepting",
            "content_digest": submission_receipts.content_digest("hello", None), "writer_boot_id": writer, **changes})

    def user_rows(self):
        return [m["content"] for m in conversation(self.db, self.key) if m["role"] == "user"]

    def restart(self):
        """Another backend process on the same store: no live sessions, another boot id."""
        server._sessions.pop(self.sid, None)
        self.monkeypatch.setattr(submission_receipts, "boot_id", lambda: "4194303:2.0:next")


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_ensure_skin_watcher", lambda: None)
    monkeypatch.setattr(server, "_ensure_lease_watcher", lambda: None)
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)
    with open_persistence(profile_scope(home=tmp_path)) as db:
        rig = Bridge(monkeypatch, db)
        yield rig
        server._sessions.pop(rig.sid, None)


def _owned_by_a_running_turn(monkeypatch, bridge):
    """The gateway runs a Bot Chat turn on the chat, and its authority takes this host's own dials."""
    seed_session(bridge.db, bridge.key, "test")
    epoch = bridge.db.runtime.begin_epoch(instance_id="gateway")
    bridge.db.admissions.admit(epoch=epoch, principal_id="bot", session_id=bridge.key, request_id="dm-1",
                               payload={"text": "a delivery"})
    claimed = bridge.db.admissions.claim(epoch=epoch, session_id=bridge.key)
    authority = _owner(monkeypatch, bridge.db, bridge.key, epoch)
    wire = SimpleNamespace(answer=threading.Event(), lost=False, committed=threading.Event())
    wire.answer.set()

    class Client(_OwnerClient):
        async def rpc(self, method, **params):
            reply = await super().rpc(method, **params)
            if method == "prompt.submit":
                wire.committed.set()
                await asyncio.to_thread(wire.answer.wait, GATE_S)
                if wire.lost:
                    raise ConnectionError("the owner's socket dropped")
            return reply

    @contextlib.asynccontextmanager
    async def connect(_home, _endpoint):
        # What the owner's upgrade stamps on this host's own ticket (``gateway/run_api.py``).
        yield Client(authority, {
            "user_id": host_owner_subject(), "provider": "local", "profile_id": authority.profile_id,
            "instance_id": authority.instance_id, "native_bootstrap": True, "bootstrap_purpose": "interactive",
            "capabilities": [f"session:{verb}" for verb in ("create", "read", "submit", "control")]})

    monkeypatch.setattr(owner_forward, "connect_owner", connect)

    def finish_owner_work():
        bridge.db.admissions.settle(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                    outcome="completed")
        mine = bridge.db.admissions.claim(epoch=epoch, session_id=bridge.key)
        bridge.db.admissions.settle(epoch=epoch, admission_id=mine.admission_id, generation=mine.generation,
                                    outcome="completed")
        return mine

    wire.finish_owner_work = finish_owner_work
    return wire


# ── one turn per submission ───────────────────────────────────────────────────


def test_a_resend_gets_the_first_answer_and_runs_nothing(bridge):
    first = bridge.submit()["result"]
    assert (first["status"], first["submission_id"]) == ("streaming", SID)
    assert bridge.submit()["result"] == first
    bridge.restart()
    assert bridge.submit()["result"] == first  # its runtime is gone, its receipt is not
    wait_until(lambda: bridge.turns)
    assert bridge.turns == [bridge.sid] and bridge.user_rows() == ["hello"]
    assert bridge.receipt()["user_message_id"] == first["user_row_id"]


def test_two_copies_at_once_run_one_turn(bridge, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    persist = server._persist_session_row_for_submit

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(GATE_S)
        return persist(*args, **kwargs)

    monkeypatch.setattr(server, "_persist_session_row_for_submit", slow)
    answers = []
    copies = [threading.Thread(target=lambda: answers.append(bridge.submit()["result"])) for _ in range(2)]
    copies[0].start()
    assert entered.wait(GATE_S)
    copies[1].start()
    release.set()
    for copy in copies:
        copy.join(GATE_S)
    assert len(answers) == 2 and answers[0] == answers[1] and answers[0]["status"] == "streaming"
    assert bridge.user_rows() == ["hello"]


@pytest.mark.parametrize("lost", [False, True])
def test_a_forwarded_prompt_never_runs_here_once_the_chat_is_idle(bridge, monkeypatch, lost):
    monkeypatch.setattr(submission_gate, "BUDGET_S", 0.3 if not lost else GATE_S)
    wire = _owned_by_a_running_turn(monkeypatch, bridge)
    wire.lost = lost
    if not lost:
        wire.answer.clear()

    assert bridge.submit()["result"] == {"status": "pending", "submission_id": SID}
    assert wire.committed.wait(GATE_S)
    row = bridge.row()
    assert (row["state"], row["route_owner_id"], row["route_target_session_id"]) == (
        "forwarded", host_owner_subject(), bridge.key)
    # The owner finishes everything, this prompt included. Nothing blocks a local turn any more.
    mine = wire.finish_owner_work()
    assert mine.request_id == SID
    wire.answer.set()

    wait_until(lambda: bridge.receipt()["status"] == "accepted")
    assert bridge.submit()["result"] == {"status": "queued", "admission_id": mine.admission_id, "forwarded": True,
                                         "submission_id": SID}
    assert bridge.turns == [] and bridge.user_rows() == []
    admissions = bridge.db.admissions.list(session_id=bridge.key, pending_only=False)
    assert [a.request_id for a in admissions] == ["dm-1", SID]


def _refusing_owner(release):
    from hermes_cli.gateway_client import GatewayRPCError

    async def refuse(self, client, target):
        await asyncio.to_thread(release.wait, GATE_S)
        raise GatewayRPCError(4090, "queue_full", {"reason": "queue_full"})
    return refuse


def test_an_owner_refusal_in_time_leaves_the_id_free(bridge, monkeypatch):
    _owned_by_a_running_turn(monkeypatch, bridge)
    release = threading.Event()
    release.set()
    with monkeypatch.context() as patched:
        patched.setattr(owner_forward._Relay, "_submit", _refusing_owner(release))
        assert bridge.submit()["error"]["data"]["reason"] == "SESSION_OWNER_BUSY"
    assert bridge.row() is None
    assert bridge.submit()["result"]["status"] == "queued"


def test_a_provable_owner_refusal_after_pending_is_readable_and_can_be_resent(bridge, monkeypatch):
    monkeypatch.setattr(submission_gate, "BUDGET_S", 0.2)
    _owned_by_a_running_turn(monkeypatch, bridge)
    release = threading.Event()

    with monkeypatch.context() as patched:
        patched.setattr(owner_forward._Relay, "_submit", _refusing_owner(release))
        assert bridge.submit()["result"]["status"] == "pending"
        assert bridge.receipt()["status"] == "pending"
        release.set()
        wait_until(lambda: bridge.receipt()["status"] == "refused")
    assert bridge.receipt()["error_code"] == 4090
    monkeypatch.setattr(submission_gate, "BUDGET_S", GATE_S)
    assert bridge.submit()["result"]["status"] == "queued"


# ── attachments ───────────────────────────────────────────────────────────────


def test_an_image_send_is_deduplicated_after_its_upload_was_consumed(session, admission):
    upload()
    send = {"text": "inspect", "attachment_operation_ids": ["image-operation"], "submission_id": SID}
    first = call("prompt.submit", **send)
    assert first["result"]["status"] == "streaming"
    assert call("attachment.operation.status", operation_id="image-operation")["result"]["state"] == "submitted"
    assert call("prompt.submit", **send)["result"] == first["result"]
    assert len(admission) == 1
    # The same upload under a new id is a new message, and the consumed upload refuses it as before.
    again = call("prompt.submit", **{**send, "submission_id": "phone-sub-2"})
    assert again["error"]["code"] == 4020 and len(admission) == 1


@pytest.mark.parametrize("taker, fault", [("queue", "queued"), ("queue", "accepted"), ("compute host", "accepted")])
def test_a_send_that_was_taken_stays_accepted_when_its_upload_cannot_be_closed(
        session, admission, monkeypatch, taker, fault):
    upload()
    frames = []
    session["running"] = taker == "queue"
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda *_: taker == "compute host")
    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda *_: SimpleNamespace(
        submit_turn=lambda frame, **_: frames.append(frame)))

    def disk_full(*_):
        raise OSError("disk full")

    monkeypatch.setattr(AttachmentOperations, fault, disk_full)
    send = {"text": "inspect", "attachment_operation_ids": ["image-operation"], "submission_id": SID}
    first = call("prompt.submit", **send)
    assert first["result"]["status"] == ("queued" if taker == "queue" else "streaming")
    assert call("prompt.submission_receipt", submission_id=SID)["result"]["status"] == "accepted"
    assert call("prompt.submit", **send)["result"] == first["result"]
    assert len(frames) + bool(session.get("queued_prompt")) == 1 and not session.get("queued_prompts")


def test_pending_never_marks_an_image_as_sent(session, admission, monkeypatch):
    upload()

    def undecided(rid, params, *, attachment_admission, **_):
        attachment_admission["dispatch_started"] = True
        return {"jsonrpc": "2.0", "id": rid, "result": {"status": "pending"}}

    monkeypatch.setattr(server, "_submit_prompt", undecided)
    call("prompt.submit", text="inspect", attachment_operation_ids=["image-operation"])
    assert call("attachment.operation.status", operation_id="image-operation")["result"]["state"] == "staged"


def test_an_image_cannot_be_forwarded_without_its_picture(bridge, monkeypatch):
    refusal = SimpleNamespace(ledger_status="started")
    session = {"attached_images": []}
    assert owner_forward.forwardable(refusal, session, "look", {})
    assert not owner_forward.forwardable(refusal, session, "look", {"attachment_operation_ids": ["op-1"]})
    assert not owner_forward.forwardable(refusal, session, "look", {"image_paths": ["/x.png"]})


# ── refusals and conflicts ────────────────────────────────────────────────────


@pytest.mark.parametrize("refusal", ["owner busy", "session busy", "storage"])
def test_a_transient_refusal_leaves_the_id_free(bridge, monkeypatch, refusal):
    with monkeypatch.context() as patched:
        if refusal == "owner busy":
            patched.setattr(server, "_ensure_active_session_slot", lambda *_: "the chat is owned elsewhere")
        elif refusal == "session busy":
            bridge.session["running"] = True
        else:
            patched.setattr(server, "_ensure_session_db_row", lambda *_: False)
        extra = {"truncate_before_row_id": 1, "confirm_truncate": True} if refusal == "session busy" else {}
        code = bridge.submit(**extra)["error"]["code"]
        assert code == {"owner busy": 4090, "session busy": 4009, "storage": 5072}[refusal]
    assert bridge.row() is None and bridge.receipt()["status"] == "not_found"
    bridge.session["running"] = False
    assert bridge.submit()["result"]["status"] == "streaming"


def test_a_missing_upload_leaves_the_id_free(session, admission):
    send = {"text": "inspect", "attachment_operation_ids": ["image-operation"], "submission_id": SID}
    assert "error" in call("prompt.submit", **send)
    upload()
    assert call("prompt.submit", **send)["result"]["status"] == "streaming"


@pytest.mark.parametrize("change", [{"text": "other words"}, {"attachment_operation_ids": ["op-2"]}])
def test_the_same_id_with_other_content_is_refused_and_changes_nothing(bridge, change):
    first = bridge.submit()["result"]
    for _ in range(2):
        error = bridge.submit(**change)["error"]
        assert error["data"] == {"reason": "refused_conflict", "submission_id": SID}
    assert bridge.submit()["result"] == first


# ── a backend that died ───────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["accepting", "forwarded"])
def test_a_saved_user_message_alone_is_no_proof_that_it_ran(bridge, monkeypatch, state):
    seed_session(bridge.db, bridge.key, "test")
    seed_messages(bridge.db, bridge.key, {"role": "user", "content": "hello"})
    route = {"route_owner_id": host_owner_subject(), "route_target_session_id": bridge.key}
    bridge.store_row(state=state, **(route if state == "forwarded" else {}))
    if state == "forwarded":
        # The owner may still be reading the frame the dead backend sent it.
        assert bridge.receipt()["status"] == "pending"
        monkeypatch.setattr(submission_receipts, "FORWARD_GRACE_S", 0.0)
    assert bridge.receipt()["status"] == "interrupted"
    assert bridge.submit()["result"] == {"status": "interrupted", "submission_id": SID}
    assert bridge.turns == [] and bridge.user_rows() == ["hello"]


@pytest.mark.parametrize("state", ["accepting", "forwarded"])
def test_the_owners_admission_proves_it_across_a_compressed_chat(bridge, state):
    seed_session(bridge.db, bridge.key, "test")
    epoch = bridge.db.runtime.begin_epoch(instance_id="gateway")
    admitted, _ = bridge.db.admissions.admit(epoch=epoch, principal_id=host_owner_subject(), session_id=bridge.key,
                                             request_id=SID, payload={"text": "hello"})
    bridge.db.sessions.end(SessionId(bridge.key), "compression")
    bridge.db.sessions.create(NewSession(session_id="tip", source="test", parent_session_id=bridge.key))
    route = {"route_owner_id": host_owner_subject(), "route_target_session_id": "tip"}
    bridge.store_row(state=state, session_id="tip", **(route if state == "forwarded" else {}))
    bridge.restart()
    receipt = bridge.receipt(session_id="tip")
    assert (receipt["status"], receipt["admission_id"]) == ("accepted", admitted.admission_id)
    assert bridge.receipt(session_id=bridge.key)["status"] == "accepted"


def test_another_principals_admission_proves_nothing(bridge):
    seed_session(bridge.db, bridge.key, "test")
    epoch = bridge.db.runtime.begin_epoch(instance_id="gateway")
    bridge.db.admissions.admit(epoch=epoch, principal_id="bot", session_id=bridge.key, request_id=SID,
                               payload={"text": "hello"})
    bridge.store_row()
    assert bridge.receipt()["status"] == "interrupted"


def test_a_live_foreign_writer_is_left_to_finish(bridge, monkeypatch):
    monkeypatch.setattr(submission_receipts, "marker_writer_state", lambda _: "alive")
    bridge.store_row()
    assert bridge.receipt()["status"] == "pending" and bridge.row()["state"] == "accepting"


def test_each_send_in_a_merged_queue_keeps_its_own_identity(bridge, monkeypatch):
    bridge.submit("running", "phone-sub-0")
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    first, second = (bridge.submit(text, sid)["result"] for text, sid in (("one", SID), ("two", "phone-sub-2")))
    assert first["status"] == second["status"] == "queued" and first["input_id"] == second["input_id"]
    envelope = bridge.session["queued_prompt"]
    assert envelope["text"] == "one\n\ntwo"
    # The backend handed the merged input to a turn and died before either receipt was saved.
    server._dispose_local_queue(bridge.session, [envelope], "dispatched")
    for submission_id in (SID, "phone-sub-2", "phone-sub-3"):
        key = SubmissionKey("local-owner", "default", submission_id)
        bridge.db.runtime.claim_submission(key, {
            "session_id": bridge.key, "lineage_root_id": bridge.key, "staged_op_ids": [], "state": "accepting",
            "content_digest": "d", "writer_boot_id": "gone"})
        bridge.db.runtime.update_submission(key, {"state": "accepting", "result": None, "writer_boot_id": "gone"},
                                            expected=("accepted",))
    assert [bridge.receipt(s)["status"] for s in (SID, "phone-sub-2", "phone-sub-3")] == [
        "accepted", "accepted", "interrupted"]
    [shown] = server._session_control_info(bridge.session)["queue_receipts"]
    assert "submission_ids" not in shown


# ── the same words again ──────────────────────────────────────────────────────


@pytest.fixture
def repeating(bridge, monkeypatch):
    """A running "continue", sent as SID; ``interrupts`` lists the times a busy submit asked it to stop."""
    interrupts = []
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "interrupt")
    monkeypatch.setattr(server, "_interrupt_busy_session", lambda *_: interrupts.append(1))
    assert bridge.submit("continue")["result"]["status"] == "streaming"
    return interrupts


@pytest.mark.parametrize("queued", [False, True])
def test_the_running_prompts_text_under_another_id_is_another_message(bridge, repeating, monkeypatch, queued):
    second = bridge.submit("continue", "phone-sub-2", queued=queued)["result"]
    assert second["status"] == "queued" and second["input_id"]
    assert bridge.receipt("phone-sub-2")["input_id"] == second["input_id"]
    assert len(repeating) == (0 if queued else 1)
    assert bridge.submit("continue", "phone-sub-2", queued=queued)["result"] == second
    assert bridge.session["queued_prompt"]["text"] == "continue"
    assert bridge.user_rows() == ["continue", "continue"]

    ran = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda _rid, _sid, _session, text, **_: ran.append(text))
    bridge.session["running"] = False
    assert server._drain_queued_prompt("r", bridge.sid, bridge.session)
    assert ran == ["continue"] and bridge.session["queued_prompt"] is None
    assert bridge.user_rows() == ["continue", "continue"]


def test_a_later_message_keeps_the_queued_repeat(bridge, repeating):
    bridge.submit("continue", "phone-sub-2")
    bridge.submit("then stop", "phone-sub-3")
    server._drop_queued_duplicates_of_inflight_user(bridge.session)  # what an accepted correction does
    assert bridge.session["queued_prompt"]["text"] == "continue\n\nthen stop"


@pytest.mark.parametrize("queued", [False, True])
def test_a_resend_without_an_id_neither_stops_the_turn_nor_claims_to_be_queued(bridge, repeating, queued):
    again = bridge.rpc("prompt.submit", session_id=bridge.sid, text="continue", queued=queued)["result"]
    assert again == {"status": "streaming"}
    assert repeating == [] and bridge.session.get("queued_prompt") is None
    assert bridge.user_rows() == ["continue"]


def test_a_repeated_correction_that_was_not_queued_is_handed_back(bridge, repeating):
    reply = bridge.rpc("session.redirect", session_id=bridge.sid, text="continue")["result"]
    assert reply == {"status": "rejected", "text": "continue"}
    assert bridge.session.get("queued_prompt") is None


def test_a_steer_left_over_from_a_failed_turn_runs_though_it_repeats_its_prompt(bridge, repeating, monkeypatch):
    ran = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda _rid, _sid, _session, text, **_: ran.append(text))
    server._fail_inflight_turn(bridge.session, "provider error")
    bridge.session["running"] = False
    server._run_post_turn_followups("r", bridge.sid, bridge.session, {"pending_steer": "continue"}, None)
    assert ran == ["continue"]


def test_a_restart_continues_the_running_prompt_once_and_never_the_queued_repeat(bridge, repeating, monkeypatch):
    bridge.submit("continue", "phone-sub-2")
    record_turn_start(server._session_home(bridge.session), bridge.key, "continue")
    monkeypatch.setattr(server, "marker_writer_state", lambda _: "dead")
    monkeypatch.setattr(server, "_wait_agent", lambda *_, **__: None)
    monkeypatch.setattr(server, "_load_cfg", dict)
    ran = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda _rid, _sid, _session, text, **_: ran.append(text))
    server._release_active_session_slot(bridge.session)  # a dead process holds no lease
    bridge.restart()

    resumed = bridge.rpc("session.resume", session_id=bridge.key)["result"]
    bridge.sid = resumed["session_id"]
    wait_until(lambda: ran)
    assert bridge.submit("continue")["result"]["status"] == "streaming"
    assert bridge.submit("continue", "phone-sub-2")["result"]["status"] == "interrupted"
    assert ran == [server._auto_continue_note("continue")]
    assert bridge.session.get("queued_prompt") is None


def test_a_turn_that_could_not_start_is_not_reported_as_accepted(bridge, monkeypatch):
    class Unstartable:
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr("agent.memory_provider.spawn_context_thread", lambda **_: Unstartable())
    with pytest.raises(RuntimeError):
        bridge.submit()
    assert bridge.receipt()["status"] == "interrupted"


def test_an_outcome_the_store_refused_is_saved_by_the_next_reader(bridge, monkeypatch):
    from persistence.core.errors import TransientStoreError

    def locked(*_, **__):
        raise TransientStoreError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(submission_receipts.Submission, "_update", locked)
        assert bridge.submit()["result"]["status"] == "streaming"
    assert bridge.row()["state"] == "accepting"
    assert bridge.receipt()["status"] == "accepted" and bridge.row()["state"] == "accepted"


# ── one answer, in time ───────────────────────────────────────────────────────


@pytest.fixture
def stuck(bridge, monkeypatch):
    """A submit that cannot get past the session's storage until released."""
    release = threading.Event()
    persist = server._persist_session_row_for_submit

    def slow(*args, **kwargs):
        assert release.wait(GATE_S)
        return persist(*args, **kwargs)

    monkeypatch.setattr(server, "_persist_session_row_for_submit", slow)
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)
    yield release
    release.set()


class Phone(Socket):
    def __init__(self):
        super().__init__()
        self.scope = {"headers": [(b"user-agent", b"HermesMobile/3324")]}
        self.answers = []

    async def send_text(self, line):
        await super().send_text(line)
        self.answers += [f for f in map(json.loads, line.splitlines()) if f.get("id") is not None]


@pytest.mark.asyncio
async def test_a_slow_submit_answers_pending_once_and_finishes_in_the_background(bridge, monkeypatch, stuck):
    monkeypatch.setattr(submission_gate, "BUDGET_S", 0.3)
    phone = Phone()
    task = asyncio.create_task(ws_mod.handle_ws(phone))
    try:
        phone.send("send", "prompt.submit", session_id=bridge.sid, text="hello", submission_id=SID)
        # Still queued behind the first: it is due just as soon, and its receipt says so.
        phone.send("next", "prompt.submit", session_id=bridge.sid, text="later", submission_id="phone-sub-2")
        await async_wait_until(lambda: {"send", "next"} <= set(phone.replies))
        assert phone.replies["send"]["result"] == {"status": "pending", "submission_id": SID}
        assert phone.replies["next"]["result"]["status"] == "pending"
        # The lane is still stuck in the submit; its receipt answers anyway.
        for name, submission_id in (("ask", SID), ("ask-next", "phone-sub-2")):
            phone.send(name, "prompt.submission_receipt", submission_id=submission_id, session_id=bridge.sid)
        await async_wait_until(lambda: {"ask", "ask-next"} <= set(phone.replies))
        assert [phone.replies[name]["result"]["status"] for name in ("ask", "ask-next")] == ["pending", "pending"]
        stuck.set()
        await async_wait_until(lambda: (bridge.row() or {}).get("state") == "accepted")
    finally:
        stuck.set()
        await _close([phone], [task])
    assert [a["id"] for a in phone.answers].count("send") == 1
    bridge.restart()
    receipt = bridge.receipt()
    assert receipt["status"] == "accepted" and receipt["session_id"] == bridge.key
    assert bridge.user_rows()[0] == "hello"


@pytest.mark.asyncio
async def test_a_quick_submit_is_acknowledged_before_the_caches_are_dropped(bridge, monkeypatch, stuck):
    stuck.set()
    refreshed = []
    monkeypatch.setattr(server, "_invalidate_gateway_caches",
                        lambda _home: refreshed.append([a["id"] for a in phone.answers]))
    phone = Phone()
    task = asyncio.create_task(ws_mod.handle_ws(phone))
    try:
        phone.send("send", "prompt.submit", session_id=bridge.sid, text="hello", submission_id=SID)
        await async_wait_until(lambda: refreshed)
    finally:
        await _close([phone], [task])
    assert [a["result"]["status"] for a in phone.answers if a["id"] == "send"] == ["streaming"]
    assert refreshed == [["send"]]


@pytest.mark.parametrize("first, second", [("take_outcome", "take_pending"), ("take_pending", "take_outcome")])
def test_only_one_of_the_two_answers_is_ever_written(first, second):
    gate = submission_gate.ReplyGate("someone", SID, arrived_at=time.perf_counter() - 14)
    assert 0 < gate.remaining() <= 1  # the clock started when the frame arrived
    assert getattr(gate, first)() and not getattr(gate, second)()
    assert submission_gate.is_open("someone", SID)
    gate.finish()
    assert not submission_gate.is_open("someone", SID)


def test_a_send_without_an_id_still_waits_for_a_slow_owner(bridge, monkeypatch):
    monkeypatch.setattr(submission_gate, "BUDGET_S", 0.05)
    wire = _owned_by_a_running_turn(monkeypatch, bridge)
    wire.answer.clear()
    threading.Timer(0.3, wire.answer.set).start()
    answer = bridge.rpc("prompt.submit", session_id=bridge.sid, text="hello")["result"]
    assert answer["status"] == "queued" and "submission_id" not in answer


# ── who may ask ───────────────────────────────────────────────────────────────


class Peer:
    """A socket of its own, as far as a handler sees it."""

    mobile_features, closed = (), False

    def __init__(self, user_id, provider, client):
        self.auth_identity, self.client = {"user_id": user_id, "provider": provider}, client

    def write(self, _frame):
        return True


def _peer(user_id, provider="basic", client="phone"):
    return Peer(user_id, provider, client)


def test_a_receipt_answers_only_its_sender(bridge):
    alice, bob = _peer("alice"), _peer("bob")
    ask = {"submission_id": SID}
    send = {"session_id": bridge.sid, "text": "hello", "submission_id": SID}
    assert bridge.rpc("prompt.submit", alice, **send)["result"]["status"] == "streaming"
    assert bridge.rpc("prompt.submission_receipt", alice, **ask)["result"]["status"] == "accepted"
    assert bridge.rpc("prompt.submission_receipt", bob, **ask)["result"]["status"] == "not_found"
    assert bridge.receipt()["status"] == "not_found"
    # A chat that is not the message's own does not vouch for it.
    seed_session(bridge.db, "unrelated", "test")
    for chat, status in (("unrelated", "not_found"), (bridge.key, "accepted"), (bridge.sid, "accepted")):
        answer = bridge.rpc("prompt.submission_receipt", alice, session_id=chat, **ask)
        assert answer["result"]["status"] == status, chat


def test_a_receipt_is_withheld_once_the_chat_has_another_owner(bridge):
    alice = _peer("uid:4242", provider="local")
    bridge.db.sessions.create(NewSession(session_id="theirs", source="test", user_id="uid:9999"))
    key = SubmissionKey(submission_receipts.receipt_principal(alice), "default", SID)
    bridge.db.runtime.claim_submission(key, {
        "session_id": "theirs", "lineage_root_id": "theirs", "staged_op_ids": [], "state": "accepted",
        "content_digest": "d", "writer_boot_id": "gone", "result": {"status": "streaming"}})
    assert bridge.rpc("prompt.submission_receipt", alice, submission_id=SID)["result"]["status"] == "not_found"


@pytest.mark.parametrize("peer", [
    _peer("me", client="desktop"),
    _peer("me", client="other"),
    _peer("me", client=None),
    _peer("server-internal", provider="server-internal", client="tui"),
])
def test_desktop_and_the_terminal_keep_the_refusal_they_resend_on(bridge, peer):
    error = bridge.rpc("prompt.submit", peer, session_id=bridge.sid, text="hello", submission_id=SID)["error"]
    assert error["code"] == 4000 and "submission_id" in error["message"]
    assert bridge.turns == []


def test_queued_submission_cancelled_by_backend_restart_becomes_interrupted(bridge):
    bridge.session["running"] = True
    first = bridge.submit()["result"]
    assert first["status"] == "queued" and first.get("input_id")
    before = bridge.receipt()
    assert before["status"] == "accepted" and before["input_id"] == first["input_id"]

    bridge.restart()
    after = bridge.receipt()
    assert after["status"] == "interrupted" and after["input_id"] == first["input_id"]
    resend = bridge.submit()["result"]
    assert resend == {"status": "interrupted", "submission_id": SID}


def test_reusing_submission_id_on_different_chat_is_refused_conflict(bridge):
    first = bridge.submit()["result"]
    assert first["status"] == "streaming"
    other_sid = "other-runtime-sid"
    seed_session(bridge.db, "other-stored-key", "test")
    server._sessions[other_sid] = {**bridge.session, "id": other_sid, "session_key": "other-stored-key"}
    try:
        conflict = bridge.rpc("prompt.submit", session_id=other_sid, text="hello", submission_id=SID)
        assert conflict["error"]["code"] == 4020
        assert conflict["error"]["data"]["reason"] == "refused_conflict"
    finally:
        server._sessions.pop(other_sid, None)


@pytest.mark.parametrize("submission_id", ["", "x" * 129, "line\nbreak"])
def test_a_malformed_id_is_refused_before_anything_runs(bridge, submission_id):
    assert bridge.submit(submission_id=submission_id)["error"]["code"] == 4000
    assert bridge.turns == []


def test_the_phone_is_told_that_receipts_exist(bridge):
    assert bridge.rpc("mobile.capabilities", _peer("alice"))["result"]["submission_id_receipt"] is True
