"""ActivityKit completion contracts through the real store/worker, with no Apple traffic."""
import hashlib
import json
import uuid
from itertools import pairwise

import pytest

from tests.tui_gateway.test_mobile_push import Sender, delivery as delivery  # noqa: PLC0414
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import AlertPreview, activity_payload
from tui_gateway.mobile_push_provider import DeliveryResult


def register_activity(service, scope, ids, run_id, name="live"):
    return service.register("p", scope, **ids, token="cc" * 32, environment="production",
                            kind="activity", activity_id=name, run_id=run_id)


def expire_activity_lease(service, receipt, expires):
    with service.store.transaction() as db:
        db.execute("UPDATE subscriptions SET expires_at=? WHERE id=?", (expires, receipt["subscription_id"]))


def activities(sender):
    return [j for j in sender.jobs if j["kind"] == "activity"]


@pytest.mark.parametrize("status,extra", [("complete", {}), ("failed", {}),
    ("cancelled", {"closed_reason": "orphaned"}), ("cancelled", {"activity_expired": True})])
def test_finished_card_deadline_is_finish_not_dispatch(status, extra):
    scope = Scope("native_session", "default", "chat")
    run = {"run_id": "run", "status": status, "started_at": 1800000000,
           "updated_at": 1800000030, **extra}
    payload = activity_payload(run, scope, 1800000900)
    assert payload["aps"]["dismissal-date"] == 1800000150


def test_done_lights_island_once_then_ends_four_seconds_later_while_reply_owns_sound(delivery):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=True)
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    now[0] += 1572
    service.record(scope, run["run_id"], "done", "complete",
                   preview=AlertPreview(title="Private title", reply="Private reply", plan_done=3, plan_total=3))
    finished = now[0]
    service.drain_once()
    first = activities(sender)[0]["payload"]["aps"]
    assert first["event"] == "update"
    assert first["content-state"]["isFinal"] is True
    assert "alert" not in first  # reply owns the sound; no generic "Ava · Done" alert
    assert first["content-state"]["sessionTitle"] == "Private title"
    assert first["content-state"]["responseExcerpt"] == "Private reply"
    completion = next(j for j in sender.jobs if j["kind"] == "alert")["payload"]["aps"]
    assert completion["interruption-level"] == "active"
    assert completion["sound"] == "default"
    now[0] += 3
    service.drain_once()
    assert len(activities(sender)) == 1
    now[0] += 1
    service.drain_once()
    end = activities(sender)[-1]["payload"]["aps"]
    assert end["event"] == "end" and "alert" not in end
    assert end["dismissal-date"] == finished + 4
    assert end["timestamp"] > first["timestamp"]


@pytest.mark.parametrize("status", ["complete", "failed", "cancelled"])
def test_terminal_survives_worker_restart_beyond_job_and_lease_expiry(tmp_path, status):
    now = [1800000000.0]
    path = tmp_path / "outbox.sqlite"
    sender = Sender()
    scope = Scope("native_session", "default", "chat")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    service = PushService(path, sender, clock=lambda: now[0])
    run = service.start_run(scope)
    for name in ("one", "two"):
        register_activity(service, scope, ids, run["run_id"], name)
    now[0] += 15
    service.record(scope, run["run_id"], "terminal", status)
    finished = now[0]
    service.close()
    now[0] += 8 * 3600 + 60  # worker missed both one-hour outbox and eight-hour lease
    service = PushService(path, sender, clock=lambda: now[0])
    try:
        service.drain_once()
        ends = [j for j in activities(sender) if j["payload"]["aps"]["event"] == "end"]
        assert len(ends) == 2
        expected_dismiss = finished + (900 if status == "complete" else 120)
        assert all(j["payload"]["aps"]["dismissal-date"] == expected_dismiss for j in ends)
        assert all("alert" not in j["payload"]["aps"] for j in ends)
        service.drain_once()
        assert len(activities(sender)) == 2
    finally:
        service.close()


