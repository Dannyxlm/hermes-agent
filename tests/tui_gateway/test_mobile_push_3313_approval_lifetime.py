"""Ava 3.31.3 Commit 3: approval lifetime alignment (freshness, heartbeats, outbox & orphan
lifecycle, and action-policy guards preserving authentication, fresh selectors, and in-app-only
payment restrictions)."""

import uuid

import pytest

from tests.tui_gateway.test_mobile_push import delivery as delivery  # noqa: PLC0414
from tests.tui_gateway.test_mobile_push_lifecycle import activities, register_activity
from tui_gateway import server_requests as sr
from tui_gateway.mobile_push_attention import (
    approval_action_policy,
    descriptor,
    freshness,
    is_payment_approval,
)
from tui_gateway.mobile_push_payloads import (
    SWIFT_EPOCH,
    AlertPreview,
    Scope,
    activity_payload,
    start_payload,
)


def _approval_descriptor(now, *, expires_in=900, actions=("open", "deny", "suggest", "once"), **overrides):
    return {
        "version": 1,
        "request_id": "srq-long-1",
        "method": "approval",
        "session_id": "rt-1",
        "request_epoch": "epoch-1",
        "request_revision": 1,
        "created_at": now,
        "expires_at": now + expires_in,
        "category": "HERMEX_APPROVAL_V1",
        "allowed_actions": list(actions),
        **overrides,
    }


def test_freshness_aligns_waiting_states_to_real_request_deadline_without_120s_cap():
    scope = Scope("native", "default", "home-root")
    now = 1800000000.0
    # 10-minute (600s) approval: stale-date MUST be now + 600, NOT capped at now + 120!
    target = _approval_descriptor(now, expires_in=600)
    preview = AlertPreview(attention={"count": 1, "primary": target, "nearest_expires_at": now + 600})
    run = {"run_id": "r1", "status": "waitingForApproval", "started_at": now - 5, "updated_at": now}
    payload = activity_payload(run, scope, now, preview=preview, previews=True)
    assert payload["aps"]["stale-date"] == int(now + 600)

    # Start payload while waiting on approval also aligns stale-date to the real deadline.
    sub = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    st = start_payload(sub, run, scope, now, preview=preview, previews=True)
    assert st["aps"]["stale-date"] == int(now + 600)

    # Short 30s approval still stops strictly at now + 30 (never extends past request deadline).
    short_target = _approval_descriptor(now, expires_in=30)
    short_preview = AlertPreview(attention={"count": 1, "primary": short_target, "nearest_expires_at": now + 30})
    short_payload = activity_payload(run, scope, now, preview=short_preview)
    assert short_payload["aps"]["stale-date"] == int(now + 30)

    # Nearest deadline across multiple open requests bounds stale-date cleanly.
    multi_preview = AlertPreview(attention={"count": 2, "primary": target, "nearest_expires_at": now + 240})
    multi_payload = activity_payload(run, scope, now, preview=multi_preview)
    assert multi_payload["aps"]["stale-date"] == int(now + 240)

    # Working states keep the 120s heartbeat freshness window.
    working = {"run_id": "r1", "status": "usingTool", "started_at": now - 5, "updated_at": now}
    working_payload = activity_payload(working, scope, now)
    assert working_payload["aps"]["stale-date"] == int(now + 120)

    # Extreme future deadlines still respect Apple's 8-hour ActivityKit ceiling.
    far_target = _approval_descriptor(now, expires_in=24 * 3600)
    far_preview = AlertPreview(attention={"count": 1, "primary": far_target, "nearest_expires_at": now + 24 * 3600})
    far_payload = activity_payload(run, scope, now, preview=far_preview)
    assert far_payload["aps"]["stale-date"] == int(now + 8 * 3600)


