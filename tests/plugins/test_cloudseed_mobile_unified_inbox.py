"""Tests for the CloudSeed Mobile Unified Inbox backend, watchdogs, draft holds, and cron bridge."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from cron.inbox import INBOX_MARKER
from plugins.cloudseed_mobile import unified_inbox as ui
from plugins.cloudseed_mobile.dashboard import plugin_api as api

P = "/api/plugins/cloudseed_mobile"


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _seed_state_db(path: Path, rows: list[dict]) -> Path:
    """Create a minimal v0.23.6-compatible state.db with sessions rows."""
    db = sqlite3.connect(path)
    try:
        db.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'cron',
                title TEXT,
                model_config TEXT,
                started_at REAL NOT NULL,
                ended_at REAL,
                end_reason TEXT,
                last_activity_at REAL,
                last_read_at REAL,
                archived INTEGER NOT NULL DEFAULT 0,
                hidden INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        for row in rows:
            db.execute(
                """
                INSERT INTO sessions (
                    id, source, title, model_config, started_at, ended_at,
                    end_reason, last_activity_at, last_read_at, archived, hidden
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row.get("source", "cron"),
                    row.get("title"),
                    json.dumps(row["model_config"]) if row.get("model_config") is not None else None,
                    row.get("started_at", 1_700_000_000.0),
                    row.get("ended_at"),
                    row.get("end_reason"),
                    row.get("last_activity_at"),
                    row.get("last_read_at"),
                    int(row.get("archived", 0)),
                    int(row.get("hidden", 0)),
                ),
            )
        db.commit()
    finally:
        db.close()
    return path


@pytest.fixture
def store_and_clock(tmp_path):
    clock = FakeClock()
    sent: list[dict] = []
    store = ui.UnifiedInboxStore(
        tmp_path / "unified-inbox" / "inbox.sqlite3",
        clock=clock,
        dispatch_callback=sent.append,
        use_timers=False,
    )
    yield store, clock, sent
    store.close()


@pytest.fixture
def api_client(monkeypatch, tmp_path):
    home = tmp_path / "hermes-home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: home)
    monkeypatch.setattr(api, "owner_config", lambda: {"owner_user_id": "owner", "owner_provider": "basic"})

    clock = FakeClock()
    sent: list[dict] = []
    store = ui.UnifiedInboxStore(
        home / "webui" / "unified-inbox" / "inbox.sqlite3",
        clock=clock,
        dispatch_callback=sent.append,
        use_timers=False,
    )
    monkeypatch.setattr(api, "unified_inbox_store", lambda: store)

    app = FastAPI()

    @app.middleware("http")
    async def session(request, call_next):
        if request.headers.get("authorization") == "Bearer fixture":
            request.state.session = SimpleNamespace(user_id="owner", provider="basic")
        return await call_next(request)

    from hermes_cli.web_server_dashboard import _plugin_route_secret_scope

    app.include_router(
        api.router,
        prefix=P,
        dependencies=[Depends(_plugin_route_secret_scope)],
    )
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer fixture"
        yield client, home, store, clock, sent
    store.close()


# ── 1. Watchdog Healthy / Degraded / Self-Resolve / Push Retraction ────────


def test_watchdog_healthy_is_silent_and_updates_proof_of_life(store_and_clock):
    store, clock, _ = store_and_clock

    res = store.report_watchdog_check(
        "default",
        "disk_usage",
        True,
        title="Root disk usage",
        metric_value=42.0,
        metric_threshold=90.0,
    )
    assert res["ok"] is True
    assert res["status"] == "healthy"
    assert res["item"] is None
    assert res["retract_push_ids"] == []
    assert res["last_healthy_at"] == clock.now

    summary = res["systems_summary"]
    assert summary["healthy_count"] == 1
    assert summary["total_count"] == 1
    assert summary["all_healthy"] is True
    assert summary["last_checked_at"] == clock.now
    assert summary["last_healthy_at"] == clock.now
    assert summary["self_healing_count"] == 0

    listing = store.list_items("default")
    assert listing["items"] == []
    assert listing["unread_count"] == 0
    assert listing["systems_summary"]["all_healthy"] is True


def test_watchdog_degraded_deduplicates_and_tiers_blocking_conditions(store_and_clock):
    store, clock, _ = store_and_clock

    # Non-blocking minor alert -> active tier in Systems folder.
    r1 = store.report_watchdog_check(
        "default",
        "sync_latency",
        False,
        title="Sync latency elevated",
        subtitle="p95 at 2.4s",
        metric_value=2.4,
        metric_threshold=2.0,
        fix_label="Inspect sync",
        fix_action="watchdog:inspect_sync",
    )
    assert r1["status"] == "degraded"
    item1 = r1["item"]
    assert item1["id"] == "watchdog:sync_latency"
    assert item1["kind"] == "fix"
    assert item1["source"] == "watchdog"
    assert item1["folder_key"] == "systems"
    assert item1["folder_name"] == "Systems"
    assert item1["tier"] == "active"
    assert item1["watchdog"]["status"] == "degraded"
    assert item1["watchdog"]["check_id"] == "sync_latency"
    assert item1["watchdog"]["fix_label"] == "Inspect sync"
    assert item1["watchdog"]["fix_action"] == "watchdog:inspect_sync"

    # Disk >= 90% -> blocking -> time_sensitive.
    clock.advance(10)
    r_disk = store.report_watchdog_check(
        "default",
        "disk_root",
        False,
        title="Disk space critical",
        metric_value=93.5,
        metric_threshold=90,
        fix_label="Clean caches",
        fix_action="system:clean_caches",
    )
    assert r_disk["item"]["tier"] == "time_sensitive"
    assert r_disk["item"]["watchdog"]["metric_value"] == 93.5
    assert r_disk["item"]["watchdog"]["metric_threshold"] == 90

    # Auth expired -> blocking -> time_sensitive.
    clock.advance(10)
    r_auth = store.report_watchdog_check(
        "default",
        "google_oauth",
        False,
        title="Google OAuth token expired",
        fix_label="Reconnect Google",
        fix_action="oauth:reconnect:google",
    )
    assert r_auth["item"]["tier"] == "time_sensitive"

    # Repeated backup failure: 1st fail = active, 2nd consecutive fail = deduplicated + time_sensitive.
    clock.advance(10)
    b1 = store.report_watchdog_check("default", "nightly_backup", False, title="Nightly backup failed")
    assert b1["item"]["tier"] == "active"
    created_at = b1["item"]["created_at"]

    clock.advance(30)
    b2 = store.report_watchdog_check("default", "nightly_backup", False, title="Nightly backup failed again")
    assert b2["item"]["id"] == "watchdog:nightly_backup"
    assert b2["item"]["created_at"] == created_at
    assert b2["item"]["tier"] == "time_sensitive"
    assert b2["item"]["watchdog"]["consecutive_failures"] == 2

    listing = store.list_items("default")
    ids = [it["id"] for it in listing["items"]]
    assert ids.count("watchdog:nightly_backup") == 1
    assert len(ids) == 4
    assert listing["systems_summary"]["healthy_count"] == 0
    assert listing["systems_summary"]["total_count"] == 4
    assert listing["systems_summary"]["all_healthy"] is False


