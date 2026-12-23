"""Ava 3.31.3 Commit 2: zero 10s Live Activity hold (2s coalescing), Ava Home Live Activities,
independent Desktop/server-started device selection & run deduplication, authenticated HTTPS
activity-token return path + pushToStartToken/update-token distinction, and optional redacted
4 KB APNs content-state fields preserving 3.31.2 wire compatibility."""

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, open_bot, peer as peer, rpc  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service, registration  # noqa: PLC0414
from tests.tui_gateway.test_mobile_push import Sender, delivery as delivery  # noqa: PLC0414
from tests.tui_gateway.test_mobile_push_lifecycle import activities, register_activity
from tests.tui_gateway.test_mobile_session_parity import live, ordinary as ordinary  # noqa: PLC0414
from tui_gateway import mobile_activity_http, server
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import (
    LABELS,
    MAX_APNS_PAYLOAD_BYTES,
    SWIFT_EPOCH,
    AlertPreview,
    _apns_payload_wire_bytes,
    activity_payload,
    content_state,
    redact_content_state,
    redact_start,
    start_payload,
)


def _activity_http_client(push_service, *, session_obj):
    app = FastAPI()

    @app.middleware("http")
    async def inject_session(request, call_next):
        if session_obj is not None:
            request.state.session = session_obj
        return await call_next(request)

    @app.post(mobile_activity_http.ACTIVITY_TOKEN_PATH)
    async def route(request: Request):
        return await mobile_activity_http.activity_token_response(request, service=push_service)

    return TestClient(app)


# ── 1. Zero 10 s server hold + 2 s coalescing ──────────────────────────────────


def test_first_live_activity_update_sends_immediately_then_coalesces_over_2s(delivery):
    service, sender, now, ids, scope = delivery
    run = service.start_run(scope)
    register_activity(service, scope, ids, run["run_id"])
    service.record(scope, run["run_id"], "step-1", "usingTool", preview=AlertPreview(step="Reading a.py"))
    # Zero artificial 10s hold: the very first update drains immediately at t=0!
    assert service.drain_once() == 1
    assert activities(sender)[0]["payload"]["aps"]["content-state"]["status"] == "usingTool"

    # Subsequent rapid updates coalesce over 2 seconds (NOT 10 seconds!).
    now[0] += 0.5
    service.record(scope, run["run_id"], "step-2", "usingTool", preview=AlertPreview(step="Editing b.py"))
    service.record(scope, run["run_id"], "step-3", "responding")
    assert service.drain_once() == 0  # inside 2s coalescing window
    now[0] += 1.5  # 2.0s since last_timestamp
    assert service.drain_once() == 1
    assert activities(sender)[-1]["payload"]["aps"]["content-state"]["status"] == "responding"


# ── 2. Ava Home (native surface) Live Activities ───────────────────────────────


def test_ava_home_chat_registers_refreshes_and_unregisters_live_activity_without_ws(
    push_service, mobile_home, peer
):
    peer.auth_identity = {"user_id": "test-user", "provider": "test-auth"}
    opened = open_bot()
    sid = opened["session_id"]
    server._emit("message.start", sid)
    run_id = server._sessions[sid]["_mobile_push_run_id"]
    # Simulate background wake with NO attached WebSocket runtime!
    server._sessions.clear()

    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    # Alerts on ordinary-session RPC still reject canonical Bot Chat.
    assert rpc(
        "mobile.session_push.register",
        profile=opened["profile"], stored_session_id=opened["canonical_root_id"],
        **ids, device_token="aa" * 32, environment="production",
    )["error"]["code"] == 4400

    # Live Activity registration DOES accept Ava Home (native surface) via root or tip stored_session_id!
    reg = rpc(
        "mobile.session_activity.register",
        profile=opened["profile"], stored_session_id=opened["canonical_root_id"],
        **ids, activity_token="cc" * 32, environment="production",
        activity_id="home-act-1", run_id=run_id,
    )
    assert "result" in reg, reg
    assert reg["result"]["destination"] == {
        "surface": "native", "profile": opened["profile"], "session_id": opened["canonical_root_id"]
    }
    # Refresh accepts native surface too!
    ref = rpc(
        "mobile.session_activity.refresh",
        **ids, activity_token="dd" * 32, environment="production",
        activity_id="home-act-1", run_id=run_id,
    )
    assert ref["result"]["updated"] == 1
    # Unregister accepts native surface by subscription_id!
    unreg = rpc(
        "mobile.session_activity.unregister",
        **ids, subscription_id=reg["result"]["subscription_id"],
    )
    assert unreg["result"]["removed"] == 1


