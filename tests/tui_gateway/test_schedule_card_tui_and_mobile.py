"""Regression tests for schedule-card dismissal on tui_gateway (in-process + compute host)
and individual schedule cards for legacy mobile clients (Hermex iOS)."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from approval.schedule_card import DISMISSED_BY_INPUT, SCHEDULE_PATTERN_KEY


def _enqueue_approval(key: str, data: dict) -> _ApprovalEntry:
    entry = _ApprovalEntry(data)
    with gate._lock:
        gate._gateway_queues.setdefault(key, []).append(entry)
    return entry


def _clear_approvals(key: str) -> None:
    with gate._lock:
        gate._gateway_queues.pop(key, None)
from tools import cronjob_consent, cronjob_turn_proposals
from tui_gateway import server
from tui_gateway.compute_host import ComputeHost


def _make_session(sid: str, key: str, *, running: bool = True, agent=None, compute_host: bool = False,
                  legacy_mobile: bool = False):
    transport = SimpleNamespace(legacy_mobile=legacy_mobile, write=lambda _msg: True)
    session = {
        "session_key": key,
        "running": running,
        "agent": agent,
        "history": [],
        "history_version": 0,
        "history_lock": threading.RLock(),
        "transport": transport,
        "attached_images": [],
        "attached_media": [],
        "last_active": time.time(),
        "_legacy_mobile_client": legacy_mobile,
        "_compute_host_open_requests": {},
    }
    if compute_host:
        session["_use_compute_host"] = True
    return session


def _patch_local_queue_storage(monkeypatch):
    monkeypatch.setattr(server, "_accept_local_queue_receipt",
                        lambda session, env: env.setdefault("_queue_receipt", {"input_id": "inp-1"}))
    monkeypatch.setattr(server, "_persist_queued_user_row", lambda session, env, kind: None)
    monkeypatch.setattr(server, "_note_submission_dispatch", lambda result: None)
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")


def test_in_process_settling_job_card_demotes_steer_and_dismisses_only_optional(monkeypatch):
    """Typing a new message while an optional schedule card settles must queue (not swallow into
    steer), dismiss the optional card, and leave any required approval untouched."""
    _patch_local_queue_storage(monkeypatch)
    key = "tui-schedule-dismiss-1"
    steered: list[str] = []

    class FakeAgent:
        _job_card_settling = True

        def steer(self, text, **_kw):
            steered.append(text)
            return True

    session = _make_session("sid-1", key, running=True, agent=FakeAgent())
    monkeypatch.setitem(server._sessions, "sid-1", session)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _s: False)

    # Queue both an optional schedule card and a required command approval on the same key.
    opt_wait = _enqueue_approval(key, {
        "request_id": "req-opt",
        "kind": "schedule",
        "pattern_key": SCHEDULE_PATTERN_KEY,
        "command": "<cronjob_manage> (schedule \"Check\")",
        "description": "Schedule Check",
    })
    req_wait = _enqueue_approval(key, {
        "request_id": "req-cmd",
        "kind": "command",
        "pattern_key": "rm_rf",
        "command": "rm -rf /tmp/foo",
        "description": "Delete",
    })
    try:
        resp = server._handle_busy_submit("r1", "sid-1", session, "never mind, do X", session["transport"])
        assert resp is not None and resp["result"]["status"] == "queued"
        assert steered == [], "steer() must not be called once _job_card_settling is True"
        assert opt_wait.event.is_set()
        assert DISMISSED_BY_INPUT in str(opt_wait.cancelled or "")
        assert not req_wait.event.is_set(), "required command approval must stay open"
    finally:
        _clear_approvals(key)


def test_correction_method_steer_queues_and_dismisses_when_job_card_settling(monkeypatch):
    """session.steer / session.redirect must queue and withdraw optional job cards when settling."""
    _patch_local_queue_storage(monkeypatch)
    key = "tui-schedule-steer-2"
    steered: list[str] = []

    class FakeAgent:
        _job_card_settling = True
        _supports_active_turn_redirect = True

        def steer(self, text, **_kw):
            steered.append(text)
            return True

        def redirect(self, text, **_kw):
            steered.append(text)
            return True

    session = _make_session("sid-2", key, running=True, agent=FakeAgent())
    monkeypatch.setitem(server._sessions, "sid-2", session)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _s: False)

    opt_wait = _enqueue_approval(key, {
        "request_id": "req-opt-2",
        "kind": "schedule",
        "pattern_key": SCHEDULE_PATTERN_KEY,
        "command": "<cronjob_manage>",
        "description": "Schedule Check",
    })
    try:
        resp = server._methods["session.steer"]("r2", {"session_id": "sid-2", "text": "actually skip that"})
        assert resp["result"]["status"] == "queued"
        assert steered == []
        assert opt_wait.event.is_set() and DISMISSED_BY_INPUT in str(opt_wait.cancelled or "")
    finally:
        _clear_approvals(key)


def test_emit_approval_request_dismisses_optional_card_when_input_already_queued(monkeypatch):
    """If a user message is already queued when an optional schedule card opens in-process,
    _emit_approval_request withdraws it immediately; required approvals stay open."""
    key = "tui-schedule-prequeued-3"
    session = _make_session("sid-3", key, running=True)
    session["queued_prompt"] = {"text": "next question", "automatic": False, "turn_author": None}
    monkeypatch.setitem(server._sessions, "sid-3", session)
    monkeypatch.setattr("tui_gateway.server_requests.send_async",
                        lambda *a, **kw: (lambda _reason="resolved": None))

    opt_wait = _enqueue_approval(key, {
        "request_id": "req-opt-3",
        "kind": "schedule",
        "pattern_key": SCHEDULE_PATTERN_KEY,
        "command": "<cronjob_manage>",
        "description": "Schedule Check",
    })
    req_wait = _enqueue_approval(key, {
        "request_id": "req-cmd-3",
        "kind": "command",
        "pattern_key": "rm_rf",
        "command": "rm -rf /tmp/foo",
        "description": "Delete",
    })
    try:
        server._emit_approval_request("sid-3", dict(opt_wait.data))
        assert opt_wait.event.is_set() and DISMISSED_BY_INPUT in str(opt_wait.cancelled or "")
        server._emit_approval_request("sid-3", dict(req_wait.data))
        assert not req_wait.event.is_set()
    finally:
        _clear_approvals(key)


def test_compute_host_dismisses_optional_card_on_busy_submit_and_child_handler(monkeypatch):
    """Isolated turns: busy submit forwards dismiss_optional_cards to the compute host,
    and ComputeHost._handle_respond withdraws only optional schedule cards."""
    _patch_local_queue_storage(monkeypatch)
    key = "tui-schedule-host-4"
    session = _make_session("sid-4", key, running=True, agent=None, compute_host=True)
    opt_mirror = {
        "id": "rpc-1",
        "method": "approval",
        "params": {
            "session_id": "sid-4",
            "request_id": "req-opt-4",
            "kind": "schedule",
            "pattern_key": SCHEDULE_PATTERN_KEY,
        },
    }
    session["_compute_host_open_requests"]["rpc-1"] = opt_mirror
    session["_compute_host_open_request"] = opt_mirror
    monkeypatch.setitem(server._sessions, "sid-4", session)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda s: bool(s.get("_use_compute_host")))

    sent_cmds: list[tuple[str, dict]] = []

    class FakeSupervisor:
        def respond(self, sid, payload, start_if_missing=True):
            sent_cmds.append((sid, payload))
            return {"type": "respond.ack", "response": {"result": {"dismissed": 1}}}

    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda: FakeSupervisor())

    resp = server._handle_busy_submit("r4", "sid-4", session, "new message", session["transport"])
    assert resp is not None and resp["result"]["status"] == "queued"
    assert sent_cmds == [("sid-4", {"dismiss_optional_cards": {"session_key": key}})]

    # Verify ComputeHost._handle_respond executes dismiss_optional_cards cleanly without touching required approvals.
    opt_wait = _enqueue_approval(key, {
        "request_id": "req-opt-4",
        "kind": "schedule",
        "pattern_key": SCHEDULE_PATTERN_KEY,
        "command": "<cronjob_manage>",
        "description": "Schedule Check",
    })
    req_wait = _enqueue_approval(key, {
        "request_id": "req-cmd-4",
        "kind": "command",
        "pattern_key": "rm_rf",
        "command": "rm -rf /tmp/foo",
        "description": "Delete",
    })
    replies: list[tuple] = []
    host = ComputeHost.__new__(ComputeHost)
    host._guarded = lambda frame, err_type, fn: fn(server, frame["sid"], frame["request_id"])
    host._reply = lambda typ, sid, rid, **kw: replies.append((typ, sid, rid, kw))
    try:
        host._handle_respond({
            "sid": "sid-4",
            "request_id": "req-dismiss-4",
            "params": {"dismiss_optional_cards": {"session_key": key}},
        })
        assert opt_wait.event.is_set() and DISMISSED_BY_INPUT in str(opt_wait.cancelled or "")
        assert not req_wait.event.is_set()
        assert replies and replies[0][0] == "respond.ack"
        assert replies[0][3]["response"]["result"]["dismissed"] == 1
    finally:
        _clear_approvals(key)


def test_compute_host_relay_dismisses_optional_card_when_input_already_queued(monkeypatch):
    """If person input was already queued before the compute-host child sent the optional
    schedule card, _relay_compute_host_rpc schedules dismissal off the reader thread."""
    key = "tui-schedule-relay-5"
    session = _make_session("sid-5", key, running=True, agent=None, compute_host=True)
    session["queued_prompt"] = {"text": "queued before card", "automatic": False, "turn_author": None}
    monkeypatch.setitem(server._sessions, "sid-5", session)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda s: bool(s.get("_use_compute_host")))
    monkeypatch.setattr(server, "write_json", lambda _m: True)
    monkeypatch.setattr("tui_gateway.server_requests.preview_request_transport", lambda _m: None)
    monkeypatch.setattr("tui_gateway.server_requests.can_replay_request", lambda _m, _p: True)
    monkeypatch.setattr("tui_gateway.server_requests.notify_attention_changed", lambda _sid: None)

    done = threading.Event()
    calls: list[tuple[str, dict]] = []

    class FakeSupervisor:
        def respond(self, sid, payload, start_if_missing=True):
            calls.append((sid, payload))
            done.set()
            return {"type": "respond.ack", "response": {"result": {"dismissed": 1}}}

    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda: FakeSupervisor())

    server._relay_compute_host_rpc({
        "jsonrpc": "2.0",
        "id": "rpc-opt-5",
        "method": "approval",
        "params": {
            "session_id": "sid-5",
            "request_id": "req-opt-5",
            "kind": "schedule",
            "pattern_key": SCHEDULE_PATTERN_KEY,
        },
    })
    assert done.wait(timeout=2.0), "expected background dismissal for pre-queued user input"
    assert calls == [("sid-5", {"dismiss_optional_cards": {"session_key": key}})]


def test_legacy_mobile_asks_individual_schedule_cards_instead_of_batch(monkeypatch):
    """Legacy mobile clients (Hermex iOS) do not render multi-job checkboxes: present individual
    cards so approving job #1 and denying job #2 never silently saves job #2."""
    key = "tui-mobile-indiv-6"
    cb = lambda _data: None
    cb.individual_schedule_cards = True
    monkeypatch.setitem(gate._gateway_notify_cbs, key, cb)
    monkeypatch.setattr(gate, "get_current_session_key", lambda default="": key)
    monkeypatch.setattr(cronjob_consent, "scripts_seen", lambda _j: ())
    monkeypatch.setattr(cronjob_consent, "_summary", lambda j: f'"{j["name"]}" (once)')
    monkeypatch.setattr(cronjob_consent, "_why", lambda _r: "")
    monkeypatch.setattr(cronjob_consent, "_answer_by", lambda *_a, **_kw: "")

    asked: list[dict] = []

    def fake_ask_card(**kwargs):
        asked.append(kwargs)
        if len(asked) == 1:
            return {"approved": True, "outcome": "approved"}
        raise cronjob_consent.ScheduleDeclined(
            json.dumps({"success": False, "declined": True,
                        "error": "The user declined this on the schedule card; nothing was saved."})
        )

    monkeypatch.setattr(cronjob_consent, "ask_card", fake_ask_card)
    proposals = [
        cronjob_turn_proposals._Proposal({"name": "Job A"}, {"name": "Job A"}),
        cronjob_turn_proposals._Proposal({"name": "Job B"}, {"name": "Job B"}),
    ]
    kept, refusal = cronjob_turn_proposals._ask(proposals)
    assert kept == {1}
    assert refusal == ""
    assert len(asked) == 2
    assert all(call["jobs"] is None for call in asked), "individual cards must never carry batched jobs"