def test_watchdog_self_resolve_closes_item_and_emits_push_retraction(store_and_clock):
    store, clock, _ = store_and_clock

    degraded = store.report_watchdog_check(
        "default",
        "disk_root",
        False,
        title="Disk usage at 92%",
        metric_value=92,
        metric_threshold=90,
        push_id="push-disk-inc-1",
    )
    assert degraded["item"]["done"] is False
    assert degraded["item"]["watchdog"]["status"] == "degraded"
    assert degraded["systems_summary"]["all_healthy"] is False

    clock.advance(120)
    resolved = store.report_watchdog_check(
        "default",
        "disk_root",
        True,
        title="Disk usage healthy",
        metric_value=61,
        metric_threshold=90,
    )
    assert resolved["status"] == "resolved"
    assert resolved["retract_push_ids"] == ["push-disk-inc-1"]
    assert resolved["last_healthy_at"] == clock.now
    assert resolved["item"]["done"] is True
    assert resolved["item"]["unread"] is False
    assert resolved["item"]["watchdog"]["status"] == "resolved"
    assert resolved["systems_summary"]["healthy_count"] == 1
    assert resolved["systems_summary"]["total_count"] == 1
    assert resolved["systems_summary"]["all_healthy"] is True
    assert resolved["systems_summary"]["self_healing_count"] == 1

    # Active inbox hides resolved item; push retraction ID is visible in envelope.
    listing = store.list_items("default")
    assert listing["items"] == []
    assert "push-disk-inc-1" in listing["retract_push_ids"]

    # Another healthy heartbeat stays silent and emits no duplicate retraction.
    clock.advance(60)
    quiet = store.report_watchdog_check("default", "disk_root", True, metric_value=60)
    assert quiet["status"] == "healthy"
    assert quiet["item"] is None
    assert quiet["retract_push_ids"] == []


# ── 2. Watchdog-of-Watchdogs (2h Staleness Alert) ──────────────────────────


def test_watchdog_of_watchdogs_alerts_after_2h_silence_and_auto_resolves(store_and_clock):
    store, clock, _ = store_and_clock

    store.report_watchdog_check("default", "disk_root", True)
    store.report_watchdog_check("default", "backup_job", True)

    # Just under 2 hours: still fresh, no alert.
    clock.advance(7199)
    fresh = store.check_watchdog_liveness("default", max_silence_seconds=7200)
    assert fresh["stale_check_ids"] == []
    assert fresh["alert_item"] is None
    assert fresh["systems_summary"]["all_healthy"] is True

    # Cross 2 hours: silence triggers synthetic watchdog_liveness fix item.
    clock.advance(2)
    stale = store.check_watchdog_liveness("default", max_silence_seconds=7200)
    assert stale["stale_check_ids"] == ["backup_job", "disk_root"]
    alert = stale["alert_item"]
    assert alert is not None
    assert alert["id"] == "watchdog:watchdog_liveness"
    assert alert["kind"] == "fix"
    assert alert["folder_key"] == "systems"
    assert alert["title"] == "Watchdogs haven't reported in 2h"
    assert alert["tier"] == "time_sensitive"
    assert alert["watchdog"]["check_id"] == "watchdog_liveness"
    assert alert["watchdog"]["status"] == "degraded"
    assert stale["systems_summary"]["all_healthy"] is False

    # Polling list_items also surfaces the liveness alert.
    listing = store.list_items("default")
    assert [it["id"] for it in listing["items"]] == ["watchdog:watchdog_liveness"]
    assert listing["systems_summary"]["all_healthy"] is False

    # Once all registered watchdogs report again, liveness auto-resolves and retracts its push.
    clock.advance(30)
    store.report_watchdog_check("default", "disk_root", True)
    recovery = store.report_watchdog_check("default", "backup_job", True)
    assert len(recovery["retract_push_ids"]) == 1
    assert recovery["retract_push_ids"][0].startswith("watchdog:default:watchdog_liveness:")
    assert recovery["systems_summary"]["all_healthy"] is True
    assert store.list_items("default")["items"] == []


# ── 3. Saige / Draft Approval 5s Hold + Auto-Done + Undo ───────────────────


def test_saige_draft_approve_hold_and_undo_cancels_dispatch(store_and_clock):
    store, clock, sent = store_and_clock

    draft = store.create_approval_item(
        "default",
        item_id="approve:saige-1",
        recipient="alex@example.com",
        channel="email",
        draft_text="Hi Alex, following up on Thursday's proposal.",
        context_summary="Follow-up requested after Tuesday call",
        send_action="gmail:send_draft:d-123",
    )
    assert draft["kind"] == "approve"
    assert draft["source"] == "saige"
    assert draft["done"] is False
    assert draft["approval"]["state"] == "pending"
    assert draft["approval"]["hold_seconds"] == 5.0

    # Approve: enters 5s holding state, marks done=True immediately, does NOT send yet.
    approved = store.approve_item("default", "approve:saige-1")
    assert approved["ok"] is True
    assert approved["hold_seconds"] == 5.0
    assert approved["hold_until"] == clock.now + 5.0
    token = approved["undo_token"]
    assert isinstance(token, str) and len(token) >= 16
    assert approved["item"]["done"] is True
    assert approved["item"]["unread"] is False
    assert approved["item"]["approval"]["state"] == "holding"
    assert approved["item"]["approval"]["undo_token"] == token
    assert sent == []

    # Wrong undo token is rejected.
    with pytest.raises(ui.UnifiedInboxConflict):
        store.undo_approve("default", "approve:saige-1", "wrong-token")

    # Undo within the 5s hold window (at +3s): cancels send and restores pending + done=False.
    clock.advance(3.0)
    undone = store.undo_approve("default", "approve:saige-1", token)
    assert undone["undone"] is True
    assert undone["item"]["done"] is False
    assert undone["item"]["unread"] is True
    assert undone["item"]["approval"]["state"] == "pending"
    assert "undo_token" not in undone["item"]["approval"]

    # Advancing well past the original hold window never triggers dispatch.
    clock.advance(20.0)
    assert store.flush_due_holds("default") == []
    assert sent == []

    # Re-approve and let the 5s hold expire -> dispatches exactly once and locks out undo.
    reapproved = store.approve_item("default", "approve:saige-1")
    new_token = reapproved["undo_token"]
    clock.advance(4.9)
    assert store.flush_due_holds("default") == []
    assert sent == []

    clock.advance(0.2)
    dispatched = store.flush_due_holds("default")
    assert len(dispatched) == 1
    assert dispatched[0]["approval"]["state"] == "sent"
    assert dispatched[0]["done"] is True
    assert len(sent) == 1
    assert sent[0]["id"] == "approve:saige-1"

    # Flushing again is idempotent (no double-send); undo after send is refused.
    assert store.flush_due_holds("default") == []
    assert len(sent) == 1
    with pytest.raises(ui.UnifiedInboxConflict):
        store.undo_approve("default", "approve:saige-1", new_token)


def test_real_timer_hold_dispatches_and_cancels_on_undo(tmp_path):
    fired = threading.Event()
    dispatched: list[dict] = []

    def on_send(item: dict) -> None:
        dispatched.append(item)
        fired.set()

    store = ui.UnifiedInboxStore(
        tmp_path / "timers.sqlite3",
        clock=time.time,
        dispatch_callback=on_send,
        use_timers=True,
    )
    try:
        store.create_approval_item(
            "default",
            item_id="approve:cancel-me",
            recipient="sam@example.com",
            channel="sms",
            draft_text="On my way",
            context_summary="ETA text",
            send_action="sms:send:1",
            hold_seconds=0.25,
        )
        res = store.approve_item("default", "approve:cancel-me")
        store.undo_approve("default", "approve:cancel-me", res["undo_token"])
        time.sleep(0.35)
        assert dispatched == []

        store.create_approval_item(
            "default",
            item_id="approve:send-me",
            recipient="sam@example.com",
            channel="sms",
            draft_text="Confirmed",
            context_summary="Confirm meeting",
            send_action="sms:send:2",
            hold_seconds=0.05,
        )
        store.approve_item("default", "approve:send-me")
        assert fired.wait(timeout=2.0) is True
        assert [d["id"] for d in dispatched] == ["approve:send-me"]
    finally:
        store.close()