# ── 3. Desktop-started & independent device selection + deduplication ──────────


def test_desktop_submission_clears_origin_yet_enrolled_phone_gets_15s_delayed_start_deduped(
    push_service, ordinary, mobile_home, peer
):
    """Astra guard: with remote_start_scope='all', Desktop erases human_origins yet selects
    enrolled device independently, delays 15s (short replies never flash), and dedupes per run."""
    now = [1800000000.0]
    push_service._clock = lambda: now[0]
    push_service.store.clock = lambda: now[0]
    push_service.store.remote_start_scope = "all"

    dev1 = {k: ordinary[k] for k in ("installation_id", "connection_id")}
    dev1_second_conn = {"installation_id": ordinary["installation_id"], "connection_id": str(uuid.uuid4())}

    # Enroll device with alert lease + "all" policy + TWO connections sharing the same installation_id!
    assert "result" in rpc("mobile.session_push.register", **ordinary, preview_enabled=True)
    assert "result" in rpc("mobile.session_push.policy", **dev1, policy="all",
                           device_token="aa" * 32, environment="production", preview_enabled=True)
    assert "result" in rpc("mobile.session_activity.start_token.register", **dev1,
                           start_token="ee" * 32, environment="production")
    assert "result" in rpc("mobile.session_activity.start_token.register", **dev1_second_conn,
                           start_token="ef" * 32, environment="production")

    sid = live(mobile_home, peer)
    # 1) Short Desktop run (< 15s) -> clears human_origins, finishes in 5s, NEVER flashes a card!
    server._mobile_push_note_submission(server._sessions[sid], {"text": "quick mac prompt"})
    assert push_service.store.origin(Scope("native_session", "ops", "ordinary-root")) is None
    server._emit("message.start", sid)
    now[0] += 5
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []
    server._emit("message.complete", sid, {"status": "complete", "text": "quick answer"})
    now[0] += 20
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []

    # 2) Long Desktop run (>= 15s) -> fires EXACTLY ONE push-to-start per installation+scope+run!
    push_service.sender.jobs.clear()
    server._mobile_push_note_submission(server._sessions[sid], {"text": "long mac task"})
    server._emit("message.start", sid)
    now[0] += 14
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []
    now[0] += 1
    push_service.drain_once()
    starts = [j for j in push_service.sender.jobs if j["kind"] == "activity_start"]
    assert len(starts) == 1  # deduplicated across both connection_ids on same installation!
    aps = starts[0]["payload"]["aps"]
    assert aps["event"] == "start"
    assert aps["input-push-token"] == 1
    assert "alert" in aps and "sound" not in aps["alert"]
    assert aps["alert"]["title"] == "Ava"


def test_ava_home_desktop_run_fires_push_to_start_with_native_destination(
    push_service, mobile_home, peer
):
    now = [1800000000.0]
    push_service._clock = lambda: now[0]
    push_service.store.clock = lambda: now[0]
    push_service.store.remote_start_scope = "all"

    peer.auth_identity = {"user_id": "test-user", "provider": "test-auth"}
    opened = open_bot()
    params = registration(opened)
    assert "result" in rpc("mobile.push.register", **params, preview_enabled=True)
    dev = {k: params[k] for k in ("installation_id", "connection_id")}
    assert "result" in rpc("mobile.session_activity.start_token.register", **dev,
                           start_token="ee" * 32, environment="production")
    sid = opened["session_id"]
    server._mobile_push_note_submission(server._sessions[sid], {"text": "home task from mac"})
    server._emit("message.start", sid)
    now[0] += 15
    push_service.drain_once()
    starts = [j for j in push_service.sender.jobs if j["kind"] == "activity_start"]
    assert len(starts) == 1
    attrs = starts[0]["payload"]["aps"]["attributes"]
    assert "nativeDestination" in attrs and "chatsDestination" not in attrs
    assert attrs["nativeDestination"]["surface"] == "native"
    assert attrs["nativeDestination"]["canonical_root_id"] == opened["canonical_root_id"]