def test_missed_lifetime_window_still_ends_projection_without_ending_run(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    now[0] += 8 * 3600 + 600
    service.drain_once()
    jobs = activities(sender)
    assert len(jobs) == 1 and jobs[0]["payload"]["aps"]["event"] == "end"
    content = jobs[0]["payload"]["aps"]["content-state"]
    assert content["activityExpired"] is True
    assert service.current_run(scope)["status"] == "starting"
    assert not [j for j in sender.jobs if j["kind"] == "alert"]


def test_terminal_recorded_after_lease_expiry_still_owns_end(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    now[0] += 8 * 3600 + 20
    service.record(scope, run["run_id"], "done", "failed")
    service.drain_once()
    jobs = activities(sender)
    assert len(jobs) == 1
    assert jobs[0]["payload"]["aps"].get("event") == "end"
    assert jobs[0]["payload"]["aps"]["content-state"].get("status") == "failed"


def test_uncertain_done_send_never_emits_generic_alert_and_end_keeps_retrying(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    now[0] += 2
    service.record(scope, run["run_id"], "done", "complete")
    sender.result = DeliveryResult("retry", "transport")
    for _ in range(12):
        service.drain_once()
        now[0] += 901
    assert sum("alert" in j["payload"]["aps"] for j in activities(sender)) == 0
    sender.result = DeliveryResult("accepted")
    service.drain_once()
    assert activities(sender)[-1]["payload"]["aps"]["event"] == "end"


def test_one_sound_is_scoped_to_device_and_run_even_with_duplicate_activities(delivery):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production")
    other = {**ids, "installation_id": str(uuid.uuid4())}
    service.register("p", scope, **other, token="bb" * 32, environment="production")
    run = service.start_run(scope)
    for name in ("one", "two"):
        register_activity(service, scope, ids, run["run_id"], name)
    now[0] += 5
    service.record(scope, run["run_id"], "done", "complete")
    service.drain_once()
    alerts = {j["token"]: j["payload"]["aps"] for j in sender.jobs if j["kind"] == "alert"}
    assert alerts["aa" * 32]["sound"] == "default"
    assert alerts["aa" * 32]["interruption-level"] == "active"
    assert alerts["bb" * 32]["sound"] == "default"
    assert alerts["bb" * 32]["interruption-level"] == "active"
    assert sum("alert" in j["payload"]["aps"] for j in activities(sender)) == 0
    now[0] += 4
    service.drain_once()
    assert sum(j["payload"]["aps"]["event"] == "end" for j in activities(sender)) == 2


@pytest.mark.parametrize("seconds,status,subtitle", [(1500, "complete", None),
    (1501, "complete", "Done · 25m 01s · 3 steps"), (1572, "complete", "Done · 26m 12s · 3 steps"),
    (1572, "failed", None)])
@pytest.mark.parametrize("previews", [False, True])
def test_long_successful_run_subtitle_survives_privacy_at_dispatch(delivery, seconds, status, subtitle, previews):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=previews)
    run = service.start_run(scope)
    now[0] += seconds
    service.record(scope, run["run_id"], "done", status,
                   preview=AlertPreview(title="PRIVATE", reply="PRIVATE", plan_total=3))
    if previews:
        service.refresh("p", **ids, token=None, environment="production", preview_enabled=False,
                        accepts_scope=lambda _: True)
    service.drain_once()
    aps = sender.jobs[-1]["payload"]["aps"]
    assert aps["alert"].get("subtitle") == subtitle
    assert "PRIVATE" not in json.dumps(aps)


def test_long_step_heartbeat_refreshes_stale_date_without_changing_content(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "tool", "usingTool", preview=AlertPreview(step="Long command"))
    now[0] += 10
    service.drain_once()
    first = activities(sender)[-1]["payload"]["aps"]["content-state"]
    now[0] += 109
    service.drain_once()
    assert len(activities(sender)) == 1
    now[0] += 2
    service.drain_once()
    assert len(activities(sender)) == 2
    heartbeat = activities(sender)[-1]
    assert heartbeat["urgent"] == 0
    assert heartbeat["payload"]["aps"]["content-state"] == first
    assert heartbeat["payload"]["aps"]["stale-date"] == int(now[0] + 120)
    now[0] += 99
    service.drain_once()
    assert len(activities(sender)) == 2
    now[0] += 1
    service.drain_once()
    assert len(activities(sender)) == 3
    service.record(scope, run["run_id"], "done", "failed")
    service.drain_once()
    now[0] += 200
    service.drain_once()
    assert len(activities(sender)) == 4


@pytest.mark.parametrize("status", ["starting", "thinking", "responding", "usingTool"])
def test_quiet_running_phase_heartbeat_keeps_activity_fresh(delivery, status):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "phase", status)
    now[0] += 10
    service.drain_once()
    first = activities(sender)[-1]["payload"]["aps"]
    now[0] += 109
    service.drain_once()
    assert len(activities(sender)) == 1
    now[0] += 2
    assert service.record(scope, run["run_id"], "same-phase", status) is False
    service.drain_once()
    assert len(activities(sender)) == 2
    heartbeat = activities(sender)[-1]
    assert heartbeat["urgent"] == 0  # APNs priority 5
    assert heartbeat["payload"]["aps"]["event"] == "update"
    assert heartbeat["payload"]["aps"]["content-state"] == first["content-state"]
    assert heartbeat["payload"]["aps"]["stale-date"] == int(now[0] + 120)
    now[0] += 99
    service.drain_once()
    assert len(activities(sender)) == 2
    now[0] += 1
    service.drain_once()
    assert len(activities(sender)) == 3


@pytest.mark.parametrize("status", ["starting", "thinking", "responding", "usingTool"])
def test_quiet_phase_heartbeat_stops_after_four_hours_without_blocking_end(delivery, status):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "phase", status)
    now[0] += 10
    service.drain_once()
    first = activities(sender)[-1]["payload"]["aps"]["content-state"]
    now[0] = run["started_at"] + 4 * 3600
    service.drain_once()
    assert len(activities(sender)) == 2
    assert activities(sender)[-1]["payload"]["aps"]["content-state"] == first
    now[0] += 100
    service.drain_once()
    assert len(activities(sender)) == 2
    assert service.current_run(scope)["status"] == status
    now[0] += 1
    service.record(scope, run["run_id"], "done", "complete")
    finished = now[0]
    service.drain_once()
    assert activities(sender)[-1]["payload"]["aps"]["content-state"]["isFinal"] is True
    now[0] += 4
    service.drain_once()
    end = activities(sender)[-1]["payload"]["aps"]
    assert end["event"] == "end" and "alert" not in end
    assert end["dismissal-date"] == finished + 900


