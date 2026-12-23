"""Ava 3.31.3 Commit 1: reply sound ownership, Mac-origin quiet replies, unique retry/follow-up
event_ids, request-specific collapse IDs, multi-request projection, passive answered-alert
dismissal + background priority-5 hint, and time-sensitive interruption hierarchy."""

from types import SimpleNamespace
import json
import sqlite3
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tests.tui_gateway.test_human_input_push import ask, enrolled as enrolled, pending_jobs  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer, rpc  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tests.tui_gateway.test_mobile_push import Sender, delivery as delivery  # noqa: PLC0414
from tests.tui_gateway.test_mobile_push_lifecycle import activities, register_activity
from tests.tui_gateway.test_mobile_session_parity import live, ordinary as ordinary  # noqa: PLC0414
from tui_gateway import server, server_requests
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import (
    MAX_COLLAPSE_ID_BYTES,
    AlertPreview,
    attention_collapse_id,
    reply_collapse_id,
)
from tui_gateway.mobile_push_provider import APNsProvider


def _alerts(sender):
    return [j for j in sender.jobs if j["kind"] == "alert" and not j["payload"].get("hermex.dismiss")]


def _dismiss_hints(sender):
    return [j for j in sender.jobs if j["payload"].get("hermex.dismiss")]


def test_reply_owns_sound_and_no_alerts_card_stays_15_minutes(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    now[0] += 10
    service.record(scope, run["run_id"], "done", "complete", preview=AlertPreview(title="Chat", reply="All set."))
    finished = now[0]
    service.drain_once()
    done_update = activities(sender)[0]["payload"]["aps"]
    assert done_update["event"] == "update"
    assert done_update["content-state"]["isFinal"] is True
    assert "alert" not in done_update
    assert "sound" not in done_update
    now[0] += 4
    service.drain_once()
    end = activities(sender)[-1]["payload"]["aps"]
    assert end["event"] == "end"
    assert end["dismissal-date"] == finished + 900  # 15 minutes when alerts are off


def test_mac_origin_reply_is_passive_and_silent_while_phone_reply_is_active_with_sound(
    push_service, ordinary, mobile_home, peer
):
    assert "result" in rpc("mobile.session_push.register", **ordinary, preview_enabled=True)
    sid = live(mobile_home, peer)
    # 1) Desktop/Mac submission -> silent passive completion
    server._mobile_push_note_submission(server._sessions[sid], {"text": "sent from mac"})
    server._emit("message.start", sid)
    server._emit("message.complete", sid, {"status": "complete", "text": "Mac reply"})
    push_service.drain_once()
    mac_alert = _alerts(push_service.sender)[-1]
    assert mac_alert["urgent"] == 0
    assert mac_alert["payload"]["aps"]["interruption-level"] == "passive"
    assert mac_alert["payload"]["aps"]["relevance-score"] == 0.2
    assert "sound" not in mac_alert["payload"]["aps"]

    # 2) Phone submission -> active audible completion
    origin = {k: ordinary[k] for k in ("installation_id", "connection_id")}
    server._mobile_push_note_submission(server._sessions[sid], {"origin": origin, "text": "sent from phone"})
    server._emit("message.start", sid)
    server._emit("message.complete", sid, {"status": "complete", "text": "Phone reply"})
    push_service.drain_once()
    phone_alert = _alerts(push_service.sender)[-1]
    assert phone_alert["urgent"] == 1
    assert phone_alert["payload"]["aps"]["interruption-level"] == "active"
    assert phone_alert["payload"]["aps"]["relevance-score"] == 0.7
    assert phone_alert["payload"]["aps"]["sound"] == "default"


def test_time_sensitive_interruption_and_relevance_hierarchy(delivery):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=True)

    # Approval -> time-sensitive, 1.0, audible
    run1 = service.start_run(scope, origin_kind="phone")
    service.record(scope, run1["run_id"], "ask1", "waitingForApproval")
    service.drain_once()
    appr = _alerts(sender)[-1]["payload"]["aps"]
    assert appr["interruption-level"] == "time-sensitive"
    assert appr["relevance-score"] == 1.0
    assert appr["sound"] == "default"

    # Bot Chat [NEEDS YOU] (complete + category='attention') -> time-sensitive, 0.95, audible
    now[0] += 61  # past 60s attention sound window
    run2 = service.start_run(scope, origin_kind="scheduled")
    service.record(scope, run2["run_id"], "needs-you", "complete",
                   preview=AlertPreview(title="Ava", reply="Need your OK"), category="attention")
    service.drain_once()
    needs_you = _alerts(sender)[-1]["payload"]["aps"]
    assert needs_you["interruption-level"] == "time-sensitive"
    assert needs_you["relevance-score"] == 0.95
    assert needs_you["sound"] == "default"

    # Failed -> active, 0.8, audible
    run3 = service.start_run(scope, origin_kind="desktop")
    service.record(scope, run3["run_id"], "err", "failed")
    service.drain_once()
    failed = _alerts(sender)[-1]["payload"]["aps"]
    assert failed["interruption-level"] == "active"
    assert failed["relevance-score"] == 0.8
    assert failed["sound"] == "default"

    # Phone reply -> active, 0.7, audible
    run4 = service.start_run(scope, origin_kind="phone")
    service.record(scope, run4["run_id"], "ok-phone", "complete", preview=AlertPreview(reply="Done"))
    service.drain_once()
    phone = _alerts(sender)[-1]["payload"]["aps"]
    assert phone["interruption-level"] == "active"
    assert phone["relevance-score"] == 0.7
    assert phone["sound"] == "default"

    # Mac reply -> passive, 0.2, silent
    run5 = service.start_run(scope, origin_kind="desktop")
    service.record(scope, run5["run_id"], "ok-mac", "complete", preview=AlertPreview(reply="Done on Mac"))
    service.drain_once()
    mac = _alerts(sender)[-1]["payload"]["aps"]
    assert mac["interruption-level"] == "passive"
    assert mac["relevance-score"] == 0.2
    assert "sound" not in mac

    assert appr["relevance-score"] > needs_you["relevance-score"] > failed["relevance-score"] > phone["relevance-score"] > mac["relevance-score"]