def test_default_remote_start_scope_gates_widened_starts_for_3312_safety(
    push_service, ordinary, mobile_home, peer
):
    """P1-2: default remote_start_scope='continuations' keeps the legacy safe rule (continuation +
    phone origin + native_session only) so shipped 3.31.2 never receives frozen Desktop/Home cards."""
    now = [1800000000.0]
    push_service._clock = lambda: now[0]
    push_service.store.clock = lambda: now[0]
    assert push_service.remote_start_scope == "continuations"
    assert push_service.store.remote_start_scope == "continuations"

    dev = {k: ordinary[k] for k in ("installation_id", "connection_id")}
    assert "result" in rpc("mobile.session_push.register", **ordinary, preview_enabled=True)
    assert "result" in rpc("mobile.session_push.policy", **dev, policy="all",
                           device_token="aa" * 32, environment="production", preview_enabled=True)
    assert "result" in rpc("mobile.session_activity.start_token.register", **dev,
                           start_token="ee" * 32, environment="production")

    sid = live(mobile_home, peer)
    # 1) Desktop run > 15s on ordinary chat -> NO push-to-start under default 'continuations' scope!
    server._mobile_push_note_submission(server._sessions[sid], {"text": "desktop work"})
    server._emit("message.start", sid)
    now[0] += 20
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []

    # 2) Continuation after Desktop run (even with enrolled alert lease + 'all' policy!) -> NO push-to-start!
    server._emit("message.complete", sid, {"status": "complete", "text": "done"})
    push_service.drain_once()
    push_service.sender.jobs.clear()
    server._emit("message.start", sid)
    now[0] += 20
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []

    # 3) Ava Home (native surface) Desktop run > 15s AND continuation with phone origin -> NO push-to-start!
    peer.auth_identity = {"user_id": "test-user", "provider": "test-auth"}
    opened = open_bot()
    home_params = registration(opened)
    assert "result" in rpc("mobile.push.register", **home_params, preview_enabled=True)
    home_dev = {k: home_params[k] for k in ("installation_id", "connection_id")}
    assert "result" in rpc("mobile.session_activity.start_token.register", **home_dev,
                           start_token="ef" * 32, environment="production")
    home_sid = opened["session_id"]
    server._mobile_push_note_submission(server._sessions[home_sid], {"text": "home from mac"})
    server._emit("message.start", home_sid)
    now[0] += 20
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []
    server._emit("message.complete", home_sid, {"status": "complete", "text": "done"})
    server._mobile_push_note_submission(server._sessions[home_sid], {"origin": home_dev, "text": "home from phone"})
    server._emit("message.start", home_sid)
    server._emit("message.complete", home_sid, {"status": "complete", "text": "done"})
    server._emit("message.start", home_sid)  # continuation on Ava Home
    now[0] += 20
    push_service.drain_once()
    assert [j for j in push_service.sender.jobs if j["kind"] == "activity_start"] == []

    # 4) Ordinary native_session continuation after phone submission STILL fires push-to-start!
    peer.auth_identity = {"user_id": "fixture-owner", "provider": "fixture-auth"}
    push_service.sender.jobs.clear()
    server._mobile_push_note_submission(server._sessions[sid], {"origin": dev, "text": "phone prompt"})
    server._emit("message.start", sid)
    server._emit("message.complete", sid, {"status": "complete", "text": "done"})
    server._emit("message.start", sid)  # continuation on native_session after phone origin
    push_service.drain_once()
    starts = [j for j in push_service.sender.jobs if j["kind"] == "activity_start"]
    assert len(starts) == 1
    assert "chatsDestination" in starts[0]["payload"]["aps"]["attributes"]