def test_dismiss_and_bulk_done_never_dispatch_approval_drafts(store_and_clock):
    store, clock, sent = store_and_clock

    store.create_approval_item(
        "default",
        item_id="approve:d1",
        recipient="a@example.com",
        channel="email",
        draft_text="Draft 1",
        context_summary="Ctx 1",
        send_action="gmail:send:1",
    )
    store.create_approval_item(
        "default",
        item_id="approve:d2",
        recipient="b@example.com",
        channel="email",
        draft_text="Draft 2",
        context_summary="Ctx 2",
        send_action="gmail:send:2",
    )
    store.upsert_item(
        "default",
        item_id="reply:r1",
        kind="reply",
        source="teammate",
        title="Matisse finished deck",
        subtitle="Ready for review",
    )

    # Dismiss pending draft -> dismissed, never sent.
    d_res = store.dismiss_item("default", "approve:d1")
    assert d_res["item"]["done"] is True
    assert d_res["item"]["approval"]["state"] == "dismissed"

    # Put d2 into holding, then bulk_done(d2, r1) -> cancels hold, marks dismissed, NEVER sends!
    store.approve_item("default", "approve:d2")
    bulk = store.bulk_done("default", ["approve:d2", "reply:r1"])
    assert set(bulk["updated_ids"]) == {"approve:d2", "reply:r1"}
    by_id = {it["id"]: it for it in bulk["items"]}
    assert by_id["approve:d2"]["done"] is True
    assert by_id["approve:d2"]["approval"]["state"] == "dismissed"
    assert by_id["reply:r1"]["done"] is True

    clock.advance(60.0)
    assert store.flush_due_holds("default") == []
    assert sent == []


# ── 4. Bridge Hermes v0.23.6 Cron Inbox (state.db Read-Only) ──────────────


def test_cron_inbox_projection_is_readonly_and_maps_to_scheduled(store_and_clock, tmp_path):
    store, clock, _ = store_and_clock

    state_db = _seed_state_db(
        tmp_path / "state.db",
        [
            {
                "id": "sess-cron-finished",
                "title": "Morning Brief",
                "model_config": {
                    INBOX_MARKER: {
                        "job_id": "job-brief",
                        "job_name": "Morning Brief",
                        "delivered_at": clock.now - 30.0,
                        "preview": "3 meetings today, inbox zero achieved.",
                    }
                },
                "started_at": clock.now - 60.0,
                "ended_at": clock.now - 30.0,
                "end_reason": "cron_complete",
                "last_read_at": 0.0,
            },
            {
                # Compressed root must be skipped (continuation child holds live item).
                "id": "sess-cron-compressed-root",
                "model_config": {
                    INBOX_MARKER: {
                        "job_id": "job-brief",
                        "job_name": "Stale Root",
                        "delivered_at": clock.now - 500.0,
                        "preview": "Should not appear",
                    }
                },
                "started_at": clock.now - 600.0,
                "ended_at": clock.now - 500.0,
                "end_reason": "compression",
                "last_read_at": 0.0,
            },
            {
                # Still running cron session -> can_continue_in_place=False.
                "id": "sess-cron-running",
                "model_config": {
                    INBOX_MARKER: {
                        "job_id": "job-sync",
                        "job_name": "Hourly Sync",
                        "delivered_at": clock.now - 5.0,
                        "preview": "Running...",
                    }
                },
                "started_at": clock.now - 10.0,
                "ended_at": None,
                "last_read_at": 0.0,
            },
            {
                # Normal non-cron chat -> must NOT be projected.
                "id": "sess-regular-chat",
                "source": "gui",
                "title": "Regular chat",
                "model_config": {"theme": "dark"},
                "started_at": clock.now - 20.0,
                "ended_at": clock.now - 10.0,
                "last_read_at": 0.0,
            },
        ],
    )
    # Lock down state.db read-only at OS level to prove zero writes happen.
    before_bytes = state_db.read_bytes()
    state_db.chmod(0o444)
    try:
        listing = store.list_items("default", state_db_path=state_db)
        by_id = {it["id"]: it for it in listing["items"]}
        assert set(by_id) == {"cron:sess-cron-finished", "cron:sess-cron-running"}

        finished = by_id["cron:sess-cron-finished"]
        assert finished["kind"] == "scheduled"
        assert finished["source"] == "cron"
        assert finished["folder_key"] == "scheduled"
        assert finished["folder_name"] == "Scheduled"
        assert finished["title"] == "Morning Brief"
        assert finished["subtitle"] == "3 meetings today, inbox zero achieved."
        assert finished["unread"] is True
        assert finished["done"] is False
        assert finished["scheduled"]["session_id"] == "sess-cron-finished"
        assert finished["scheduled"]["job_id"] == "job-brief"
        assert finished["scheduled"]["job_name"] == "Morning Brief"
        assert finished["scheduled"]["result_summary"] == "3 meetings today, inbox zero achieved."
        assert finished["scheduled"]["can_continue_in_place"] is True
        assert isinstance(finished["scheduled"]["quick_replies"], list) and finished["scheduled"]["quick_replies"]

        running = by_id["cron:sess-cron-running"]
        assert running["scheduled"]["can_continue_in_place"] is False

        # Snooze & Done overlays work without touching read-only state.db.
        store.snooze_item("default", "cron:sess-cron-finished", snooze_seconds=3600)
        assert "cron:sess-cron-finished" not in {
            it["id"] for it in store.list_items("default", state_db_path=state_db)["items"]
        }
        clock.advance(3601)
        assert "cron:sess-cron-finished" in {
            it["id"] for it in store.list_items("default", state_db_path=state_db)["items"]
        }

        store.bulk_done("default", ["cron:sess-cron-finished"])
        assert "cron:sess-cron-finished" not in {
            it["id"] for it in store.list_items("default", state_db_path=state_db)["items"]
        }
        assert state_db.read_bytes() == before_bytes
    finally:
        state_db.chmod(0o644)


# ── 5. REST API End-to-End (Auth, Profile Fencing, Routes) ─────────────────