@pytest.mark.parametrize("fence", ["terminal", "revoked", "expired", "changed_owner", "orphan", "attention_deadline"])
def test_quiet_phase_heartbeat_respects_lifecycle_fences(delivery, fence):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    receipt = register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "tool", "usingTool")
    now[0] += 10
    service.drain_once()
    assert len(activities(sender)) == 1
    actions = {
        "terminal": lambda: service.record(scope, run["run_id"], "done", "failed"),
        "revoked": lambda: service.unregister("p", **ids, subscription_id=receipt["subscription_id"]),
        "expired": lambda: expire_activity_lease(service, receipt, now[0] + 50),
        "changed_owner": lambda: setattr(service.store, "owner", "replacement-owner"),
        "orphan": lambda: setattr(service, "live_runs", lambda: (set(), set())),
        "attention_deadline": lambda: service.record(scope, run["run_id"], "ask", "waitingForApproval",
            preview=AlertPreview(attention={"count": 1, "primary": {"category": "HERMEX_APPROVAL_V1"},
                                            "nearest_expires_at": now[0] + 30})),
    }
    actions[fence]()
    if fence == "attention_deadline":
        now[0] += 1
        service.drain_once()
        assert activities(sender)[-1]["payload"]["aps"]["stale-date"] == int(now[0] + 29)
    now[0] += 121
    service.drain_once()
    assert not [j for j in activities(sender)[1:]
                if not j["payload"]["aps"]["content-state"]["isFinal"]
                and j["payload"]["aps"]["content-state"]["status"] == "usingTool"]
    sent = len(activities(sender))
    now[0] += 121
    service.drain_once()
    assert len(activities(sender)) == sent


