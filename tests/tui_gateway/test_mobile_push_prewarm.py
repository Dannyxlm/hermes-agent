"""Item 5: push pre-warm fields on completed chat reply alerts without affecting attention, Live Activity, or Inbox."""
import uuid

import pytest

from tests.tui_gateway.test_mobile_push import Sender
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import AlertPreview


@pytest.mark.parametrize("surface", ["native", "native_session", "chats"])
@pytest.mark.parametrize("preview_enabled", [False, True])
def test_complete_chat_alert_adds_content_available_and_optional_reply_row_id(tmp_path, surface, preview_enabled):
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope(surface, "ops", "session-root")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register(
            "principal", scope, **ids, token="aa" * 32, environment="production",
            preview_enabled=preview_enabled,
        )
        run = service.start_run(scope)
        now[0] += 5
        preview = AlertPreview(title="Ops", reply="Secret reply body", reply_row_id=4219)
        service.record(scope, run["run_id"], "complete-1", "complete", preview=preview)
        service.drain_once()
        assert len(sender.jobs) == 1
        job = sender.jobs[0]
        assert job["kind"] == "alert"
        payload = job["payload"]
        aps = payload["aps"]
        assert aps["content-available"] == 1
        assert aps["sound"] == "default"
        assert aps["mutable-content"] == 1
        assert aps["thread-id"] == scope.key
        assert "alert" in aps
        if not preview_enabled:
            assert "Secret reply body" not in str(payload)
        assert payload["hermex.destination"]["reply_row_id"] == 4219
        assert payload["hermex.destination"]["run_id"] == run["run_id"]
    finally:
        service.close()


def test_complete_chat_alert_omits_reply_row_id_when_absent(tmp_path):
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope("native", "ops", "session-root")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register("principal", scope, **ids, token="aa" * 32, environment="production")
        run = service.start_run(scope)
        service.record(scope, run["run_id"], "complete-no-row", "complete")
        service.drain_once()
        payload = sender.jobs[0]["payload"]
        assert payload["aps"]["content-available"] == 1
        assert "reply_row_id" not in payload["hermex.destination"]
    finally:
        service.close()


@pytest.mark.parametrize("status", ["waitingForApproval", "waitingForClarification"])
def test_non_complete_alerts_and_live_activities_are_unaffected(tmp_path, status):
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope("native", "ops", "session-root")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register("principal", scope, **ids, token="aa" * 32, environment="production")
        run = service.start_run(scope)
        service.register(
            "principal", scope, **ids, token="bb" * 32, environment="production",
            kind="activity", activity_id="act-1", run_id=run["run_id"],
        )
        now[0] += 5
        service.record(scope, run["run_id"], "ev-1", status, preview=AlertPreview(reply_row_id=99))
        service.drain_once()
        alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
        act_jobs = [j for j in sender.jobs if j["kind"] == "activity"]
        assert len(alert_jobs) == 1
        assert "content-available" not in alert_jobs[0]["payload"]["aps"]
        assert "reply_row_id" not in alert_jobs[0]["payload"]["hermex.destination"]
        assert act_jobs
        for job in act_jobs:
            assert "content-available" not in job["payload"]["aps"]
            assert "reply_row_id" not in str(job["payload"])
    finally:
        service.close()


def test_message_complete_capture_extracts_final_assistant_row_id(tmp_path, monkeypatch):
    from tui_gateway import server
    from tui_gateway.mobile_push_payloads import AlertPreview as AP

    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "push.sqlite", sender, clock=lambda: now[0])
    scope = Scope("native", "default", "root-1")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register("principal", scope, **ids, token="aa" * 32, environment="production")
        run = service.start_run(scope)
        session = {
            "_mobile_push_scope": scope,
            "_mobile_push_run_id": run["run_id"],
            "_mobile_push_status": "responding",
            "_mobile_push_title": "Ava",
        }
        monkeypatch.setattr(server, "_sessions", {"sid-1": session})
        monkeypatch.setattr(server, "_mobile_push_service", lambda: service)
        monkeypatch.setattr(server, "_mobile_push_scope_for_session", lambda s, refresh=False: scope)
        server._mobile_push_capture_ordered({
            "method": "event",
            "params": {
                "session_id": "sid-1",
                "seq": 12,
                "type": "message.complete",
                "payload": {
                    "text": "All done.",
                    "status": "completed",
                    "persisted_turn": {"final_assistant_row_id": 7788},
                },
            },
        })
        service.drain_once()
        assert len(sender.jobs) == 1
        payload = sender.jobs[0]["payload"]
        assert payload["aps"]["content-available"] == 1
        assert payload["hermex.destination"]["reply_row_id"] == 7788
        # Rollback compatibility: AlertPreview.from_json ignores unknown future fields
        assert AP.from_json('{"title":"x","reply_row_id":7788,"future_field":1}').reply_row_id == 7788
    finally:
        service.close()