def test_rest_api_full_lifecycle_and_fences(api_client):
    client, home, store, clock, sent = api_client

    # Seed a v0.23.6 cron_inbox session in the mounted profile's state.db.
    _seed_state_db(
        home / "state.db",
        [
            {
                "id": "cron-rest-1",
                "model_config": {
                    INBOX_MARKER: {
                        "job_id": "job-digest",
                        "job_name": "Daily Digest",
                        "delivered_at": clock.now - 10.0,
                        "preview": "All metrics green.",
                    }
                },
                "started_at": clock.now - 20.0,
                "ended_at": clock.now - 10.0,
                "last_read_at": 0.0,
            }
        ],
    )

    # 1. Owner auth fence (401 without session).
    unauth = client.get(f"{P}/unified-inbox", headers={"Authorization": ""})
    assert unauth.status_code == 401

    # 2. Profile fences: unknown query profile -> 404 from dashboard secret scope; body profile mismatch -> 403.
    unknown_profile = client.get(f"{P}/unified-inbox", params={"profile": "other"})
    assert unknown_profile.status_code == 404
    wrong_body_profile = client.post(
        f"{P}/unified-inbox/done",
        json={"profile": "other", "item_id": "cron:cron-rest-1"},
    )
    assert wrong_body_profile.status_code == 403

    # 3. Create Saige draft approval via POST /unified-inbox/items.
    created = client.post(
        f"{P}/unified-inbox/items",
        json={
            "id": "approve:rest-1",
            "kind": "approve",
            "source": "saige",
            "title": "Reply to Jordan",
            "subtitle": "Confirm Q3 timeline",
            "approval": {
                "recipient": "jordan@example.com",
                "channel": "email",
                "draft_text": "Q3 timeline looks good!",
                "context_summary": "Jordan asked for confirmation",
                "hold_seconds": 5,
                "send_action": "gmail:send:rest-1",
            },
        },
    )
    assert created.status_code == 200
    assert created.headers["cache-control"] == "private, no-store"

    # 4. Report degraded watchdog via POST /unified-inbox/watchdog/report.
    wd_bad = client.post(
        f"{P}/unified-inbox/watchdog/report",
        json={
            "check_id": "disk_root",
            "ok": False,
            "title": "Disk at 94%",
            "metric_value": 94,
            "metric_threshold": 90,
            "fix_label": "Free space",
            "fix_action": "system:prune",
            "push_id": "push-rest-disk-1",
        },
    )
    assert wd_bad.status_code == 200
    assert wd_bad.json()["item"]["tier"] == "time_sensitive"
    assert wd_bad.json()["systems_summary"]["all_healthy"] is False

    # 5. GET /unified-inbox returns watchdog (time_sensitive first), approval, and cron scheduled item.
    listed = client.get(f"{P}/unified-inbox")
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "private, no-store"
    body = listed.json()
    assert body["protocol_version"] == 1
    assert body["feature_versions"]["unified_inbox"] == 1
    assert [it["id"] for it in body["items"]] == [
        "watchdog:disk_root",
        "approve:rest-1",
        "cron:cron-rest-1",
    ]

    # 6. Approve -> 5s hold -> Undo via REST.
    app_res = client.post(f"{P}/unified-inbox/approve", json={"item_id": "approve:rest-1"})
    assert app_res.status_code == 200
    undo_token = app_res.json()["undo_token"]
    assert app_res.json()["item"]["done"] is True
    assert app_res.json()["item"]["approval"]["state"] == "holding"

    clock.advance(2.0)
    undo_res = client.post(
        f"{P}/unified-inbox/undo",
        json={"item_id": "approve:rest-1", "undo_token": undo_token},
    )
    assert undo_res.status_code == 200
    assert undo_res.json()["undone"] is True
    assert undo_res.json()["item"]["done"] is False
    assert undo_res.json()["item"]["approval"]["state"] == "pending"

    # 7. Snooze via REST hides item until expiry.
    snooze_res = client.post(
        f"{P}/unified-inbox/snooze",
        json={"item_id": "approve:rest-1", "snooze_seconds": 600},
    )
    assert snooze_res.status_code == 200
    assert "approve:rest-1" not in [it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]]
    assert "approve:rest-1" in [
        it["id"] for it in client.get(f"{P}/unified-inbox", params={"include_snoozed": "true"}).json()["items"]
    ]

    # 8. Bulk Done via REST clears draft + cron item WITHOUT sending the draft.
    done_res = client.post(
        f"{P}/unified-inbox/done",
        json={"item_ids": ["approve:rest-1", "cron:cron-rest-1"]},
    )
    assert done_res.status_code == 200
    clock.advance(700)
    assert store.flush_due_holds("default") == []
    assert sent == []

    # 9. Watchdog self-resolves via REST and emits push retraction ID.
    wd_ok = client.post(
        f"{P}/unified-inbox/watchdog/report",
        json={"check_id": "disk_root", "ok": True, "metric_value": 55},
    )
    assert wd_ok.status_code == 200
    assert wd_ok.json()["status"] == "resolved"
    assert wd_ok.json()["retract_push_ids"] == ["push-rest-disk-1"]
    assert wd_ok.json()["systems_summary"]["all_healthy"] is True

    # 10. 2h silence triggers liveness check via REST.
    clock.advance(7205)
    live = client.post(f"{P}/unified-inbox/watchdog/liveness", json={})
    assert live.status_code == 200
    assert live.json()["alert_item"]["title"] == "Watchdogs haven't reported in 2h"
def test_rest_api_error_codes_and_module_helpers(api_client):
    client, _home, store, clock, sent = api_client

    # 404 on unknown item.
    assert client.post(f"{P}/unified-inbox/approve", json={"item_id": "approve:missing"}).status_code == 404
    assert client.post(f"{P}/unified-inbox/dismiss", json={"item_id": "approve:missing"}).status_code == 404

    # Module-level helper functions work cleanly with explicit store/profile.
    wd = ui.report_watchdog_check("helper_check", True, profile="default", store=store)
    assert wd["systems_summary"]["healthy_count"] == 1
    assert ui.check_watchdog_liveness(7200, profile="default", store=store)["alert_item"] is None

    store.create_approval_item(
        "default",
        item_id="approve:helper-1",
        recipient="ops@example.com",
        channel="email",
        draft_text="Ship it",
        context_summary="Release approval",
        send_action="gmail:send:helper-1",
    )
    hold = ui.approve_item("approve:helper-1", profile="default", store=store)
    assert hold["item"]["approval"]["state"] == "holding"

    # Bad undo token via REST -> 409 conflict.
    bad_undo = client.post(
        f"{P}/unified-inbox/undo",
        json={"item_id": "approve:helper-1", "undo_token": "not-valid"},
    )
    assert bad_undo.status_code == 409

    # Module-level undo restores pending.
    undone = ui.undo_approve("approve:helper-1", hold["undo_token"], profile="default", store=store)
    assert undone["item"]["approval"]["state"] == "pending"
    assert undone["item"]["done"] is False

    # Dismiss via REST never dispatches.
    dis = client.post(f"{P}/unified-inbox/dismiss", json={"item_id": "approve:helper-1"})
    assert dis.status_code == 200
    assert dis.json()["item"]["approval"]["state"] == "dismissed"
    clock.advance(30.0)
    assert store.flush_due_holds("default") == []
    assert sent == []


# ── 6. Interactivity (/reply, /fix) + Honest Approval State + Undo Timer ───