def test_service_for_home_reads_and_validates_remote_start_scope_config(tmp_path, monkeypatch):
    """P1-2: config.yaml mobile_push.remote_start_scope defaults to 'continuations', accepts 'all', rejects invalid."""
    from tui_gateway import mobile_push

    monkeypatch.setenv("HERMES_MOBILE_PUSH_EXTERNAL_SERVICE", "1")
    monkeypatch.delenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", raising=False)

    for name, body, expected in (
        ("default", "mobile_push:\n  enabled: true\n  environments:\n    - production\n", "continuations"),
        ("all", "mobile_push:\n  enabled: true\n  environments:\n    - production\n  remote_start_scope: all\n", "all"),
        ("invalid", "mobile_push:\n  enabled: true\n  remote_start_scope: bogus\n", None),
    ):
        home = tmp_path / name
        home.mkdir()
        (home / "config.yaml").write_text(body, encoding="utf-8")
        monkeypatch.setattr(mobile_push, "_services", {})
        svc = mobile_push.service_for_home(home)
        try:
            if expected is None:
                assert svc is None
            else:
                assert svc is not None
                assert svc.remote_start_scope == expected
                assert svc.store.remote_start_scope == expected
        finally:
            if svc is not None:
                svc.close()


# ── 4. Authenticated HTTPS activity-token return path & token distinction ──────