def test_waiting_approval_heartbeat_refreshes_silently_until_real_deadline_then_stops(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
    register_activity(service, scope, ids, run["run_id"])
    service.drain_once()  # drain initial registration update at t=0

    deadline_at = now[0] + 600  # 10-minute approval
    target = _approval_descriptor(now[0], expires_in=600)
    preview = AlertPreview(attention={"count": 1, "primary": target, "nearest_expires_at": deadline_at})
    now[0] += 1
    service.record(scope, run["run_id"], "ask-long", "waitingForApproval", preview=preview)
    service.drain_once()
    initial = activities(sender)[-1]
    assert initial["payload"]["aps"]["stale-date"] == int(deadline_at)

    # 105s later (still unexpired, past 100s heartbeat cadence): quiet priority-5 heartbeat refreshes updatedAt!
    now[0] += 105
    service.drain_once()
    hb = activities(sender)[-1]
    assert hb["urgent"] == 0  # priority 5
    assert "alert" not in hb["payload"]["aps"]
    assert hb["payload"]["aps"]["stale-date"] == int(deadline_at)
    assert hb["payload"]["aps"]["content-state"]["updatedAt"] == now[0] - SWIFT_EPOCH

    # Past the real 600s deadline: heartbeats MUST stop immediately!
    now[0] = deadline_at + 10
    before = len(activities(sender))
    service.drain_once()
    now[0] += 150
    service.drain_once()
    assert len(activities(sender)) == before


def test_long_approval_survives_outbox_ttl_and_orphan_sweep_until_real_deadline(delivery):
    service, sender, now, ids, scope = delivery
    service.register("p", scope, **ids, token="aa" * 32, environment="production")
    run = service.start_run(scope)
    deadline_at = now[0] + 7200  # 2-hour approval timeout
    target = _approval_descriptor(now[0], expires_in=7200)
    preview = AlertPreview(attention={"count": 1, "primary": target, "nearest_expires_at": deadline_at})
    service.record(scope, run["run_id"], "ask-2h", "waitingForApproval", preview=preview)

    with service.store._lock:
        row = service.store._db.execute("SELECT expires_at FROM outbox WHERE state='pending'").fetchone()
    # Outbox job expires at the real 2-hour deadline (not truncated at 1 hour / 3600s!).
    assert row["expires_at"] == deadline_at

    # Held run waiting 15 minutes (past _HELD_IDLE_GRACE=600s) MUST NOT be orphan-closed while unexpired!
    now[0] += 900
    assert service.store.reconcile_orphans({run["run_id"]}, set()) == 0
    assert service.current_run(scope)["status"] == "waitingForApproval"

    # Once past the real deadline AND idle grace, orphan reconciliation closes it cleanly.
    now[0] = deadline_at + 601
    assert service.store.reconcile_orphans({run["run_id"]}, set()) == 1
    assert service.store.current_run(scope)["closed_reason"] == "orphaned"


def test_action_policy_keeps_buttons_alive_past_2_minutes_and_keeps_payment_in_app_only():
    created = 1800000000.0
    target = _approval_descriptor(created, expires_in=900)  # 15-minute approval

    # 10 minutes after creation (600s > old 120s cap!): interactive Allow & Deny remain permitted!
    at_10_min = approval_action_policy(target, now=created + 600)
    assert at_10_min == {"quick_actions": ["deny", "once"], "in_app_only": False, "expired": False}

    # Stale card or expired deadline revokes quick actions immediately.
    assert approval_action_policy(target, now=created + 600, activity_stale=True)["quick_actions"] == []
    expired_res = approval_action_policy(target, now=created + 900)
    assert expired_res == {"quick_actions": [], "in_app_only": True, "expired": True}

    # Missing/stale selectors fail closed.
    legacy = {k: v for k, v in target.items() if k != "request_epoch"}
    assert approval_action_policy(legacy, now=created + 10)["quick_actions"] == []

    # Spending/money/payment approvals are STRICTLY in-app only, even with fresh selectors & valid deadline!
    for pay_params in (
        {"surface": "vault-payment", "choices": ["once", "deny"]},
        {"surface": "payment", "choices": ["once", "deny"]},
        {"kind": "payment", "choices": ["once", "deny"]},
        {"payment": {"origin": "https://checkout.example"}, "choices": ["once", "deny"]},
    ):
        assert is_payment_approval(pay_params) is True
        pol = approval_action_policy(target, now=created + 10, params=pay_params)
        assert pol["quick_actions"] == []
        assert pol["in_app_only"] is True
        desc = descriptor({
            "id": "srq-pay", "method": "approval",
            "params": {
                "session_id": "rt-1", "request_epoch": "ep-1", "request_revision": 1,
                "created_at": created, "expires_at": created + 900,
                "tool_name": "read_file", "risk": "read_only", **pay_params,
            },
        })
        assert "once" not in desc["allowed_actions"]


def test_scoped_respond_accepts_10min_approval_and_enforces_payment_auth(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sr.reset_for_tests()
    monkeypatch.setattr(sr, "_write", lambda frame: None)
    monkeypatch.setattr(sr, "_emit", lambda *args: None)
    monkeypatch.setattr(sr, "_answerable", lambda sid: True)
    clock = [100.0]
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    scope = ("owner", "conn", "inst", "default", "chat", "stored", "", "rt", str(tmp_path))
    try:
        # 1) Read-only approval answered 10 minutes (600s) later within 900s real deadline succeeds!
        seen = []
        sr.send_async(
            "approval", "rt",
            {"request_id": "q-10m", "choices": ["once", "deny"], "kind": "tool", "tool_name": "read_file", "risk": "read_only"},
            seen.append, timeout=900,
        )
        req = sr.open_requests("rt")[0]
        clock[0] = 700.0  # 10 minutes elapsed — still within 900s deadline!
        receipt = sr.scoped_respond({
            "request_id": req["id"], "method": "approval", "session_id": "rt",
            "request_epoch": req["params"]["request_epoch"],
            "request_revision": req["params"]["request_revision"],
            "action_id": "act-10m", "result": {"choice": "once", "auth": "face_id"},
        }, scope=scope)
        assert receipt["status"] == "accepted"
        assert seen == [{"choice": "once", "auth": "face_id"}]

        # 2) Payment approval via scoped_respond REQUIRES recognized auth metadata!
        pay_seen = []
        payment = {
            "v": 1, "origin": "https://checkout.example", "origin_bound": True,
            "card": {"label": "Visa", "last4": "4242"},
            "checks": {"total_found": True, "over_limit": False},
        }
        sr.send_async(
            "approval", "rt",
            {"request_id": "q-pay", "surface": "vault-payment", "kind": "payment",
             "allow_session": False, "allow_permanent": False, "choices": ["once", "deny"],
             "payment": payment},
            pay_seen.append, timeout=900,
        )
        pay_req = sr.open_requests("rt")[0]
        body_no_auth = {
            "request_id": pay_req["id"], "method": "approval", "session_id": "rt",
            "request_epoch": pay_req["params"]["request_epoch"],
            "request_revision": pay_req["params"]["request_revision"],
            "action_id": "act-pay-no-auth", "result": {"choice": "once"},
        }
        with pytest.raises(PermissionError, match="authentication"):
            sr.scoped_respond(body_no_auth, scope=scope)
        assert pay_seen == []
        assert len(sr.open_requests("rt")) == 1  # request stayed open!

        # With recognized biometric auth + fresh selectors, payment resolves cleanly.
        receipt_ok = sr.scoped_respond({
            **body_no_auth, "action_id": "act-pay-ok",
            "result": {"choice": "once", "auth": "face_id"},
        }, scope=scope)
        assert receipt_ok["status"] == "accepted"
        assert pay_seen == [{"choice": "once", "auth": "face_id"}]
    finally:
        sr.cancel()
        sr.reset_for_tests()