@pytest.mark.parametrize("status", ["starting", "thinking", "responding", "usingTool"])
@pytest.mark.parametrize("runtime", ["held_idle", "unknown", "unavailable"])
def test_heartbeat_requires_positive_turn_liveness(delivery, status, runtime):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "phase", status)
    now[0] += 10
    service.drain_once()
    assert len(activities(sender)) == 1

    def runtime_snapshot():
        if runtime == "unavailable":
            raise RuntimeError("fixture runtime unavailable")
        return {run["run_id"]}, set()

    service.live_runs = None if runtime == "unknown" else runtime_snapshot
    now[0] += 109
    service.drain_once()  # refresh the sweep cadence without refreshing the activity
    now[0] += 2
    service.drain_once()
    assert len(activities(sender)) == 1
    assert service.current_run(scope)["status"] == status


@pytest.mark.parametrize("outcome", ["accepted", "retry", "invalid", "failed"])
@pytest.mark.parametrize("event", ["alert", "start", "update", "end"])
def test_shape_audit_is_content_free_and_correlates_each_attempt(delivery, outcome, event):
    service, sender, now, ids, scope = delivery
    reason = {"accepted": "", "retry": "provider_unavailable", "invalid": "token_invalid",
              "failed": "provider_rejected"}[outcome]
    sender.result = DeliveryResult(outcome, reason)
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=True)
    if event == "start":
        scope = Scope("native_session", "ops", "root")
        service.store.set_origin(scope, "p", **ids)
        service.register_start_token("p", **ids, token="ee" * 32, environment="production")
    run = service.start_run(scope, continuation=event == "start")
    if event in {"update", "end"}:
        register_activity(service, scope, ids, run["run_id"])
    if event != "start":
        service.record(scope, run["run_id"], "PRIVATE_EVENT", "thinking" if event == "update" else "complete",
                       preview=AlertPreview(title="PRIVATE_TITLE", reply="PRIVATE_BODY"))
    if event == "update":
        now[0] += 10
    elif event == "end":
        # Isolate END from the separate final UPDATE and completion alert.
        service.unregister("p", **ids, kind="alert")
        now[0] += 121
    service.drain_once()
    audit = service.store.path.parent / "push-shape-audit.jsonl"
    assert audit.is_file()
    text = audit.read_text()
    records = [json.loads(line) for line in text.splitlines()]
    assert len(records) == 1
    job = sender.jobs[0]
    expected = {
        "kind": job["kind"], "status": "starting" if event == "start" else "thinking" if event == "update" else "complete",
        "title_length": len(job["payload"]["aps"].get("alert", {}).get("title", "")),
        "body_length": len(job["payload"]["aps"].get("alert", {}).get("body", "")),
        "event_id": hashlib.sha256(job["event_id"].encode()).hexdigest(),
        "outcome": outcome, "provider_reason": reason, "sent_at": now[0], "event": "" if event == "alert" else event,
        "run_id": hashlib.sha256(f"{scope.key}\0{run['run_id']}".encode()).hexdigest(),
        "provider_status": {"accepted": "success", "retry": "transient_failure", "invalid": "invalid_token",
                            "failed": "rejected"}[outcome]}
    if event != "alert":
        expected["timestamp"] = int(now[0])
    if event in {"update", "end"}:
        expected["act"] = hashlib.sha256(b"live").hexdigest()[:8]
    if event == "end":
        expected["dismissal_date"] = int(run["started_at"] + 4)
    assert records[0] == expected
    assert all(value not in text for value in ("PRIVATE_TITLE", "PRIVATE_BODY", "PRIVATE_EVENT", "aa" * 32,
                                               "cc" * 32, "ee" * 32, run["run_id"], ids["installation_id"]))
    # The lifecycle ledger remains useful after ordinary outbox/run retention.
    now[0] += 31 * 86400
    service.store.maintain()
    assert audit.read_text() == text
    with service.store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.parametrize("outcome,reason,category", [
    ("retry", "transport", "transient_failure"),
    ("retry", "provider_expired", "transient_failure"),
    ("retry", "provider_unavailable", "transient_failure"),
    ("invalid", "token_invalid", "invalid_token"),
    ("failed", "provider_rejected", "rejected"),
    ("failed", "invalid_channel", "local_failure"),
    ("retry", "PRIVATE_PROVIDER_DETAILS", "transient_failure"),
])
def test_shape_audit_allows_only_fixed_provider_reasons(delivery, outcome, reason, category):
    service, sender, _, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production")
    run = service.start_run(scope)
    service.record(scope, run["run_id"], "done", "complete")
    sender.result = DeliveryResult(outcome, reason)
    service.drain_once()
    text = (service.store.path.parent / "push-shape-audit.jsonl").read_text()
    record = json.loads(text)
    assert record.get("provider_status") == category
    assert record.get("provider_reason") == ("other" if reason == "PRIVATE_PROVIDER_DETAILS" else reason)
    assert "PRIVATE_PROVIDER_DETAILS" not in text