def test_reply_cron_and_native_items_and_validation(api_client):
    client, home, store, clock, _sent = api_client

    state_db = _seed_state_db(
        home / "state.db",
        [
            {
                "id": "cron-reply-1",
                "title": "Morning Digest",
                "model_config": {
                    INBOX_MARKER: {
                        "job_id": "job-digest",
                        "job_name": "Morning Digest",
                        "delivered_at": clock.now - 10.0,
                        "preview": "Everything green.",
                    }
                },
                "started_at": clock.now - 20.0,
                "ended_at": clock.now - 10.0,
                "last_read_at": 0.0,
            }
        ],
    )
    before_bytes = state_db.read_bytes()
    state_db.chmod(0o444)
    try:
        # Cron Inbox reply marks read + done in cron_overlays without touching read-only state.db.
        cron_res = client.post(
            f"{P}/unified-inbox/reply",
            json={"item_id": "cron:cron-reply-1", "text": "Looks good, thanks!"},
        )
        assert cron_res.status_code == 200
        body = cron_res.json()
        assert body["ok"] is True
        assert body["item_id"] == "cron:cron-reply-1"
        assert body["session_id"] == "cron-reply-1"
        assert body["text"] == "Looks good, thanks!"
        assert body["state"] == "replied"
        assert body["item"]["done"] is True
        assert body["item"]["unread"] is False
        assert body["item"]["reply"]["text"] == "Looks good, thanks!"
        assert body["item"]["reply"]["state"] == "replied"
        assert state_db.read_bytes() == before_bytes

        # Item is hidden from default active list and visible with include_done=True.
        assert "cron:cron-reply-1" not in [it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]]
        done_items = {
            it["id"]: it
            for it in client.get(f"{P}/unified-inbox", params={"include_done": "true"}).json()["items"]
        }
        assert done_items["cron:cron-reply-1"]["reply"]["text"] == "Looks good, thanks!"
    finally:
        state_db.chmod(0o644)

    # Native item reply marks read & done and persists reply metadata (including session_id when present).
    store.upsert_item(
        "default",
        item_id="reply:native-1",
        kind="reply",
        source="teammate",
        title="Matisse sent a mockup",
        subtitle="Check hero spacing",
        scheduled={"session_id": "sess-matisse-42"},
    )
    native_res = client.post(
        f"{P}/unified-inbox/reply",
        json={"item_id": "reply:native-1", "text": "  Ship it!  "},
    )
    assert native_res.status_code == 200
    nbody = native_res.json()
    assert nbody["ok"] is True
    assert nbody["item_id"] == "reply:native-1"
    assert nbody["session_id"] == "sess-matisse-42"
    assert nbody["text"] == "Ship it!"
    assert nbody["state"] == "replied"
    assert nbody["item"]["done"] is True
    assert nbody["item"]["unread"] is False
    assert nbody["item"]["reply"]["text"] == "Ship it!"

    # Validation: empty / whitespace text -> 400, >4000 chars -> 400, missing item -> 404.
    assert client.post(f"{P}/unified-inbox/reply", json={"item_id": "reply:native-1", "text": ""}).status_code == 400
    assert client.post(f"{P}/unified-inbox/reply", json={"item_id": "reply:native-1", "text": "   "}).status_code == 400
    assert (
        client.post(f"{P}/unified-inbox/reply", json={"item_id": "reply:native-1", "text": "x" * 4001}).status_code
        == 400
    )
    assert (
        client.post(f"{P}/unified-inbox/reply", json={"item_id": "reply:does-not-exist", "text": "hi"}).status_code
        == 404
    )
    assert (
        client.post(f"{P}/unified-inbox/reply", json={"item_id": "cron:does-not-exist", "text": "hi"}).status_code
        == 404
    )