def test_legacy_mobile_individual_cards_stop_immediately_on_dismiss_by_input(monkeypatch):
    """When card #1 is dismissed by new user input, card #2 must never pop up."""
    key = "tui-mobile-indiv-7"
    cb = lambda _data: None
    cb.individual_schedule_cards = True
    monkeypatch.setitem(gate._gateway_notify_cbs, key, cb)
    monkeypatch.setattr(gate, "get_current_session_key", lambda default="": key)
    monkeypatch.setattr(cronjob_consent, "scripts_seen", lambda _j: ())
    monkeypatch.setattr(cronjob_consent, "_summary", lambda j: f'"{j["name"]}" (once)')
    monkeypatch.setattr(cronjob_consent, "_why", lambda _r: "")
    monkeypatch.setattr(cronjob_consent, "_answer_by", lambda *_a, **_kw: "")

    asked: list[dict] = []

    def fake_ask_card(**kwargs):
        asked.append(kwargs)
        raise cronjob_consent.ScheduleDeclined(
            json.dumps({"success": False, "declined": True,
                        "error": "The user sent a new message instead of answering the schedule card, so it was dismissed and nothing was saved."})
        )

    monkeypatch.setattr(cronjob_consent, "ask_card", fake_ask_card)
    proposals = [
        cronjob_turn_proposals._Proposal({"name": "Job A"}, {"name": "Job A"}),
        cronjob_turn_proposals._Proposal({"name": "Job B"}, {"name": "Job B"}),
    ]
    kept, refusal = cronjob_turn_proposals._ask(proposals)
    assert kept == set()
    assert "dismissed" in refusal
    assert len(asked) == 1, "must stop immediately after dismissal by input without showing card #2"


