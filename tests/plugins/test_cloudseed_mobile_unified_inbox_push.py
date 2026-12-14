"""Unit & integration tests for Unified Inbox Live Push Emitter and Live Activity enrichment."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from plugins.cloudseed_mobile.unified_inbox import UnifiedInboxStore, WATCHDOG_LIVENESS_CHECK_ID
from plugins.cloudseed_mobile.unified_inbox_push import (
    CATEGORY_CRON_DIGEST,
    CATEGORY_DRAFT_APPROVE,
    CATEGORY_DRAFT_APPROVE_MONEY,
    CATEGORY_WATCHDOG_FIX,
    MAX_COLLAPSE_ID_BYTES,
    UnifiedInboxPushEmitter,
    build_unified_inbox_alert_payload,
    collapse_id_for,
    enrich_live_activity_content_state,
    format_live_activity_alert,
    format_live_activity_stage,
    item_involves_money,
    scrub_sensitive_text,
)
from tui_gateway import mobile_inbox_invalidation
from tui_gateway.mobile_push import PushService
from tui_gateway.mobile_push_payloads import (
    AlertPreview,
    Scope,
    content_state,
    redact_content_state,
)
from tui_gateway.mobile_push_provider import DeliveryResult, send_shape


class FakeSender:
    """In-memory APNs sender stub capturing every drained job without network I/O."""

    def __init__(self, outcome: str = "accepted", reason: str = "") -> None:
        self.jobs: list[dict] = []
        self.result = DeliveryResult(outcome, reason)

    def send(self, job: dict) -> DeliveryResult:
        self.jobs.append(job)
        # Exercise real send_shape audit formatter to guarantee zero KeyError / PII leaks.
        shape = send_shape(job, self.result.outcome, 1_700_000_000.0, reason=self.result.reason)
        assert isinstance(shape, dict)
        return self.result

    def close(self) -> None:
        pass


@pytest.fixture
def push_harness(tmp_path: Path):
    """Isolated UnifiedInboxStore + PushService + FakeSender fixture (never touches live ~/.hermes)."""
    now = [1_700_000_000.0]
    sender = FakeSender()
    push_db = tmp_path / "mobile-push" / "outbox.sqlite3"
    service = PushService(push_db, sender, clock=lambda: now[0], environments=("production", "sandbox"))

    ids = {
        "installation_id": str(uuid.uuid4()),
        "connection_id": str(uuid.uuid4()),
    }
    scope = Scope("native", "default", "root-chat-1")
    service.register(
        "principal:test",
        scope,
        **ids,
        token="aa" * 32,
        environment="production",
        kind="alert",
        categories=("attention", "completion"),
        preview_enabled=True,
    )
    # Register background inbox hint lease so silent retraction pushes have a target.
    mobile_inbox_invalidation.register(
        service.store,
        "principal:test",
        installation_id=ids["installation_id"],
        connection_id=ids["connection_id"],
        profile="default",
        device_token="bb" * 32,
        environment="production",
    )

    inbox_db = tmp_path / "inbox.sqlite3"
    emitter = UnifiedInboxPushEmitter(
        inbox_db_path=inbox_db,
        push_service=service,
        clock=lambda: now[0],
    )
    store = UnifiedInboxStore(
        inbox_db,
        clock=lambda: now[0],
        use_timers=False,
        push_emitter=emitter,
    )
    try:
        yield store, service, sender, now, ids, scope, emitter
    finally:
        store.close()
        service.close()


# ── 1. Four-Tier Routing (time_sensitive / active / passive / silent) ────────


def test_four_tiers_map_interruption_levels_categories_and_silent_never_pushes(push_harness):
    store, service, sender, _now, _ids, _scope, emitter = push_harness

    # Tier 1: Time Sensitive -> WATCHDOG_FIX, interruption-level: time-sensitive, sound, urgent=1
    wd = store.report_watchdog_check(
        "default",
        "disk_space",
        False,
        title="Disk usage at 94%",
        subtitle="/var/lib/docker is nearly full",
        metric_value=94,
        metric_threshold=90,
    )
    assert wd["item"]["tier"] == "time_sensitive"
    service.drain_once()

    # Tier 2: Active -> DRAFT_APPROVE, interruption-level: active, sound, urgent=1
    store.create_approval_item(
        "default",
        item_id="approve:saige-1",
        recipient="Jordan",
        channel="Kajabi",
        draft_text="SECRET FULL DRAFT BODY THAT MUST NOT APPEAR IN PUSH",
        context_summary="Reply to Jordan's onboarding question",
        send_action={"type": "kajabi_publish_draft", "staged_id": "s-1"},
        title="Saige draft · Onboarding",
        subtitle="Reply to Jordan's onboarding question",
        tier="active",
    )
    service.drain_once()

    # Tier 3: Passive -> CRON_DIGEST, interruption-level: passive, NO sound, urgent=0
    store.upsert_item(
        "default",
        item_id="cron:morning-digest",
        kind="scheduled",
        source="cron",
        title="Morning Ops Digest",
        subtitle="3 jobs completed cleanly",
        tier="passive",
        scheduled={"job_id": "digest-1", "job_name": "Morning Ops Digest"},
    )
    service.drain_once()

    # Tier 4: Silent -> NEVER pushes (explicit silent tier AND healthy watchdog)
    silent_item = store.upsert_item(
        "default",
        item_id="cron:quiet-check",
        kind="scheduled",
        source="heartbeat",
        title="Quiet heartbeat",
        subtitle="Everything nominal",
        tier="silent",
    )
    assert silent_item["tier"] == "silent"
    store.report_watchdog_check("default", "healthy_probe", True, title="Healthy probe")
    res_silent = emitter.emit_item("default", silent_item)
    assert res_silent.emitted == 0
    assert res_silent.skipped_reason == "silent_tier"
    service.drain_once()

    alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
    assert len(alert_jobs) == 3

    # Verify Time Sensitive (WATCHDOG_FIX)
    j_wd = alert_jobs[0]
    p_wd = j_wd["payload"]
    assert j_wd["urgent"] == 1
    assert p_wd["aps"]["interruption-level"] == "time-sensitive"
    assert p_wd["aps"]["category"] == CATEGORY_WATCHDOG_FIX
    assert p_wd["aps"]["sound"] == "default"
    assert p_wd["hermex.item_id"] == "watchdog:disk_space"
    assert p_wd["hermex.watchdog_id"] == "disk_space"
    assert j_wd["collapse_id"] == collapse_id_for("default", "watchdog:disk_space")
    assert len(j_wd["collapse_id"].encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES

    # Verify Active (DRAFT_APPROVE) — and raw draft_text NEVER leaks
    j_ap = alert_jobs[1]
    p_ap = j_ap["payload"]
    assert j_ap["urgent"] == 1
    assert p_ap["aps"]["interruption-level"] == "active"
    assert p_ap["aps"]["category"] == CATEGORY_DRAFT_APPROVE
    assert p_ap["aps"]["sound"] == "default"
    assert p_ap["hermex.item_id"] == "approve:saige-1"
    assert "involves_money" not in p_ap
    assert "SECRET FULL DRAFT BODY" not in json.dumps(p_ap)

    # Verify Passive (CRON_DIGEST) — delivered quietly (no sound, urgent=0)
    j_cr = alert_jobs[2]
    p_cr = j_cr["payload"]
    assert j_cr["urgent"] == 0
    assert p_cr["aps"]["interruption-level"] == "passive"
    assert p_cr["aps"]["category"] == CATEGORY_CRON_DIGEST
    assert "sound" not in p_cr["aps"]
    assert p_cr["hermex.item_id"] == "cron:morning-digest"


# ── 2. Money-Safe DRAFT_APPROVE_MONEY Routing ────────────────────────────────


@pytest.mark.parametrize(
    "case_name,kwargs",
    [
        (
            "explicit_involves_money",
            {
                "channel": "Email",
                "send_action": {"type": "send_email"},
                "involves_money": True,
            },
        ),
        (
            "payment_metadata_dict",
            {
                "channel": "Email",
                "send_action": {"type": "send_email"},
                "payment": {"amount": 49.00, "currency": "USD"},
            },
        ),
        (
            "send_action_payment_verb",
            {
                "channel": "Billing",
                "send_action": {"type": "stripe_refund", "invoice_id": "in_123"},
            },
        ),
        (
            "payment_channel",
            {
                "channel": "Stripe",
                "send_action": {"type": "dispatch"},
            },
        ),
    ],
)
def test_money_safe_approval_routes_to_draft_approve_money(push_harness, case_name, kwargs):
    store, service, sender, _now, _ids, _scope, _emitter = push_harness

    item = store.create_approval_item(
        "default",
        item_id=f"approve:money-{case_name}",
        recipient="Acme Vendor",
        draft_text="Approve invoice payment of $250",
        context_summary="Vendor renewal invoice ready for review",
        title="Approve vendor invoice",
        subtitle="Vendor renewal invoice ready for review",
        **kwargs,
    )
    assert item_involves_money(item) is True
    service.drain_once()

    alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
    assert len(alert_jobs) == 1
    payload = alert_jobs[0]["payload"]
    assert payload["aps"]["category"] == CATEGORY_DRAFT_APPROVE_MONEY
    assert payload["aps"]["interruption-level"] == "active"
    assert payload["involves_money"] is True
    assert payload["hermex.item_id"] == f"approve:money-{case_name}"


# ── 3. Deduplication Across Repeated 15-Min Collector Ticks ──────────────────


def test_dedup_across_repeated_collector_ticks_and_process_reopen(push_harness):
    store, service, sender, now, _ids, _scope, _emitter = push_harness

    # Tick 1 (t=0): watchdog fails (non-blocking first backup failure -> active)
    store.report_watchdog_check(
        "default",
        "nightly_backup",
        False,
        title="Nightly backup failed",
        subtitle="Backup exited with status 1",
    )
    service.drain_once()
    assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 1
    first_job = sender.jobs[0]
    assert first_job["payload"]["aps"]["interruption-level"] == "active"

    # Tick 2 (t+15m): same check still failing with same tier (non-blocking explicit) -> DEDUPED
    now[0] += 900
    store.report_watchdog_check(
        "default",
        "nightly_backup",
        False,
        blocking=False,
        title="Nightly backup failed",
        subtitle="Still failing on retry",
    )
    service.drain_once()
    assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 1

    # Tick 3 (t+30m): simulate brand-new 15-min collector subprocess reopening inbox.sqlite3 -> STILL DEDUPED!
    now[0] += 900
    reopened_emitter = UnifiedInboxPushEmitter(
        inbox_db_path=store.path,
        push_service=service,
        clock=lambda: now[0],
    )
    reopened_store = UnifiedInboxStore(
        store.path,
        clock=lambda: now[0],
        use_timers=False,
        push_emitter=reopened_emitter,
    )
    try:
        reopened_store.report_watchdog_check(
            "default",
            "nightly_backup",
            False,
            blocking=False,
            title="Nightly backup failed",
            subtitle="Subprocess tick 3",
        )
        service.drain_once()
        assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 1

        # Tick 4 (t+45m): escalates to blocking (time_sensitive) -> RE-EMITS with SAME apns-collapse-id!
        now[0] += 900
        reopened_store.report_watchdog_check(
            "default",
            "nightly_backup",
            False,
            blocking=True,
            title="Nightly backup failed (3x)",
            subtitle="Blocking: repeated backup failures",
        )
        service.drain_once()
        alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
        assert len(alert_jobs) == 2
        assert alert_jobs[1]["payload"]["aps"]["interruption-level"] == "time-sensitive"
        assert alert_jobs[1]["collapse_id"] == first_job["collapse_id"]

        # Tick 5 (t+60m): still blocking -> DEDUPED again!
        now[0] += 900
        reopened_store.report_watchdog_check(
            "default",
            "nightly_backup",
            False,
            blocking=True,
            title="Nightly backup failed (4x)",
        )
        service.drain_once()
        assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 2
    finally:
        reopened_store.close()


def test_single_device_with_many_subscriptions_receives_only_one_push(push_harness):
    store, service, sender, _now, ids, _scope, _emitter = push_harness

    # Add 4 additional native_session alert subscriptions for the SAME physical device token.
    for idx in range(4):
        service.register(
            "principal:test",
            Scope("native_session", "default", f"chat-{idx}"),
            **ids,
            token="aa" * 32,
            environment="production",
            kind="alert",
            categories=("attention", "completion"),
            preview_enabled=True,
        )

    store.report_watchdog_check(
        "default",
        "oauth_token",
        False,
        title="OAuth token expired",
        subtitle="Sign in to reconnect",
    )
    service.drain_once()
    assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 1


# ── 4. Watchdog Auto-Retraction, Liveness Retraction & Dismiss Retraction ────


def test_watchdog_auto_retraction_cancels_pending_and_emits_silent_retract(push_harness):
    store, service, sender, now, _ids, _scope, _emitter = push_harness

    # Degraded watchdog enqueues an alert (do NOT drain yet).
    bad = store.report_watchdog_check(
        "default",
        "tunnel_health",
        False,
        blocking=True,
        title="Tailscale tunnel down",
    )
    push_id = bad["item"]["watchdog"]["push_id"]
    assert push_id

    # Before APNs even drained the alert, watchdog self-heals!
    now[0] += 5
    good = store.report_watchdog_check(
        "default",
        "tunnel_health",
        True,
        title="Tailscale tunnel healthy",
    )
    assert good["status"] == "resolved"
    assert good["retract_push_ids"] == [push_id]

    service.drain_once()

    # The pending unsent alert was cancelled before delivery; only the silent retraction drained!
    alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
    bg_jobs = [j for j in sender.jobs if j["kind"] == "background"]
    assert len(alert_jobs) == 0
    assert len(bg_jobs) == 1
    bg_payload = bg_jobs[0]["payload"]
    assert bg_payload["aps"] == {"content-available": 1}
    assert bg_payload["hermex.item_id"] == "watchdog:tunnel_health"
    assert bg_payload["hermex.watchdog_id"] == "tunnel_health"
    assert push_id in bg_payload["hermex.retract_push_ids"]
    assert bg_payload["hermex.inbox"]["version"] == 1
    assert bg_payload["hermex.inbox"]["scope"]

    # Repeated healthy tick emits ZERO duplicate retractions.
    now[0] += 900
    store.report_watchdog_check("default", "tunnel_health", True)
    service.drain_once()
    assert len([j for j in sender.jobs if j["kind"] == "background"]) == 1

    # A NEW incident later (incident_seq=2) DOES alert again!
    now[0] += 900
    bad2 = store.report_watchdog_check(
        "default",
        "tunnel_health",
        False,
        blocking=True,
        title="Tailscale tunnel down again",
    )
    assert bad2["item"]["watchdog"]["push_id"] != push_id
    service.drain_once()
    assert len([j for j in sender.jobs if j["kind"] == "alert"]) == 1


def test_liveness_auto_resolution_and_dismiss_emit_retraction(push_harness):
    store, service, sender, now, _ids, _scope, _emitter = push_harness

    # Register a real watchdog, advance past 2h silence, trigger liveness alert.
    store.report_watchdog_check("default", "disk_space", True)
    now[0] += 7300
    live = store.check_watchdog_liveness("default")
    assert live["alert_item"] is not None
    service.drain_once()
    alerts = [j for j in sender.jobs if j["kind"] == "alert"]
    assert len(alerts) == 1
    assert alerts[0]["payload"]["hermex.watchdog_id"] == WATCHDOG_LIVENESS_CHECK_ID

    # Fresh watchdog check resolves liveness -> retracts watchdog_liveness specifically!
    now[0] += 60
    res = store.report_watchdog_check("default", "disk_space", True)
    assert res["retract_push_ids"]
    service.drain_once()
    retract_jobs = [
        j for j in sender.jobs
        if j["kind"] == "background" and j["payload"].get("hermex.unified_inbox", {}).get("action") == "retract"
    ]
    assert len(retract_jobs) == 1
    assert retract_jobs[0]["payload"]["hermex.watchdog_id"] == WATCHDOG_LIVENESS_CHECK_ID
    assert retract_jobs[0]["payload"]["hermex.item_id"] == f"watchdog:{WATCHDOG_LIVENESS_CHECK_ID}"

    # Dismissing a degraded watchdog also emits a silent retraction.
    now[0] += 60
    store.report_watchdog_check("default", "cron_lag", False, blocking=True, title="Cron lagging")
    service.drain_once()
    store.dismiss_item("default", "watchdog:cron_lag")
    service.drain_once()
    retract_jobs = [
        j for j in sender.jobs
        if j["kind"] == "background" and j["payload"].get("hermex.unified_inbox", {}).get("action") == "retract"
    ]
    assert len(retract_jobs) == 2
    assert retract_jobs[-1]["payload"]["hermex.watchdog_id"] == "cron_lag"


# ── 5. Graceful No-Op, Presence Safety, Preview Privacy & Secret Scrubbing ───


def test_graceful_noop_without_transport_or_devices_and_fault_isolation(tmp_path: Path):
    # No push store configured at all -> store works normally with zero errors.
    store = UnifiedInboxStore(tmp_path / "standalone.sqlite3", use_timers=False)
    try:
        res = store.report_watchdog_check("default", "disk", False, blocking=True, title="Disk 95%")
        assert res["ok"] is True
        assert res["item"]["tier"] == "time_sensitive"
    finally:
        store.close()

    # Broken push emitter that raises on every call -> NEVER breaks UnifiedInboxStore!
    class ExplodingEmitter:
        def emit_item(self, *args, **kwargs):
            raise RuntimeError("simulated transport failure")

        def emit_retraction(self, *args, **kwargs):
            raise RuntimeError("simulated retraction failure")

    store2 = UnifiedInboxStore(
        tmp_path / "resilient.sqlite3",
        use_timers=False,
        push_emitter=ExplodingEmitter(),
    )
    try:
        r1 = store2.report_watchdog_check("default", "auth", False, blocking=True, title="Auth expired")
        assert r1["ok"] is True
        r2 = store2.report_watchdog_check("default", "auth", True)
        assert r2["ok"] is True
        ap = store2.create_approval_item(
            "default",
            recipient="Alex",
            channel="Email",
            draft_text="Hello Alex",
            context_summary="Quick follow-up",
            send_action={"type": "email"},
        )
        assert ap["kind"] == "approve"
    finally:
        store2.close()


def test_preview_privacy_and_secret_scrubbing_and_presence_preservation(push_harness):
    store, service, sender, _now, ids, _scope, _emitter = push_harness

    # Register a native_session lease and mark it foreground (user viewing a chat).
    chat_scope = Scope("native_session", "default", "active-chat")
    service.register(
        "principal:test",
        chat_scope,
        **ids,
        token="cc" * 32,
        environment="production",
        kind="alert",
        categories=("attention", "completion"),
        preview_enabled=True,
    )
    service.store.presence("principal:test", chat_scope, **ids, foreground=True)

    # Enqueue watchdog alert containing raw secrets in title/subtitle.
    store.report_watchdog_check(
        "default",
        "api_auth",
        False,
        blocking=True,
        title="Auth failed Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload123",
        subtitle="Key sk-ant-1234567890abcdef123456 failed at https://admin:superpass@api.example.com/v1?token=tok_secret999",
    )

    # Flip device preview preference to OFF *after* enqueue, *before* claim!
    service.refresh(
        "principal:test",
        **ids,
        token=None,
        environment="production",
        preview_enabled=False,
        accepts_scope=lambda _: True,
    )
    service.drain_once()

    alert_jobs = [j for j in sender.jobs if j["kind"] == "alert"]
    assert len(alert_jobs) >= 1
    for job in alert_jobs:
        serialized = json.dumps(job["payload"])
        assert "eyJhbGci" not in serialized
        assert "sk-ant-" not in serialized
        assert "superpass" not in serialized
        assert "tok_secret999" not in serialized
        # Previews-off dispatch-time redaction applied cleanly (generic copy, no KeyError!).
        assert job["payload"]["aps"]["alert"] == {
            "title": "Ava · Watchdog",
            "body": "A system check needs your attention.",
        }

    # Even with previews ON, secret scrubbing strips raw tokens from alert copy.
    preview_payload = build_unified_inbox_alert_payload(
        "default",
        {
            "id": "watchdog:key_leak",
            "kind": "fix",
            "source": "watchdog",
            "tier": "time_sensitive",
            "title": "Token ghp_abcdefghijklmnopqrstuvwxyz1234 expired",
            "subtitle": "api_key=my_secret_value_123 at https://user:pw123@host.local/?api_key=xyz987",
            "watchdog": {"check_id": "key_leak", "status": "degraded"},
        },
        preview_enabled=True,
    )
    assert preview_payload is not None
    dump = json.dumps(preview_payload)
    assert "ghp_abcdefgh" not in dump
    assert "my_secret_value_123" not in dump
    assert "pw123" not in dump
    assert "xyz987" not in dump
    assert "[redacted]" in dump


def test_collapse_id_is_bounded_and_deterministic():
    short_id = collapse_id_for("default", "watchdog:disk_space")
    assert short_id == "ui:default:watchdog:disk_space"
    assert len(short_id.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES

    long_id = collapse_id_for("default", "watchdog:" + "x" * 120)
    assert len(long_id.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES
    assert long_id == collapse_id_for("default", "watchdog:" + "x" * 120)
    assert long_id != collapse_id_for("default", "watchdog:" + "y" * 120)


# ── 6. Live Activity stageLabel + alertCategory + alertSummary Formatting ────


def test_live_activity_stage_and_blocking_alert_respect_privacy_and_finalization():
    scope = Scope("native_session", "default", "session-1")
    run = {"status": "usingTool", "started_at": 1_700_000_000.0, "updated_at": 1_700_000_045.0}

    # Previews ON: human-readable stageLabel + blocking watchdog alertCategory/alertSummary
    preview = AlertPreview(
        title="Harbor weekly review",
        step="Checking Harbor report",
        plan_done=2,
        plan_total=5,
        stage_label="Checking Harbor report with Bearer secret_token_12345678",
        alert_category="watchdog",
        alert_summary="Health 17/22 · token=secret_val_999",
    )
    cs_on = content_state(run, scope, preview=preview, previews=True)
    assert cs_on["stageLabel"].startswith("Checking Harbor report with [redacted]")
    assert len(cs_on["stageLabel"]) <= 64
    assert "secret_token_12345678" not in cs_on["stageLabel"]
    assert cs_on["alertCategory"] == "watchdog"
    assert cs_on["alertSummary"].startswith("Health 17/22")
    assert "secret_val_999" not in cs_on["alertSummary"]
    assert cs_on["plan"] == {"completed": 2, "total": 5}

    # Previews OFF: private stageLabel & alertSummary omitted; public alertCategory preserved
    cs_off = content_state(run, scope, preview=preview, previews=False)
    assert "stageLabel" not in cs_off
    assert "alertSummary" not in cs_off
    assert cs_off["alertCategory"] == "watchdog"

    # Dispatch-time redaction strips stageLabel & alertSummary cleanly
    redacted = dict(cs_on)
    redact_content_state(redacted, "default")
    assert redacted["previewsEnabled"] is False
    assert "stageLabel" not in redacted
    assert "alertSummary" not in redacted
    assert redacted["alertCategory"] == "watchdog"

    # Secure input (HERMEX_SECURE_INPUT_V1): strips ALL stage & alert fields
    secure_run = {**run, "status": "waitingForApproval"}
    secure_preview = AlertPreview(
        title="Vault unlock",
        ask="Enter master password",
        stage_label="Unlocking vault",
        alert_category="approval",
        alert_summary="Unlock vault",
        attention={
            "count": 1,
            "primary": {"category": "HERMEX_SECURE_INPUT_V1", "method": "vault.unlock_prompt"},
            "nearest_expires_at": 1_700_000_300.0,
        },
    )
    cs_sec = content_state(secure_run, scope, preview=secure_preview, previews=True)
    assert cs_sec["previewsEnabled"] is False
    assert "stageLabel" not in cs_sec
    assert "alertCategory" not in cs_sec
    assert "alertSummary" not in cs_sec

    # Terminal state (complete): clears stageLabel, alertCategory, alertSummary
    final_run = {**run, "status": "complete"}
    cs_done = content_state(final_run, scope, preview=preview, previews=True)
    assert cs_done["isFinal"] is True
    assert "stageLabel" not in cs_done
    assert "alertCategory" not in cs_done
    assert "alertSummary" not in cs_done

    # Unknown alert_category is rejected (strict allowlist: watchdog | approval)
    bad_cat_preview = AlertPreview(stage_label="Working", alert_category="marketing", alert_summary="Promo")
    cs_bad = content_state(run, scope, preview=bad_cat_preview, previews=True)
    assert "alertCategory" not in cs_bad
    assert "alertSummary" not in cs_bad
    assert cs_bad["stageLabel"] == "Working"

    # Backward compatibility: legacy JSON without 3.21 fields decodes cleanly
    legacy = AlertPreview.from_json(json.dumps({"title": "Legacy", "step": "Running tests"}))
    assert legacy is not None
    assert legacy.stage_label == ""
    assert legacy.alert_category == ""
    assert legacy.alert_summary == ""
    cs_legacy = content_state(run, scope, preview=legacy, previews=True)
    assert cs_legacy["stageLabel"] == "Running tests"


def test_live_activity_enrichment_helpers_for_watchdog_and_approval_items():
    wd_item = {
        "id": "watchdog:disk_space",
        "kind": "fix",
        "source": "watchdog",
        "tier": "time_sensitive",
        "title": "Disk usage at 94%",
        "done": False,
        "watchdog": {"check_id": "disk_space", "status": "degraded", "healthy_count": 17, "total_count": 22},
    }
    alert = format_live_activity_alert(item=wd_item, previews_enabled=True)
    assert alert == {"alertCategory": "watchdog", "alertSummary": "Health 17/22"}
    assert format_live_activity_alert(item=wd_item, previews_enabled=False) == {"alertCategory": "watchdog"}
    assert format_live_activity_alert(item=wd_item, previews_enabled=True, secure=True) == {}

    ap_item = {
        "id": "approve:1",
        "kind": "approve",
        "source": "saige",
        "tier": "active",
        "title": "Approve reply to Harbor",
        "done": False,
    }
    assert format_live_activity_alert(item=ap_item, previews_enabled=True) == {
        "alertCategory": "approval",
        "alertSummary": "Approve reply to Harbor",
    }

    assert format_live_activity_stage(tool="web_search", status="usingTool", previews_enabled=True) == "Using web search"
    assert format_live_activity_stage(step="Running tests", status="complete", previews_enabled=True) is None
    assert format_live_activity_stage(step="Running tests", status="usingTool", previews_enabled=False) is None

    base = {"sessionID": "s1", "status": "usingTool", "isFinal": False, "previewsEnabled": True}
    enriched = enrich_live_activity_content_state(base, step="Checking metrics", item=wd_item)
    assert enriched["stageLabel"] == "Checking metrics"
    assert enriched["alertCategory"] == "watchdog"
    assert enriched["alertSummary"] == "Health 17/22"

    # Secret scrubbing direct check
    assert "sk-proj-1234567890abcdef" not in scrub_sensitive_text("using sk-proj-1234567890abcdef now")