def test_fix_endpoint_rerun_honest_resolution_and_handoffs(api_client, monkeypatch, tmp_path):
    client, _home, store, _clock, _sent = api_client

    store.report_watchdog_check(
        "default",
        "dbrain-read-path",
        False,
        title="Dbrain memory unreachable",
        subtitle="timeout",
        blocking=True,
        fix_label="Re-run",
        fix_action="rerun",
    )
    store.report_watchdog_check(
        "default",
        "auth-claude-safety",
        False,
        title="Claude login needs sign-in",
        blocking=True,
        fix_label="Sign in",
        fix_action="sign_in",
    )

    # 1. Non-rerun actions return honest open_thread handoff and resolved=False.
    for action in ("sign_in", "free_up", "open_thread", "custom_action"):
        res = client.post(
            f"{P}/unified-inbox/fix",
            json={"item_id": "watchdog:auth-claude-safety", "action": action},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["item_id"] == "watchdog:auth-claude-safety"
        assert body["action"] == action
        assert body["resolved"] is False
        assert body["handoff"] == "open_thread"
        assert body["systems_summary"]["all_healthy"] is False

    # 2. Rerun when collector does NOT resolve the check -> NEVER fakes resolved=True!
    still_broken_script = tmp_path / "collector_still_broken.py"
    still_broken_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    monkeypatch.setattr(ui, "WATCHDOG_COLLECTOR_PATH", still_broken_script)

    still_res = client.post(
        f"{P}/unified-inbox/fix",
        json={"item_id": "watchdog:dbrain-read-path", "action": "rerun"},
    )
    assert still_res.status_code == 200
    sbody = still_res.json()
    assert sbody["ok"] is True
    assert sbody["action"] == "rerun"
    assert sbody["collector_ran"] is True
    assert sbody["resolved"] is False
    assert sbody["systems_summary"]["all_healthy"] is False

    # 3. Rerun when collector is missing -> does not crash, NEVER fakes resolved=True.
    monkeypatch.setattr(ui, "WATCHDOG_COLLECTOR_PATH", tmp_path / "missing_collector.py")
    missing_res = client.post(
        f"{P}/unified-inbox/fix",
        json={"item_id": "watchdog:dbrain-read-path", "action": "rerun"},
    )
    assert missing_res.status_code == 200
    assert missing_res.json()["collector_ran"] is False
    assert missing_res.json()["resolved"] is False

    # 4. Rerun when collector actually resolves the check -> reports resolved=True honestly.
    repo_root = Path(__file__).resolve().parents[2]
    resolving_script = tmp_path / "collector_resolves.py"
    resolving_script.write_text(
        f"import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        f"from plugins.cloudseed_mobile.unified_inbox import UnifiedInboxStore\n"
        f"s = UnifiedInboxStore({str(store.path)!r}, use_timers=False)\n"
        f"s.report_watchdog_check('default', 'dbrain-read-path', True)\n"
        f"s.close()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui, "WATCHDOG_COLLECTOR_PATH", resolving_script)

    ok_res = client.post(
        f"{P}/unified-inbox/fix",
        json={"item_id": "watchdog:dbrain-read-path", "action": "rerun"},
    )
    assert ok_res.status_code == 200
    obody = ok_res.json()
    assert obody["ok"] is True
    assert obody["collector_ran"] is True
    assert obody["resolved"] is True
    assert obody["systems_summary"]["healthy_count"] == 1
    assert obody["systems_summary"]["total_count"] == 2

    # 5. Missing item -> 404.
    assert client.post(f"{P}/unified-inbox/fix", json={"item_id": "watchdog:missing", "action": "rerun"}).status_code == 404


def test_approve_edited_draft_option_label_review_url_and_honest_states(api_client, tmp_path):
    client, _home, store, clock, sent = api_client

    # Create approval item with review_url via REST upsert -> review_url must be preserved.
    created = client.post(
        f"{P}/unified-inbox/items",
        json={
            "id": "approve:saige-kajabi-1",
            "kind": "approve",
            "source": "saige",
            "title": "Saige draft · Kajabi",
            "subtitle": "Community Q&A",
            "approval": {
                "recipient": "Reseller Mastermind",
                "channel": "Kajabi",
                "draft_text": "Original draft reply",
                "context_summary": "Member asked about sourcing",
                "hold_seconds": 5,
                "send_action": {"type": "kajabi_publish_draft", "staged_id": "st-9"},
                "review_url": "https://admin.kajabi.com/communities/1/posts/99",
            },
        },
    )
    assert created.status_code == 200
    assert created.json()["item"]["approval"]["review_url"] == "https://admin.kajabi.com/communities/1/posts/99"

    # Approve with edited_draft and option_label -> persisted before hold AND delivered to dispatch callback.
    app_res = client.post(
        f"{P}/unified-inbox/approve",
        json={
            "item_id": "approve:saige-kajabi-1",
            "edited_draft": "Edited warmer reply for the member!",
            "option_label": "Warm & direct",
        },
    )
    assert app_res.status_code == 200
    app_payload = app_res.json()["item"]["approval"]
    assert app_payload["state"] == "holding"
    assert app_payload["edited_draft"] == "Edited warmer reply for the member!"
    assert app_payload["option_label"] == "Warm & direct"
    assert app_payload["review_url"] == "https://admin.kajabi.com/communities/1/posts/99"

    # With a succeeding dispatch callback -> transitions honestly to "sent".
    clock.advance(6.0)
    finalized = store.flush_due_holds("default")
    assert len(finalized) == 1
    assert finalized[0]["approval"]["state"] == "sent"
    assert finalized[0]["approval"]["edited_draft"] == "Edited warmer reply for the member!"
    assert finalized[0]["approval"]["option_label"] == "Warm & direct"
    assert finalized[0]["approval"]["review_url"] == "https://admin.kajabi.com/communities/1/posts/99"
    assert len(sent) == 1
    assert sent[0]["approval"]["edited_draft"] == "Edited warmer reply for the member!"
    assert sent[0]["approval"]["option_label"] == "Warm & direct"

    # Without a dispatch callback -> transitions honestly to "approved" (NEVER falsely "sent"!).
    no_cb_clock = FakeClock()
    no_cb_store = ui.UnifiedInboxStore(
        tmp_path / "no-cb.sqlite3",
        clock=no_cb_clock,
        dispatch_callback=None,
        use_timers=False,
    )
    try:
        no_cb_store.create_approval_item(
            "default",
            item_id="approve:no-cb-1",
            recipient="Kajabi Community",
            channel="Kajabi",
            draft_text="Draft awaiting manual publish",
            context_summary="No dispatcher wired",
            send_action={"type": "kajabi_publish_draft", "staged_id": "st-10"},
            review_url="https://admin.kajabi.com/communities/1/posts/100",
        )
        no_cb_store.approve_item(
            "default",
            "approve:no-cb-1",
            edited_draft="Polished draft",
            option_label="Concise",
        )
        no_cb_clock.advance(6.0)
        done_no_cb = no_cb_store.flush_due_holds("default")
        assert len(done_no_cb) == 1
        assert done_no_cb[0]["approval"]["state"] == "approved"
        assert done_no_cb[0]["approval"]["edited_draft"] == "Polished draft"
        assert done_no_cb[0]["approval"]["option_label"] == "Concise"
        assert done_no_cb[0]["approval"]["review_url"] == "https://admin.kajabi.com/communities/1/posts/100"
        assert no_cb_store.get_item("default", "approve:no-cb-1")["approval"]["state"] == "approved"

        # Re-approving an already-approved item is rejected with conflict.
        with pytest.raises(ui.UnifiedInboxConflict):
            no_cb_store.approve_item("default", "approve:no-cb-1")
    finally:
        no_cb_store.close()

    # With a failing dispatch callback -> stays honestly "approved" (NEVER "sent") and records dispatch_error.
    fail_clock = FakeClock()

    def failing_dispatch(_item):
        raise RuntimeError("kajabi 502")

    fail_store = ui.UnifiedInboxStore(
        tmp_path / "fail-cb.sqlite3",
        clock=fail_clock,
        dispatch_callback=failing_dispatch,
        use_timers=False,
    )
    try:
        fail_store.create_approval_item(
            "default",
            item_id="approve:fail-cb-1",
            recipient="Kajabi Community",
            channel="Kajabi",
            draft_text="Draft that fails dispatch",
            context_summary="Simulated outage",
            send_action="kajabi:publish:1",
            hold_seconds=0,
        )
        res = fail_store.approve_item("default", "approve:fail-cb-1")
        assert res["item"]["approval"]["state"] == "approved"
        assert res["item"]["approval"]["dispatch_error"] == "RuntimeError"
        assert fail_store.flush_due_holds("default") == []
    finally:
        fail_store.close()


def test_undo_wrong_or_expired_token_preserves_active_timer(tmp_path):
    # Part A: Wrong undo token with real timer must NOT cancel timer or strand item in holding.
    fired = threading.Event()
    dispatched: list[dict] = []

    def on_send(item: dict) -> None:
        dispatched.append(item)
        fired.set()

    store = ui.UnifiedInboxStore(
        tmp_path / "undo-wrong-token.sqlite3",
        clock=time.time,
        dispatch_callback=on_send,
        use_timers=True,
    )
    try:
        store.create_approval_item(
            "default",
            item_id="approve:timer-safe",
            recipient="sam@example.com",
            channel="email",
            draft_text="Confirming slot",
            context_summary="Calendar hold",
            send_action="gmail:send:timer-safe",
            hold_seconds=0.2,
        )
        store.approve_item("default", "approve:timer-safe")
        assert ("default", "approve:timer-safe") in store._hold_timers

        with pytest.raises(ui.UnifiedInboxConflict):
            store.undo_approve("default", "approve:timer-safe", "wrong-token-attempt")

        # Active timer must still be registered and fire cleanly to finalize the hold.
        assert ("default", "approve:timer-safe") in store._hold_timers
        assert fired.wait(timeout=2.0) is True
        assert [d["id"] for d in dispatched] == ["approve:timer-safe"]
        deadline = time.monotonic() + 2.0
        state = None
        while time.monotonic() < deadline:
            state = store.get_item("default", "approve:timer-safe")["approval"]["state"]
            if state == "sent":
                break
            time.sleep(0.01)
        assert state == "sent"
    finally:
        store.close()

    # Part B: Expired undo window must NOT cancel timer before failing validation.
    fake_clock = FakeClock()
    exp_store = ui.UnifiedInboxStore(
        tmp_path / "undo-expired-token.sqlite3",
        clock=fake_clock,
        dispatch_callback=None,
        use_timers=True,
    )
    try:
        exp_store.create_approval_item(
            "default",
            item_id="approve:expired-undo",
            recipient="sam@example.com",
            channel="email",
            draft_text="Expiring hold",
            context_summary="Test expired undo",
            send_action="gmail:send:expired",
            hold_seconds=60.0,
        )
        hold = exp_store.approve_item("default", "approve:expired-undo")
        assert ("default", "approve:expired-undo") in exp_store._hold_timers

        fake_clock.advance(61.0)
        with pytest.raises(ui.UnifiedInboxConflict, match="expired"):
            exp_store.undo_approve("default", "approve:expired-undo", hold["undo_token"])

        # Timer was NOT cancelled by the rejected expired undo, and hold can still finalize cleanly.
        assert ("default", "approve:expired-undo") in exp_store._hold_timers
        finalized = exp_store.flush_due_holds("default")
        assert len(finalized) == 1
        assert finalized[0]["approval"]["state"] == "approved"
    finally:
        exp_store.close()


def test_read_only_list_items_does_not_contend_with_write_lock(tmp_path):
    """WAL mode + read_connection() let GET /unified-inbox succeed with zero write locks."""
    clock = FakeClock()
    db_path = tmp_path / "wal-readonly.sqlite3"
    store = ui.UnifiedInboxStore(db_path, clock=clock, use_timers=False)
    try:
        # Verify WAL mode is active on inbox.sqlite3.
        with store.read_connection() as rdb:
            mode = rdb.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"

        store.report_watchdog_check("default", "box-health", True, title="Box healthy")
        store.create_approval_item(
            "default",
            item_id="approve:wal-read",
            recipient="alex@example.com",
            channel="email",
            draft_text="Hello",
            context_summary="Test read concurrency",
            send_action="gmail:send:wal-read",
        )

        # Hold an exclusive write lock on a separate connection.
        writer = sqlite3.connect(db_path, timeout=5, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            t0 = time.perf_counter()
            assert store.flush_due_holds("default") == []
            liveness = store.check_watchdog_liveness("default")
            assert liveness["ok"] is True
            assert liveness["stale_check_ids"] == []
            listing = store.list_items("default", state_db_path=tmp_path / "missing-state.db")
            summary = store.systems_summary("default")
            item = store.get_item("default", "approve:wal-read")
            elapsed = time.perf_counter() - t0

            assert listing["ok"] is True
            assert [it["id"] for it in listing["items"]] == ["approve:wal-read"]
            assert summary["healthy_count"] == 1
            assert item is not None and item["id"] == "approve:wal-read"
            # Must not wait for the 3s/5s busy timeout because zero write locks are acquired.
            assert elapsed < 1.0
        finally:
            writer.rollback()
            writer.close()
    finally:
        store.close()


def test_project_cron_inbox_busy_fails_open_with_cached_fallback(tmp_path, monkeypatch, caplog):
    """If state.db raises OperationalError (locked/busy), return last cached cron items or []."""
    clock = FakeClock()
    store = ui.UnifiedInboxStore(tmp_path / "cron-busy.sqlite3", clock=clock, use_timers=False)
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            {
                "id": "sess-busy-1",
                "title": "Morning brief",
                "model_config": {
                    ui.INBOX_MARKER: {
                        "job_id": "job-1",
                        "job_name": "Morning Brief",
                        "preview": "All clear",
                        "delivered_at": clock.now - 10,
                    }
                },
                "started_at": clock.now - 20,
                "ended_at": clock.now - 10,
                "last_read_at": 0.0,
            }
        ],
    )
    try:
        # Warm cache with a healthy projection.
        warm = store.project_cron_inbox("default", state_db_path=state_db)
        assert [it["id"] for it in warm] == ["cron:sess-busy-1"]

        # Simulate state.db locked/busy OperationalError.
        real_connect = ui.sqlite3.connect

        class _BusyConn:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                pass

        def _busy_connect(target, *args, **kwargs):
            if "state.db" in str(target):
                return _BusyConn()
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(ui.sqlite3, "connect", _busy_connect)
        with caplog.at_level(logging.WARNING, logger="plugins.cloudseed_mobile.unified_inbox"):
            fallback = store.project_cron_inbox("default", state_db_path=state_db)
        assert [it["id"] for it in fallback] == ["cron:sess-busy-1"]
        assert any("busy/unavailable" in r.getMessage() for r in caplog.records)

        # Cold store with no prior cache fails open to [].
        cold_store = ui.UnifiedInboxStore(tmp_path / "cron-busy-cold.sqlite3", clock=clock, use_timers=False)
        try:
            assert cold_store.project_cron_inbox("default", state_db_path=state_db) == []
        finally:
            cold_store.close()
    finally:
        store.close()


def test_project_cron_inbox_ttl_cache_and_fresh_overlays(tmp_path, monkeypatch):
    """Production TTL cache avoids repeated state.db reads while still applying fresh overlays."""
    state_db = tmp_path / "state.db"
    now = time.time()
    _seed_state_db(
        state_db,
        [
            {
                "id": "sess-ttl-1",
                "title": "Hourly check",
                "model_config": {
                    ui.INBOX_MARKER: {
                        "job_id": "job-ttl",
                        "job_name": "Hourly Check",
                        "preview": "Green",
                        "delivered_at": now - 5,
                    }
                },
                "started_at": now - 10,
                "ended_at": now - 5,
                "last_read_at": 0.0,
            }
        ],
    )
    monkeypatch.setattr(ui, "_profile_state_db_path", lambda _profile: state_db)

    connect_count = 0
    real_connect = ui.sqlite3.connect

    def _counting_connect(target, *args, **kwargs):
        nonlocal connect_count
        if "state.db" in str(target):
            connect_count += 1
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(ui.sqlite3, "connect", _counting_connect)

    store = ui.UnifiedInboxStore(tmp_path / "cron-ttl.sqlite3", use_timers=True)
    try:
        first = store.project_cron_inbox("default")
        assert len(first) == 1
        assert first[0]["done"] is False
        assert connect_count == 1

        # Second call within TTL hits cache (no state.db connect).
        second = store.project_cron_inbox("default")
        assert len(second) == 1
        assert connect_count == 1

        # Marking cron item done updates cron_overlays immediately even during TTL hit.
        store.dismiss_item("default", "cron:sess-ttl-1")
        third = store.project_cron_inbox("default")
        assert len(third) == 1
        assert third[0]["done"] is True
        assert connect_count == 1

        # Explicitly passing state_db_path bypasses the TTL cache.
        store.project_cron_inbox("default", state_db_path=state_db)
        assert connect_count == 2
    finally:
        store.close()


def test_async_push_dispatch_non_blocking_vs_sync_for_tests(tmp_path, monkeypatch):
    """Production mode dispatches default push emitter off the HTTP thread; test mode stays sync."""
    # Part A: Production mode (use_timers=True + default UnifiedInboxPushEmitter) is async/non-blocking.
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    retract_finished = threading.Event()

    prod_store = ui.UnifiedInboxStore(tmp_path / "async-push.sqlite3", use_timers=True)
    try:
        def _slow_emit_item(profile, item, **_kwargs):
            started.set()
            release.wait(timeout=5.0)
            finished.set()

        def _slow_emit_retraction(profile, **_kwargs):
            retract_finished.set()

        monkeypatch.setattr(prod_store._push_emitter, "emit_item", _slow_emit_item)
        monkeypatch.setattr(prod_store._push_emitter, "emit_retraction", _slow_emit_retraction)

        t0 = time.perf_counter()
        prod_store.report_watchdog_check("default", "disk-space", False, title="Disk full")
        elapsed = time.perf_counter() - t0

        # Mutation must return immediately without waiting for _slow_emit_item.
        assert elapsed < 0.5
        assert started.wait(timeout=2.0) is True
        assert finished.is_set() is False
        release.set()
        assert finished.wait(timeout=2.0) is True

        # Resolving triggers async retraction push too.
        prod_store.report_watchdog_check("default", "disk-space", True, title="Disk ok")
        assert retract_finished.wait(timeout=2.0) is True
    finally:
        prod_store.close()

    # Part B: Custom push_emitter or use_timers=False executes synchronously.
    calls: list[str] = []

    class _SyncEmitter:
        def emit_item(self, profile, item):
            calls.append(f"item:{item['id']}")

        def emit_retraction(self, profile, **kwargs):
            calls.append(f"retract:{kwargs['item_id']}")

    sync_store = ui.UnifiedInboxStore(
        tmp_path / "sync-push.sqlite3",
        use_timers=True,
        push_emitter=_SyncEmitter(),
    )
    try:
        sync_store.report_watchdog_check("default", "sync-check", False, title="Broken")
        assert calls == ["item:watchdog:sync-check"]
        sync_store.report_watchdog_check("default", "sync-check", True, title="Fixed")
        assert calls == ["item:watchdog:sync-check", "retract:watchdog:sync-check"]
    finally:
        sync_store.close()


def test_rest_undo_supports_bulk_done_and_snooze_without_resurrecting_sent_approvals(api_client):
    client, _home, store, _clock, _sent = api_client

    store.create_approval_item(
        "default",
        item_id="approve:undo-done-1",
        recipient="mara@example.com",
        channel="email",
        draft_text="Hi Mara, sending the deck.",
        context_summary="Draft reply",
        send_action="kajabi:reply:1",
    )
    store.upsert_item(
        "default",
        item_id="reply:undo-done-2",
        kind="reply",
        source="teammate",
        title="Orchard review ready",
    )

    # Bulk done marks both done without sending draft.
    done_res = client.post(
        f"{P}/unified-inbox/done",
        json={"item_ids": ["approve:undo-done-1", "reply:undo-done-2"]},
    )
    assert done_res.status_code == 200
    assert [it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]] == []

    # Undo bulk done restores both to active pending state.
    undo_res = client.post(
        f"{P}/unified-inbox/undo",
        json={"action": "done", "item_ids": ["approve:undo-done-1", "reply:undo-done-2"]},
    )
    assert undo_res.status_code == 200
    assert set(undo_res.json()["restored_ids"]) == {"approve:undo-done-1", "reply:undo-done-2"}
    active = {it["id"]: it for it in client.get(f"{P}/unified-inbox").json()["items"]}
    assert set(active.keys()) == {"approve:undo-done-1", "reply:undo-done-2"}
    assert active["approve:undo-done-1"]["approval"]["state"] == "pending"

    # Snooze then undo snooze restores immediately.
    snz = client.post(
        f"{P}/unified-inbox/snooze",
        json={"item_id": "reply:undo-done-2", "snooze_seconds": 3600},
    )
    assert snz.status_code == 200
    assert "reply:undo-done-2" not in [it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]]

    undo_snz = client.post(
        f"{P}/unified-inbox/undo",
        json={"action": "snooze", "item_id": "reply:undo-done-2"},
    )
    assert undo_snz.status_code == 200
    assert "reply:undo-done-2" in [it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]]

    # An approved/holding item MUST reject undo_done (only undo_approve with token is allowed).
    client.post(f"{P}/unified-inbox/approve", json={"item_id": "approve:undo-done-1", "hold_seconds": 10})
    bad = client.post(
        f"{P}/unified-inbox/undo",
        json={"action": "done", "item_ids": ["approve:undo-done-1"]},
    )
    assert bad.status_code == 409