def test_mobile_capabilities_advertises_schedule_job_selection():
    """mobile.capabilities advertises schedule_job_selection v1 so Hermex iOS can opt in safely."""
    from tui_gateway import server

    resp = server.handle_request({"id": "cap-1", "method": "mobile.capabilities", "params": {}})
    result = resp["result"]
    assert "schedule_job_selection" in result["features"]
    assert result["feature_versions"]["schedule_job_selection"] == 1


def test_client_capabilities_schedule_job_selection_enables_batched_cards_for_opted_in_mobile():
    """A legacy-mobile socket that opts into schedule_job_selection receives batched cards, while an
    older legacy-mobile socket attached to the same session still forces individual cards."""
    from tui_gateway import server_requests
    from tui_gateway.compute_host_bridge import _session_is_legacy_mobile
    from tui_gateway.connection_capabilities import apply_client_capabilities
    from tui_gateway.contracts.liveness import ClientCapabilitiesParams, ClientCapabilitiesResult

    class _Peer:
        def __init__(self, *, legacy_mobile: bool = True, schedule_job_selection: bool = False):
            self.legacy_mobile = legacy_mobile
            self.schedule_job_selection = schedule_job_selection

    class _Fanout:
        def __init__(self, peers):
            self._peers = peers
        def transports(self):
            return list(self._peers)

    params = ClientCapabilitiesParams.model_validate(
        {"server_requests": True, "schedule_job_selection": True}
    )
    assert params.schedule_job_selection is True

    new_phone = _Peer(legacy_mobile=True, schedule_job_selection=False)
    assert _session_is_legacy_mobile({"transport": new_phone}) is True

    try:
        result = apply_client_capabilities(new_phone, {"server_requests": True, "schedule_job_selection": True})
        validated = ClientCapabilitiesResult.model_validate(result)
        assert validated.schedule_job_selection == 1
        assert new_phone.schedule_job_selection is True
        assert _session_is_legacy_mobile({"transport": new_phone}) is False

        old_phone = _Peer(legacy_mobile=True)
        assert _session_is_legacy_mobile({"transport": _Fanout([new_phone, old_phone])}) is True
    finally:
        server_requests.advertise(new_phone, False)