def test_registered_push_started_activity_gets_silent_late_end(delivery):
    service, sender, now, ids, _scope = delivery
    scope = Scope("native_session", "ops", "root")
    service.store.set_origin(scope, "p", **ids)
    service.register_start_token("p", **ids, token="ee" * 32, environment="production")
    run = service.start_run(scope, continuation=True)
    service.drain_once()
    assert [j["kind"] for j in sender.jobs] == ["activity_start"]
    now[0] += 10
    service.record(scope, run["run_id"], "done", "complete")
    finished = now[0]
    now[0] += 3601
    register_activity(service, scope, ids, run["run_id"])
    service.drain_once()
    end = activities(sender)[-1]["payload"]["aps"]
    assert end["event"] == "end" and "alert" not in end
    assert end["dismissal-date"] == finished + 120


def test_end_obligation_recovers_an_expired_outbox_job(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    receipt = register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "failed", "failed")
    with service.store.transaction() as db:
        db.execute("UPDATE outbox SET expires_at=? WHERE subscription_id=?", (now[0] - 1, receipt["subscription_id"]))
    service.drain_once()
    assert len(activities(sender)) == 1
    assert activities(sender)[0]["payload"]["aps"]["event"] == "end"


def test_claim_without_ack_survives_restart_and_still_ends_silently(delivery):
    from tui_gateway.mobile_push_store import PushStore
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "done", "complete")
    claimed = service.store.claim()
    assert claimed is not None and "alert" not in claimed["payload"]["aps"]
    now[0] += 31
    restarted = PushStore(service.store.path, lambda: now[0])
    try:
        restarted.maintain()
        end = restarted.claim()
        assert end["payload"]["aps"]["event"] == "end"
        assert "alert" not in end["payload"]["aps"]
        restarted.finish(end, DeliveryResult("accepted"))
    finally:
        restarted.close()
    service.drain_once()
    assert sender.jobs == []


def test_late_registration_after_reply_alert_does_not_sound_again(delivery):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production")
    run = service.start_run(scope)
    service.record(scope, run["run_id"], "done", "complete")
    service.drain_once()
    assert sender.jobs[0]["payload"]["aps"]["sound"] == "default"
    now[0] += 1
    register_activity(service, scope, ids, run["run_id"])
    service.drain_once()
    assert activities(sender)[0]["payload"]["aps"]["event"] == "update"
    assert "alert" not in activities(sender)[0]["payload"]["aps"]
    now[0] += 8
    service.drain_once()
    assert activities(sender)[-1]["payload"]["aps"]["event"] == "end"