def test_https_activity_token_return_updates_server_started_activity_immediately_for_home_and_chats(
    push_service, ordinary, mobile_home, peer
):
    now = [1800000000.0]
    push_service._clock = lambda: now[0]
    push_service.store.clock = lambda: now[0]
    push_service.store.remote_start_scope = "all"

    # Authenticate as the same user over HTTP (no WebSocket required!).
    session_obj = SimpleNamespace(user_id="fixture-owner", provider="fixture-auth", issuer=None)
    client = _activity_http_client(push_service, session_obj=session_obj)

    # Set up ordinary chat + Ava Home chat runs
    assert "result" in rpc("mobile.session_push.register", **ordinary, preview_enabled=True)
    dev = {k: ordinary[k] for k in ("installation_id", "connection_id")}
    assert "result" in rpc("mobile.session_activity.start_token.register", **dev,
                           start_token="ee" * 32, environment="production")
    sid = live(mobile_home, peer)
    server._mobile_push_note_submission(server._sessions[sid], {"text": "desktop work"})
    server._emit("message.start", sid)
    run_id = server._sessions[sid]["_mobile_push_run_id"]
    now[0] += 15
    push_service.drain_once()
    assert [j["kind"] for j in push_service.sender.jobs] == ["activity_start"]
    push_service.sender.jobs.clear()

    # Reject pushToStartToken mistakenly submitted as activity_token!
    bad_same = client.post(
        mobile_activity_http.ACTIVITY_TOKEN_PATH,
        headers={"Authorization": "Bearer valid-token"},
        json={
            **dev,
            "profile": "ops",
            "stored_session_id": "ordinary-root",
            "environment": "production",
            "activity_id": "remote-act-1",
            "run_id": run_id,
            "activity_token": "ee" * 32,  # pushToStartToken!
        },
    )
    assert bad_same.status_code == 400

    # Reject explicit token_kind="push_to_start" or start_token key!
    bad_kind = client.post(
        mobile_activity_http.ACTIVITY_TOKEN_PATH,
        headers={"Authorization": "Bearer valid-token"},
        json={
            **dev,
            "profile": "ops",
            "stored_session_id": "ordinary-root",
            "environment": "production",
            "activity_id": "remote-act-1",
            "run_id": run_id,
            "activity_token": "cc" * 32,
            "token_kind": "push_to_start",
        },
    )
    assert bad_kind.status_code == 400

    # Return real rotating per-activity update token via plain HTTPS POST (no WS needed!).
    server._sessions.clear()
    resp = client.post(
        mobile_activity_http.ACTIVITY_TOKEN_PATH,
        headers={"Authorization": "Bearer valid-token"},
        json={
            **dev,
            "profile": "ops",
            "stored_session_id": "ordinary-root",
            "environment": "production",
            "activity_id": "remote-act-1",
            "run_id": run_id,
            "activity_token": "cc" * 32,
            "token_kind": "activity_update",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["token_kind"] == "activity_update"
    assert body["destination"] == {"surface": "native_session", "profile": "ops", "session_id": "ordinary-root"}

    # First real APNs update delivers IMMEDIATELY (0s hold!) using the update token!
    push_service.drain_once()
    sent = activities(push_service.sender)
    assert len(sent) == 1
    assert sent[0]["token"] == "cc" * 32
    assert sent[0]["payload"]["aps"]["event"] == "update"

    # Rotating the per-activity update token via HTTPS POST works idempotently and updates the token!
    now[0] += 3
    rot = client.post(
        mobile_activity_http.ACTIVITY_TOKEN_PATH,
        headers={"Authorization": "Bearer valid-token"},
        json={
            **dev,
            "profile": "ops",
            "stored_session_id": "ordinary-root",
            "environment": "production",
            "activity_id": "remote-act-1",
            "run_id": run_id,
            "activity_token": "dd" * 32,
        },
    )
    assert rot.status_code == 200
    assert rot.json()["subscription_id"] == body["subscription_id"]
    push_service.drain_once()
    assert activities(push_service.sender)[-1]["token"] == "dd" * 32

    # Also test Ava Home (native surface) via canonical_root_id over HTTPS POST!
    opened = open_bot()
    home_sid = opened["session_id"]
    server._emit("message.start", home_sid)
    home_run = server._sessions[home_sid]["_mobile_push_run_id"]
    server._sessions.clear()
    home_resp = client.post(
        mobile_activity_http.ACTIVITY_TOKEN_PATH,
        headers={"Authorization": "Bearer valid-token"},
        json={
            **dev,
            "profile": opened["profile"],
            "canonical_root_id": opened["canonical_root_id"],
            "surface": "native",
            "environment": "production",
            "activity_id": "home-remote-1",
            "run_id": home_run,
            "activity_token": "bb" * 32,
        },
    )
    assert home_resp.status_code == 200, home_resp.text
    assert home_resp.json()["destination"]["surface"] == "native"


def test_https_activity_token_enforces_auth_and_rejects_start_token_reuse(push_service, ordinary):
    unauth = _activity_http_client(push_service, session_obj=None)
    resp = unauth.post(mobile_activity_http.ACTIVITY_TOKEN_PATH, json={})
    assert resp.status_code == 401

    # Verify the real web_server app mounts POST /api/mobile/activity/token behind auth.
    from hermes_cli import web_server
    mounted_paths = {getattr(r, "path", None): getattr(r, "methods", set()) for r in web_server.app.routes}
    assert mobile_activity_http.ACTIVITY_TOKEN_PATH in mounted_paths
    assert "POST" in mounted_paths[mobile_activity_http.ACTIVITY_TOKEN_PATH]
    # Also verify mobile.capabilities advertises the new additive features.
    caps = rpc("mobile.capabilities")["result"]
    for feat in ("activity_token_http", "home_live_activity", "time_sensitive_attention",
                 "request_collapse_ids", "passive_alert_dismissal"):
        assert feat in caps["features"]
    assert caps["feature_versions"]["activity_token_http"] == 1

    # Start token registration rejects an active per-activity update token too.
    scope = Scope("native_session", "ops", "ordinary-root")
    ids = {k: ordinary[k] for k in ("installation_id", "connection_id")}
    run = push_service.start_run(scope)
    push_service.register("p", scope, **ids, token="cc" * 32, environment="production",
                          kind="activity", activity_id="a1", run_id=run["run_id"])
    with pytest.raises(ValueError, match="activity update token"):
        push_service.register_start_token("p", **ids, token="cc" * 32, environment="production")


# ── 5. 3.31.2 wire-format invariants, optional redacted fields & 4 KB budget ───


def test_optional_presentation_fields_redact_cleanly_and_stay_under_4kb_budget():
    scope = Scope("native", "atlas", "home-root")
    now = 1800000500.0
    run = {"run_id": "run-1", "status": "waitingForApproval", "started_at": now - 60, "updated_at": now}
    sub = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    attention = {
        "count": 1,
        "primary": {
            "version": 1, "request_id": "srq-123", "method": "approval",
            "session_id": "rt-1", "request_epoch": "ep-1", "request_revision": 1,
            "created_at": now - 5, "expires_at": now + 600,
            "category": "HERMEX_APPROVAL_V1", "allowed_actions": ["open", "deny", "suggest", "once"],
        },
        "nearest_expires_at": now + 600,
    }
    preview = AlertPreview(
        title="Release 3.31.3",
        ask="Run pytest with Bearer sk_live_secret1234567890?",
        step="Editing mobile_push.py",
        last_step="Reading spec.md",
        plan_done=2,
        plan_total=5,
        agents=2,
        attention=attention,
        portrait_key="atlas",
        crew=[
            {"id": "c1", "name": "Iris", "label": "Auditing APNs", "done": False},
            {"id": "c2", "label": "Running tests", "done": True},  # unnamed helper: NO invented name!
        ],
        ask_detail={
            "title": "Run tests",
            "command": "curl -H 'Authorization: Bearer supersecret9999' https://example.com",
            "where": "hermes-agent",
            "why": "Check push API with token=abc123456789",
        },
        choices=["Yes, run it", "Skip for now", "Third ignored"],
        resolved_on="your Mac",
    )

    # Previews ON: optional fields present, secrets scrubbed, 3.31.2 invariants intact!
    act = activity_payload(run, scope, now, preview=preview, previews=True)
    cs = act["aps"]["content-state"]
    assert cs["status"] in LABELS
    assert cs["startedAt"] == run["started_at"] - SWIFT_EPOCH
    assert cs["updatedAt"] == run["updated_at"] - SWIFT_EPOCH
    assert cs["nearestExpiresAt"] == now + 600  # UNIX seconds!
    assert cs["portraitKey"] == "atlas"
    assert cs["lastStep"] == "Reading spec.md"
    assert cs["crew"][0]["name"] == "Iris"
    assert "name" not in cs["crew"][1]  # never invented!
    assert len(cs["choices"]) == 2
    assert "supersecret9999" not in json.dumps(act)
    assert "sk_live_secret1234567890" not in json.dumps(act)
    assert "abc123456789" not in json.dumps(act)
    assert _apns_payload_wire_bytes(act) <= MAX_APNS_PAYLOAD_BYTES

    # Previews OFF / dispatch redaction: every private optional field disappears!
    redacted = json.loads(json.dumps(cs))
    redact_content_state(redacted, "atlas")
    assert redacted["previewsEnabled"] is False
    for private_key in ("lastStep", "crew", "ask", "choices", "resolvedOn", "stageLabel", "alertSummary"):
        assert private_key not in redacted
    assert redacted["portraitKey"] == "atlas"  # non-private allowlisted portrait key kept

    # Start payload redaction also scrubs alert body & attributes!
    st = start_payload(sub, run, scope, now, preview=preview, previews=True)
    assert st["aps"]["input-push-token"] == 1
    assert "sound" not in st["aps"]["alert"]
    redact_start(st["aps"], "atlas")
    assert "Release 3.31.3" not in json.dumps(st)
    assert "sound" not in st["aps"]["alert"]

    # Combined 4 KB APNs payload budget holds even under extreme multi-byte emoji stress!
    huge = AlertPreview(
        title="🚀" * 200,
        step="🔥" * 200,
        last_step="✨" * 200,
        reply="🎉" * 2000,
        ask="⚠️" * 200,
        crew=[{"id": f"c{i}", "name": "🌟" * 40, "label": "⚡" * 40, "done": False} for i in range(4)],
        ask_detail={"title": "🧪" * 100, "command": "💻" * 200, "where": "📁" * 100, "why": "🔍" * 200},
        choices=["✅" * 18, "❌" * 18],
        attention=attention,
    )
    huge_act = activity_payload(run, scope, now, preview=huge, previews=True)
    huge_start = start_payload(sub, run, scope, now, preview=huge, previews=True)
    assert _apns_payload_wire_bytes(huge_act) <= MAX_APNS_PAYLOAD_BYTES
    assert _apns_payload_wire_bytes(huge_start) <= MAX_APNS_PAYLOAD_BYTES