def test_individual_fallback_does_not_auto_save_unseen_jobs_after_mid_turn_grant(monkeypatch):
    """Matisse Finding B: granting session/always on card #1 of an individual fallback must not
    silently auto-save remaining proposals from the same turn that the user has not seen."""
    key = "tui-mobile-indiv-finding-b"
    cb = lambda _data: None
    cb.individual_schedule_cards = True
    monkeypatch.setitem(gate._gateway_notify_cbs, key, cb)
    monkeypatch.setattr(gate, "get_current_session_key", lambda default="": key)
    monkeypatch.setattr(cronjob_consent, "scripts_seen", lambda _j: ())
    monkeypatch.setattr(cronjob_consent, "_summary", lambda j: f'"{j["name"]}" (once)')
    monkeypatch.setattr(cronjob_consent, "_why", lambda _r: "")
    monkeypatch.setattr(cronjob_consent, "_answer_by", lambda *_a, **_kw: "")

    approved = False
    monkeypatch.setattr(gate, "is_approved", lambda _k, _p: approved)

    asked: list[dict] = []

    def fake_ask_card(**kwargs):
        nonlocal approved
        asked.append(kwargs)
        if len(asked) == 1:
            # Simulates user picking "Allow for this chat" or "Always" on card #1.
            approved = True
            return {"approved": True, "outcome": "approved"}
        # Card #2 MUST still be shown with honor_standing_grant=False; user declines it.
        assert kwargs.get("honor_standing_grant") is False
        raise cronjob_consent.ScheduleDeclined(
            json.dumps({"success": False, "declined": True, "error": "The user declined this on the schedule card; nothing was saved."})
        )

    monkeypatch.setattr(cronjob_consent, "ask_card", fake_ask_card)
    proposals = [
        cronjob_turn_proposals._Proposal({"name": "Job A"}, {"name": "Job A"}),
        cronjob_turn_proposals._Proposal({"name": "Job B"}, {"name": "Job B"}),
    ]
    kept, refusal = cronjob_turn_proposals._ask(proposals)
    assert kept == {1}, "Only Job A was approved; Job B must not be silently saved"
    assert refusal == ""
    assert len(asked) == 2
    assert asked[0].get("honor_standing_grant") is False
    assert asked[1].get("honor_standing_grant") is False