def test_end_claim_is_newer_than_heartbeat_and_final_update_across_restart(tmp_path):
    now = [1800000000.0]
    path = tmp_path / "push.sqlite"
    sender = Sender()
    scope = Scope("native_session", "default", "chat")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    service = PushService(path, sender, clock=lambda: now[0])
    try:
        run = service.start_run(scope)
        register_activity(service, scope, ids, run["run_id"])
        service.record(scope, run["run_id"], "tool", "usingTool")
        service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
        now[0] += 10
        assert service.drain_once() == 1
        sender.result = DeliveryResult("retry", "transport")
        now[0] += 121
        assert service.drain_once() == 1
        heartbeat = activities(sender)[-1]["payload"]["aps"]
        assert heartbeat["content-state"]["status"] == "usingTool"
        finished = now[0]
        service.record(scope, run["run_id"], "done", "complete")
        assert service.drain_once() == 0  # equal-second final content waits, never jumps into the future
    finally:
        service.close()
    sender.result = DeliveryResult("accepted")
    service = PushService(path, sender, clock=lambda: now[0])
    try:
        assert service.drain_once() == 0
        now[0] += 1
        assert service.drain_once() == 1
        final = activities(sender)[-1]["payload"]["aps"]
        assert final["event"] == "update" and final["content-state"]["isFinal"] is True
        assert final["timestamp"] > heartbeat["timestamp"]
        now[0] += 4
        assert service.drain_once() == 1
        end = activities(sender)[-1]["payload"]["aps"]
        assert end["event"] == "end" and "alert" not in end
        assert end["timestamp"] > final["timestamp"]
        assert end["dismissal-date"] == finished + 900
        now[0] += 901
        assert service.drain_once() == 0
        jobs = activities(sender)
        assert [j["payload"]["aps"]["event"] for j in jobs] == ["update", "update", "update", "end"]
        timestamps = [j["payload"]["aps"]["timestamp"] for j in jobs]
        assert all(a < b for a, b in pairwise(timestamps))
        assert sum(j["payload"]["aps"]["content-state"]["status"] == "usingTool" for j in jobs) == 2
    finally:
        service.close()


def test_logout_removes_durable_cleanup_and_prevents_replay(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "done", "failed")
    assert service.unregister("p", **ids) == 1
    now[0] += 9 * 3600
    service.drain_once()
    assert sender.jobs == []


@pytest.mark.parametrize('delay', [100, 120, 121])
def test_only_unexpired_pending_job_suppresses_activity_heartbeat(delivery, delay):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run['run_id']}, {run['run_id']})
    receipt = register_activity(service, scope, ids, run['run_id'])
    service.record(scope, run['run_id'], 'tool', 'usingTool')
    now[0] += 10
    service.drain_once()  # Prime retention and deliver the original update.
    sender.result = DeliveryResult('retry', 'transport')
    now[0] += 121
    service.drain_once()  # A real heartbeat remains pending after a retryable send.
    assert len(activities(sender)) == 2
    with service.store.transaction() as db:
        pending = db.execute("SELECT job_id, expires_at FROM outbox WHERE state='pending' AND subscription_id=?",
                             (receipt['subscription_id'],)).fetchone()
        assert pending['expires_at'] == now[0] + 120
        # Keep the failed attempt in backoff; it must not itself be delivered by this pass.
        db.execute('UPDATE outbox SET next_attempt=? WHERE job_id=?', (now[0] + 1000, pending['job_id']))
    sender.result = DeliveryResult('accepted')
    now[0] += delay
    service.drain_once()
    with service.store.transaction() as db:
        assert db.execute('SELECT 1 FROM outbox WHERE job_id=?', (pending['job_id'],)).fetchone()
    assert len(activities(sender)) == (2 if delay < 120 else 3)
    if delay >= 120:
        heartbeat = activities(sender)[-1]['payload']['aps']
        assert heartbeat['event'] == 'update'
        assert heartbeat['stale-date'] == int(now[0] + 120)


def test_retention_runs_once_per_ten_minutes_but_activity_cleanup_keeps_running(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    receipt = register_activity(service, scope, ids, run['run_id'])
    statements = []
    service.store._db.set_trace_callback(statements.append)
    service.drain_once()
    expire_activity_lease(service, receipt, now[0] + 20)
    with service.store.transaction() as db:
        db.execute('INSERT INTO events VALUES (?, ?)', ('expired-event', now[0] - 31 * 86400))
    now[0] += 30
    service.drain_once()
    assert activities(sender)[-1]['payload']['aps']['event'] == 'end'
    retention = lambda: [sql for sql in statements if sql.startswith('DELETE FROM events')]
    assert len(retention()) == 1
    with service.store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE event_id='expired-event'").fetchone()[0] == 1
    now[0] += 570
    service.drain_once()
    assert len(retention()) == 2
    with service.store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE event_id='expired-event'").fetchone()[0] == 0