def _saige_draft(store, item_id: str) -> None:
    store.create_approval_item(
        "default",
        item_id=item_id,
        recipient="General",
        channel="Kajabi",
        draft_text="Hi Mara, it's live now.",
        context_summary="Where is the replay?",
        send_action={"type": "kajabi_publish_draft", "staged_id": "1"},
        review_url="https://app.kajabi.com/admin/communities/v2/1/staged_actions?open=1",
    )


def test_discard_reason_is_advertised_stored_and_removed_by_undo(api_client):
    client, _home, store, _clock, sent = api_client
    _saige_draft(store, "saige-draft-1")
    before = client.get(f"{P}/unified-inbox").json()
    assert before["feature_versions"]["dismiss_reason"] == 1
    assert "dismiss_reason" not in before["items"][0]["approval"]

    res = client.post(f"{P}/unified-inbox/dismiss", json={"item_id": "saige-draft-1", "reason": "discarded"})
    assert res.status_code == 200
    assert res.json()["item"]["approval"]["dismiss_reason"] == "discarded"
    assert client.get(f"{P}/unified-inbox").json()["items"] == []
    stored = client.get(f"{P}/unified-inbox", params={"include_done": True}).json()["items"][0]
    assert (stored["approval"]["state"], stored["approval"]["dismiss_reason"]) == ("dismissed", "discarded")

    undo = client.post(f"{P}/unified-inbox/undo", json={"action": "done", "item_ids": ["saige-draft-1"]})
    assert undo.status_code == 200
    back = client.get(f"{P}/unified-inbox").json()["items"][0]
    assert back["approval"]["state"] == "pending"
    assert "dismiss_reason" not in back["approval"]
    # After Undo, Done is only Done: the earlier discard must not come back with it.
    assert store.bulk_done("default", ["saige-draft-1"])["items"][0]["approval"].get("dismiss_reason") is None
    assert sent == []