def test_multi_request_projection_request_specific_collapse_ids_and_per_request_delete(enrolled, push_service):
    """Astra guards: ALL open requests project cleanly with request-specific collapse IDs;
    resolving one request NEVER deletes or overwrites another open request."""
    sid, scope, _ = enrolled
    req1 = ask(sid, "approval", {"request_id": "q-1", "choices": ["once", "deny"],
                                 "kind": "tool", "tool_name": "read_file", "risk": "read_only"})
    req2 = ask(sid, "clarify", {"questions": [{"qid": "q2", "question": "Pick a color?"}]})

    jobs = pending_jobs(push_service)
    assert len(jobs) == 2
    by_req = {json.loads(r["payload"])["hermex.destination"]["human_input"]["request_id"]: r for r in jobs}
    assert set(by_req) == {req1["id"], req2["id"]}
    c1, c2 = by_req[req1["id"]]["collapse_id"], by_req[req2["id"]]["collapse_id"]
    assert c1 == attention_collapse_id(req1["id"])
    assert c2 == attention_collapse_id(req2["id"])
    assert c1 != c2
    assert len(c1.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES
    assert len(c2.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES

    run_id = server._sessions[sid]["_mobile_push_run_id"]
    reply_cid = reply_collapse_id(scope.key, run_id)
    assert reply_cid not in {c1, c2}
    assert len(reply_cid.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES

    # Resolve req1 BEFORE either alert is sent -> ONLY req1 is deleted; req2 stays pending untouched!
    assert server_requests.resolve_response({"id": req1["id"], "result": {"choice": "once"}})
    remaining = pending_jobs(push_service)
    assert len(remaining) == 1
    rem_payload = json.loads(remaining[0]["payload"])
    assert rem_payload["hermex.destination"]["human_input"]["request_id"] == req2["id"]
    assert rem_payload["aps"]["alert"]["body"] == "Pick a color?"
    assert rem_payload["hermex.pending_count"] == 1
    assert remaining[0]["collapse_id"] == c2


def test_answered_on_desktop_replaces_delivered_alert_passively_and_sends_background_dismiss_hint(
    enrolled, push_service, tmp_path
):
    """Astra dismissal guard: when an already-delivered ask is answered on Desktop, emit BOTH:
    1) passive replacement with SAME apns-collapse-id, NO actionable category, NO sound;
    2) background priority-5 dismissal hint (crossed cleanly via SQLite outbox to daemon)."""
    sid, _scope, _ = enrolled
    req1 = ask(sid, "approval", {"request_id": "q-1", "choices": ["once", "deny"],
                                 "kind": "tool", "tool_name": "read_file", "risk": "read_only"})
    req2 = ask(sid, "clarify", {"questions": [{"qid": "q2", "question": "Still open?"}]})

    # Deliver BOTH asks to APNs.
    push_service.drain_once()
    sent_asks = _alerts(push_service.sender)
    assert len(sent_asks) == 2
    ask1_cid = attention_collapse_id(req1["id"])
    ask2_cid = attention_collapse_id(req2["id"])
    assert {j["collapse_id"] for j in sent_asks} == {ask1_cid, ask2_cid}

    # Answer ONLY req1 on Desktop (explicit Desktop transport).
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response(
        {"id": req1["id"], "result": {"choice": "once"}},
        SimpleNamespace(client="desktop"),
    )

    # Simulate a separate standalone mobile-push daemon process draining the shared SQLite outbox!
    daemon_sender = Sender()
    daemon = PushService(push_service.store.path, daemon_sender)
    try:
        daemon.drain_once()
    finally:
        daemon.close()

    # req2 MUST NOT be re-alerted or dismissed; ONLY req1 gets passive replacement + background hint!
    replacements = [j for j in daemon_sender.jobs if j["payload"].get("hermex.status") == "resolved"]
    hints = _dismiss_hints(daemon_sender)
    new_asks = [j for j in daemon_sender.jobs if j["payload"].get("hermex.status") in {"waitingForApproval", "waitingForClarification"}]
    assert new_asks == []
    assert len(replacements) == 1
    assert len(hints) == 1

    rep = replacements[0]
    assert rep["collapse_id"] == ask1_cid  # overwrites req1 in place!
    assert rep["urgent"] == 0
    rep_aps = rep["payload"]["aps"]
    assert rep_aps["interruption-level"] == "passive"
    assert rep_aps["relevance-score"] == 0.0
    assert "sound" not in rep_aps
    assert "category" not in rep_aps  # strips Allow/Deny buttons on 3.31.2+
    assert "human_input" not in rep["payload"]["hermex.destination"]
    assert rep_aps["alert"]["body"] == "Resolved on your Mac."

    hint = hints[0]
    assert hint["urgent"] == 0
    assert hint["payload"]["aps"] == {"content-available": 1}
    assert hint["payload"]["hermex.dismiss"] == {
        "version": 1,
        "request_id": req1["id"],
        "collapse_id": ask1_cid,
        "reason": "resolved",
    }

    # Verify APNsProvider wire headers for BOTH jobs (priority 5; background push-type for hint!).
    key = ec.generate_private_key(ec.SECP256R1())
    key_path = tmp_path / "test.p8"
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    key_path.chmod(0o600)
    captured = []
    provider = APNsProvider(
        {"team_id": "8AA929B9Q5", "key_id": "TESTKEY123", "private_key_path": str(key_path)},
        client=httpx.Client(transport=httpx.MockTransport(lambda req: (captured.append(req), httpx.Response(200, json={}))[1])),
    )
    try:
        assert provider.send(rep).outcome == "accepted"
        assert provider.send(hint).outcome == "accepted"
    finally:
        provider.close()
    assert captured[0].headers["apns-push-type"] == "alert"
    assert captured[0].headers["apns-priority"] == "5"
    assert captured[0].headers["apns-collapse-id"] == ask1_cid
    assert captured[1].headers["apns-push-type"] == "background"
    assert captured[1].headers["apns-priority"] == "5"
    assert captured[1].headers["apns-topic"] == "co.cloudseed.hermex.ava"


def test_passive_replacement_redacts_when_previews_turned_off_after_enqueue(enrolled, push_service):
    sid, _scope, ids = enrolled
    req = ask(sid, "clarify", {"questions": [{"qid": "q1", "question": "Private question?"}]})
    push_service.drain_once()
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response({"id": req["id"], "result": {"answers": {"q1": "yes"}}})
    # Narrow previews to False before the daemon drains the passive replacement!
    refresh = {k: ids[k] for k in ("installation_id", "connection_id", "device_token", "environment")}
    assert rpc("mobile.push.refresh", **refresh, preview_enabled=False)["result"]["updated"] == 1
    push_service.drain_once()
    replacements = [j for j in push_service.sender.jobs if j["payload"].get("hermex.status") == "resolved"]
    assert len(replacements) == 1
    rep_aps = replacements[0]["payload"]["aps"]
    assert rep_aps["alert"] == {"title": "Hermex Ava", "body": "Request handled."}
    assert "category" not in rep_aps and "sound" not in rep_aps


def test_repeat_transitions_and_retries_get_unique_event_ids_without_dedup_drops(
    push_service, ordinary, mobile_home, peer
):
    """Genuine repeat states (e.g. tool -> thinking -> same tool -> thinking) never get dropped by event dedup."""
    assert "result" in rpc("mobile.session_push.register", **ordinary, preview_enabled=True)
    sid = live(mobile_home, peer)
    server._emit("message.start", sid)
    run_id = server._sessions[sid]["_mobile_push_run_id"]
    activity = {
        "installation_id": ordinary["installation_id"],
        "connection_id": ordinary["connection_id"],
        "profile": "ops",
        "stored_session_id": "ordinary-root",
        "environment": "production",
        "activity_token": "cd" * 32,
        "activity_id": "live-repeat",
        "run_id": run_id,
    }
    assert "result" in rpc("mobile.session_activity.register", **activity)
    # Repeat identical tool -> thinking -> identical tool without seq numbers: both transitions must record!
    server._emit("tool.start", sid, {"tool_id": "t1", "name": "read_file", "args": {"path": "a.py"}})
    assert server._sessions[sid]["_mobile_push_status"] == "usingTool"
    server._emit("tool.complete", sid, {"tool_id": "t1", "name": "read_file"})
    assert server._sessions[sid]["_mobile_push_status"] == "thinking"
    server._emit("tool.start", sid, {"tool_id": "t2", "name": "read_file", "args": {"path": "a.py"}})
    assert server._sessions[sid]["_mobile_push_status"] == "usingTool"
    server._emit("tool.complete", sid, {"tool_id": "t2", "name": "read_file"})
    assert server._sessions[sid]["_mobile_push_status"] == "thinking"
    with push_service.store._lock:
        events = [row[0] for row in push_service.store._db.execute("SELECT event_id FROM events").fetchall()]
    assert len([e for e in events if ":tool.start:" in e]) == 2
    assert len([e for e in events if ":tool.complete:" in e]) == 2


def test_live_activity_does_not_double_alert_when_question_alert_covers_it(enrolled, push_service):
    """P2-1: one alert lease + one live card + one question -> alert delivers, card carries NO aps.alert."""
    import time
    sid, scope, ids = enrolled
    now = [time.time()]
    push_service._clock = lambda: now[0]
    push_service.store.clock = lambda: now[0]
    run_id = server._sessions[sid]["_mobile_push_run_id"]
    from gateway.session_identity import authenticated_principal_digest as _principal_digest
    principal = _principal_digest({"user_id": "test-user", "provider": "test-auth"})
    push_service.store.register(
        principal, scope,
        installation_id=ids["installation_id"], connection_id=ids["connection_id"],
        token="cc" * 32, environment="production",
        kind="activity", activity_id="live-no-double-alert", run_id=run_id,
    )
    now[0] += 2
    push_service.drain_once()
    push_service.sender.jobs.clear()

    # 1) Approval with live card: alert fires once; card update has NO aps.alert.
    req = ask(sid, "approval", {"request_id": "q-nodup", "choices": ["once", "deny"],
                                "kind": "tool", "tool_name": "read_file", "risk": "read_only"})
    now[0] += 2
    push_service.drain_once()
    alert_jobs = _alerts(push_service.sender)
    act_jobs = activities(push_service.sender)
    assert len(alert_jobs) == 1
    assert alert_jobs[0]["collapse_id"] == attention_collapse_id(req["id"])
    assert "alert" in alert_jobs[0]["payload"]["aps"]
    assert len(act_jobs) == 1
    assert act_jobs[0]["payload"]["aps"]["content-state"]["pendingInput"]["request_id"] == req["id"]
    assert "alert" not in act_jobs[0]["payload"]["aps"]

    # 2) Also verify activity claimed BEFORE alert is claimed still suppresses card aps.alert.
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response(
        {"id": req["id"], "result": {"choice": "once"}}, SimpleNamespace(client="desktop"),
    )
    now[0] += 2
    push_service.drain_once()
    push_service.sender.jobs.clear()

    req2 = ask(sid, "clarify", {"questions": [{"qid": "q1", "question": "Only one banner?"}]})
    now[0] += 2
    # Force activity job earlier in priority order so claim() picks activity before alert.
    with push_service.store.transaction() as db:
        db.execute("UPDATE outbox SET next_attempt=next_attempt-10 WHERE subscription_id IN (SELECT id FROM subscriptions WHERE kind='activity')")
    first = push_service.store.claim()
    assert first is not None and first["kind"] == "activity"
    assert first["payload"]["aps"]["content-state"]["pendingInput"]["request_id"] == req2["id"]
    assert "alert" not in first["payload"]["aps"]


def test_closing_host_setup_and_superseded_or_orphaned_runs_dismisses_delivered_alerts(
    enrolled, push_service, delivery
):
    """P2-2: _close must dismiss already-delivered attention alerts AFTER deleting pending outbox rows."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    sid, _scope, _ids = enrolled
    # A) Sessionless host setup (display.install.sudo): delivered alert MUST get passive dismissal + hint on close!
    token = set_hermes_home_override(server._sessions[sid]["profile_home"])
    try:
        sudo_req = ask("", "display.install.sudo", {"profile_key": "host-close-test"})
    finally:
        reset_hermes_home_override(token)
    try:
        push_service.drain_once()
        assert len(_alerts(push_service.sender)) == 1
        push_service.sender.jobs.clear()

        assert server_requests.resolve_response({"id": sudo_req["id"], "result": {"value": ""}})
        push_service.drain_once()
        replacements = [j for j in push_service.sender.jobs if j["payload"].get("hermex.status") == "resolved"]
        hints = _dismiss_hints(push_service.sender)
        assert len(replacements) == 1
        assert replacements[0]["collapse_id"] == attention_collapse_id(sudo_req["id"])
        assert "sound" not in replacements[0]["payload"]["aps"]
        assert "category" not in replacements[0]["payload"]["aps"]
        assert len(hints) == 1
        assert hints[0]["payload"]["hermex.dismiss"]["request_id"] == sudo_req["id"]
    finally:
        server_requests.cancel("")

    # B) Superseded run & C) Orphaned run: delivered ask alerts MUST be dismissed on _close!
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=True)

    run1 = service.start_run(scope)
    t1 = {"version": 1, "request_id": "srq-superseded", "method": "approval", "session_id": "rt",
          "request_epoch": "ep", "request_revision": 1, "created_at": now[0], "expires_at": now[0] + 300,
          "category": "HERMEX_APPROVAL_V1", "allowed_actions": ["open", "deny", "once"]}
    p1 = AlertPreview(title="Chat", attention={"count": 1, "primary": t1, "nearest_expires_at": now[0] + 300})
    service.record(scope, run1["run_id"], "ask-sup", "waitingForApproval", preview=p1)
    service.drain_once()
    assert len(_alerts(sender)) == 1
    sender.jobs.clear()

    # Supersede run1 with run2 -> _close(run1, "superseded") must emit passive cancellation + dismiss hint!
    run2 = service.start_run(scope)
    service.drain_once()
    reps = [j for j in sender.jobs if j["payload"].get("hermex.status") == "resolved"]
    hints = _dismiss_hints(sender)
    assert len(reps) == 1
    assert reps[0]["collapse_id"] == attention_collapse_id("srq-superseded")
    assert reps[0]["payload"]["hermex.resolved_reason"] == "cancelled"
    assert reps[0]["payload"]["aps"]["alert"]["body"] == "Request cancelled."
    assert len(hints) == 1
    assert hints[0]["payload"]["hermex.dismiss"]["request_id"] == "srq-superseded"

    # Orphan run2 -> _close(run2, "orphaned") must also dismiss its delivered alert!
    sender.jobs.clear()
    t2 = {**t1, "request_id": "srq-orphaned", "expires_at": now[0] + 60}
    p2 = AlertPreview(title="Chat", attention={"count": 1, "primary": t2, "nearest_expires_at": now[0] + 60})
    service.record(scope, run2["run_id"], "ask-orph", "waitingForApproval", preview=p2)
    service.drain_once()
    assert len(_alerts(sender)) == 1
    sender.jobs.clear()

    now[0] += 300  # past idle grace
    assert service.store.reconcile_orphans(set(), set()) == 1
    service.drain_once()
    reps2 = [j for j in sender.jobs if j["payload"].get("hermex.status") == "resolved"]
    hints2 = _dismiss_hints(sender)
    assert len(reps2) == 1
    assert reps2[0]["collapse_id"] == attention_collapse_id("srq-orphaned")
    assert reps2[0]["payload"]["hermex.resolved_reason"] == "cancelled"
    assert len(hints2) == 1
    assert hints2[0]["payload"]["hermex.dismiss"]["request_id"] == "srq-orphaned"


def test_failed_db_record_does_not_mark_question_announced_so_retry_alerts(enrolled, push_service, monkeypatch):
    """P2-3: a transient SQLite failure in record() must not consume the announced marker."""
    sid, _scope, _ = enrolled
    original_record = push_service.store.record
    attempts = [0]

    def flaky_record(*args, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original_record(*args, **kwargs)

    monkeypatch.setattr(push_service.store, "record", flaky_record)
    frame = ask(sid, "clarify", {"questions": [{"qid": "q1", "question": "Survived DB lock?"}]})
    # First projection failed -> nothing queued AND request NOT marked announced!
    assert pending_jobs(push_service) == []
    assert frame["id"] not in server._sessions[sid].get("_mobile_push_projected_targets", {})

    # Retry succeeds -> question alert IS queued and marker is now saved!
    server._mobile_push_capture(frame)
    jobs = pending_jobs(push_service)
    assert len(jobs) == 1
    payload = json.loads(jobs[0]["payload"])
    assert payload["hermex.destination"]["human_input"]["request_id"] == frame["id"]
    assert payload["aps"]["alert"]["body"] == "Survived DB lock?"
    assert frame["id"] in server._sessions[sid]["_mobile_push_projected_targets"]


def test_phone_ws_and_unknown_transport_answers_never_say_resolved_on_your_mac(enrolled, push_service):
    """P2-4: in-chat phone WS answers and unknown transports never mislabel as 'Resolved on your Mac.'."""
    sid, _scope, _ = enrolled

    # 1) Unknown transport (e.g. stripped UA or no transport) -> fallback "Handled."
    req_unknown = ask(sid, "approval", {"request_id": "q-unk", "choices": ["once", "deny"],
                                        "kind": "tool", "tool_name": "read_file", "risk": "read_only"})
    push_service.drain_once()
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response(
        {"id": req_unknown["id"], "result": {"choice": "once"}},
        SimpleNamespace(client="unknown"),
    )
    assert server_requests.resolved_source(req_unknown["id"]) == ""
    push_service.drain_once()
    rep_unk = next(j for j in push_service.sender.jobs if j["payload"].get("hermex.status") == "resolved")
    assert rep_unk["payload"]["aps"]["alert"]["body"] == "Handled."

    # 2) Phone WS transport (in-chat iOS answer over WS, mobile=False) -> "Answered on your phone." (never Mac!)
    push_service.sender.jobs.clear()
    req_phone = ask(sid, "clarify", {"questions": [{"qid": "q1", "question": "Answered in iOS chat?"}]})
    push_service.drain_once()
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response(
        {"id": req_phone["id"], "result": {"answers": {"q1": "yes"}}},
        SimpleNamespace(client="phone"),
    )
    assert server_requests.resolved_source(req_phone["id"]) == "mobile"
    push_service.drain_once()
    rep_phone = next(j for j in push_service.sender.jobs if j["payload"].get("hermex.status") == "resolved")
    assert rep_phone["payload"]["aps"]["alert"]["body"] == "Answered on your phone."

    # 3) Explicit Desktop transport -> "Resolved on your Mac."
    push_service.sender.jobs.clear()
    req_mac = ask(sid, "approval", {"request_id": "q-mac", "choices": ["once", "deny"],
                                    "kind": "tool", "tool_name": "read_file", "risk": "read_only"})
    push_service.drain_once()
    push_service.sender.jobs.clear()
    assert server_requests.resolve_response(
        {"id": req_mac["id"], "result": {"choice": "once"}},
        SimpleNamespace(desktop_local=True),
    )
    assert server_requests.resolved_source(req_mac["id"]) == "desktop"
    push_service.drain_once()
    rep_mac = next(j for j in push_service.sender.jobs if j["payload"].get("hermex.status") == "resolved")
    assert rep_mac["payload"]["aps"]["alert"]["body"] == "Resolved on your Mac."


def test_multiple_open_questions_keep_each_questions_own_deadline(enrolled, push_service):
    """P2-5: a 3000s question queued alongside a 60s question keeps its own 3000s outbox expiry."""
    sid, _scope, _ = enrolled
    server_requests.send_async(
        "clarify", sid, {"questions": [{"qid": "short", "question": "Short 60s?"}]},
        lambda _r: None, timeout=60,
    )
    short_req = server_requests.open_requests(sid)[-1]
    server_requests.send_async(
        "approval", sid,
        {"request_id": "q-long", "choices": ["once", "deny"], "kind": "tool",
         "tool_name": "read_file", "risk": "read_only"},
        lambda _r: None, timeout=3000,
    )
    long_req = server_requests.open_requests(sid)[-1]

    by_req = {
        json.loads(r["payload"])["hermex.destination"]["human_input"]["request_id"]: r
        for r in pending_jobs(push_service)
    }
    assert set(by_req) == {short_req["id"], long_req["id"]}
    short_exp = short_req["params"]["expires_at"]
    long_exp = long_req["params"]["expires_at"]
    assert by_req[short_req["id"]]["expires_at"] == pytest.approx(short_exp, abs=1.0)
    assert by_req[long_req["id"]]["expires_at"] == pytest.approx(long_exp, abs=1.0)
    assert by_req[long_req["id"]]["expires_at"] > short_exp + 2000
    assert json.loads(by_req[long_req["id"]]["payload"])["hermex.nearest_expires_at"] == pytest.approx(long_exp, abs=1.0)

    # Settling the 60s question preserves the 3000s question's own deadline in its payload & outbox row.
    assert server_requests.resolve_response({"id": short_req["id"], "result": {"answers": {"short": "ok"}}})
    remaining = pending_jobs(push_service)
    assert len(remaining) == 1
    assert remaining[0]["expires_at"] == pytest.approx(long_exp, abs=1.0)
    assert json.loads(remaining[0]["payload"])["hermex.nearest_expires_at"] == pytest.approx(long_exp, abs=1.0)