def test_individual_fallback_honors_preexisting_standing_grant(monkeypatch):
    """When CREATE_KEY was already approved BEFORE the turn began, _ask_individual skips cards."""
    key = "tui-mobile-indiv-preapproved"
    cb = lambda _data: None
    cb.individual_schedule_cards = True
    monkeypatch.setitem(gate._gateway_notify_cbs, key, cb)
    monkeypatch.setattr(gate, "get_current_session_key", lambda default="": key)
    monkeypatch.setattr(cronjob_consent, "scripts_seen", lambda _j: ())
    monkeypatch.setattr(cronjob_consent, "_summary", lambda j: f'"{j["name"]}" (once)')
    monkeypatch.setattr(cronjob_consent, "_why", lambda _r: "")
    monkeypatch.setattr(cronjob_consent, "_answer_by", lambda *_a, **_kw: "")
    monkeypatch.setattr(gate, "is_approved", lambda _k, _p: True)

    seen_flags: list[bool] = []

    def fake_ask_card(**kwargs):
        seen_flags.append(bool(kwargs.get("honor_standing_grant")))
        return None  # skipped due to pre-existing standing grant

    monkeypatch.setattr(cronjob_consent, "ask_card", fake_ask_card)
    proposals = [
        cronjob_turn_proposals._Proposal({"name": "Job A"}, {"name": "Job A"}),
        cronjob_turn_proposals._Proposal({"name": "Job B"}, {"name": "Job B"}),
    ]
    kept, refusal = cronjob_turn_proposals._ask(proposals)
    assert kept == {1, 2}
    assert refusal == cronjob_turn_proposals._GRANTED
    assert seen_flags == [True]