def test_done_clear_all_and_plain_dismiss_never_record_a_discard(api_client):
    client, _home, store, _clock, _sent = api_client
    ids = ["saige-draft-1", "saige-draft-2", "saige-draft-3"]
    for item_id in ids:
        _saige_draft(store, item_id)
    # A reason on /done is not a discard either.
    client.post(f"{P}/unified-inbox/done", json={"item_ids": ids[:2], "reason": "discarded"})
    client.post(f"{P}/unified-inbox/dismiss", json={"item_id": ids[2]})
    items = client.get(f"{P}/unified-inbox", params={"include_done": True}).json()["items"]
    assert {it["id"]: it["approval"]["state"] for it in items} == dict.fromkeys(ids, "dismissed")
    assert not any("dismiss_reason" in it["approval"] for it in items)


@pytest.mark.parametrize("dispatches, state", [(False, "approved"), (True, "sent")])
def test_a_posted_draft_wins_over_a_later_discard(store_and_clock, dispatches, state):
    store, clock, _sent = store_and_clock
    if not dispatches:
        store.set_dispatch_callback(None)
    _saige_draft(store, "saige-draft-1")
    store.approve_item("default", "saige-draft-1", hold_seconds=1)
    clock.advance(2)
    store.flush_due_holds("default")
    item = store.dismiss_item("default", "saige-draft-1", reason="discarded")["item"]
    assert item["approval"]["state"] == state
    assert "dismiss_reason" not in item["approval"]


def test_dismiss_reason_rejects_unknown_values_and_other_kinds_without_clearing(api_client):
    client, _home, store, _clock, _sent = api_client
    _saige_draft(store, "saige-draft-1")
    store.upsert_item("default", item_id="reply:1", kind="reply", source="teammate", title="Deck is ready")
    for body in (
        {"item_id": "saige-draft-1", "reason": "posted"},
        {"item_id": "saige-draft-1", "reason": ["discarded"]},
        {"item_id": "reply:1", "reason": "discarded"},
        {"item_id": "cron:s1", "reason": "discarded"},
    ):
        assert client.post(f"{P}/unified-inbox/dismiss", json=body).status_code == 400
    assert {it["id"] for it in client.get(f"{P}/unified-inbox").json()["items"]} == {"saige-draft-1", "reply:1"}
    with store.read_connection() as db:
        assert db.execute("SELECT COUNT(*) FROM cron_overlays").fetchone()[0] == 0


def test_push_executor_uses_single_worker_fifo_and_dannyos_ui_lifecycle():
    assert ui.DEFAULT_PUSH_EXECUTOR_WORKERS == 1
    from tui_gateway.agent_factory import _tool_lifecycle_required_for_ui

    assert _tool_lifecycle_required_for_ui("mcp__dannyos__tasks_find") is True
    assert _tool_lifecycle_required_for_ui("mcp__dannyos__focus_get") is True
    assert _tool_lifecycle_required_for_ui("mcp_dannyos_task_update") is True
    assert _tool_lifecycle_required_for_ui("mcp__dannyos__lanes_list") is False
    assert _tool_lifecycle_required_for_ui("terminal") is False
