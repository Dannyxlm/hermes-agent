"""End-to-end Photon script-cron delivery queue, anti-starvation, and settlement tests (Track 4 Unit 3).

Reproduces every Fable 5.2 & Astra 6.3 test-double scenario:
1. Head-of-line proof (Fable P0-A): pending Photon row while Photon is disconnected NEVER stalls
   a younger Telegram/other-platform row queued behind it; Photon row backs off via not_before
   and delivers once Photon connects.
2. Typed DeliveryDrainResult('not_ready') defers claim atomically with exponential backoff & per-pass skip.
3. Real execution ID settlement (Fable P1-2, Astra P0-2): script job enqueues ONE row under real
   execution_id (no synthetic :redeliver: suffix), settles cleanly to ok/delivered (both finish
   orders: bookkeeping-before-drain AND drain-before-bookkeeping), guards against newer fires,
   and does not let partial multi-target success clear job-wide delivery incidents.
4. Enqueue site, raw payload, single wrap, preserved attachments, frozen failure_deliver lane,
   drain re-entry guard, and already-terminal repeat-enqueue refusal (Fable P1-3, Astra P1-1).
5. Scoped max-age expiry: expires pending script_redelivery rows even while Photon is offline
   and settles to delivery_failed, without touching pending ai_cron rows.
6. Uncertain live failure refuses standalone fallback (Astra P0-1).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from cron import delivery_queue, scheduler, scheduler_bookkeeping, scheduler_delivery
from cron.delivery_queue import (
    DeliveryDrainResult,
    SCRIPT_REDELIVERY_SOURCE_KIND,
    drain,
    enqueue,
    get_status,
)
from cron.executions import create_execution, get_execution
from cron.incidents import DELIVERY_FAILURE_TYPE, get_incident, upsert_incident
from cron.jobs import create_job, get_job
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from plugins.platforms.photon.adapter import PhotonAdapter


@pytest.fixture
def isolated_cron_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", tmp_path / "cron" / "deliveries.db")
    return tmp_path


def _dummy_photon_adapter(*, connected: bool) -> PhotonAdapter:
    cfg = PlatformConfig(enabled=True, token="", extra={})
    adapter = PhotonAdapter(cfg)
    adapter._http_client = object() if connected else None  # type: ignore[assignment]
    return adapter


class _DummyLoop:
    def is_closed(self) -> bool:
        return False

    def is_running(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# 1. Head-of-line non-starvation (Fable P0-A + Astra P1-1)
# ---------------------------------------------------------------------------
def test_photon_down_does_not_stall_younger_telegram_delivery_and_delivers_once_ready(
    isolated_cron_home: Path,
) -> None:
    """Older Photon script row with Photon offline MUST NOT delay a younger Telegram row queued after it."""
    photon_job = {"id": "job-photon", "name": "Photon script", "no_agent": True, "deliver": "photon:+15551112222"}
    tg_job = {"id": "job-tg", "name": "Telegram AI", "deliver": "telegram:12345"}

    enqueue(
        "exec-photon-1",
        photon_job,
        "Photon payload",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    enqueue("exec-tg-2", tg_job, "Telegram payload", platform="telegram", source_kind="ai_cron")

    sent: list[tuple[str, str]] = []

    def _send(job: dict, content: str, for_failure: bool):
        sent.append((job["id"], content))
        return None

    # Pass 1: Photon offline (only telegram ready) -> Telegram delivers IMMEDIATELY; Photon stays pending!
    n1 = drain(_send, ready_platforms={"telegram"})
    assert n1 == 1
    assert sent == [("job-tg", "Telegram payload")]
    assert get_status("exec-tg-2")["status"] == "delivered"
    assert get_status("exec-photon-1")["status"] == "pending"

    # Pass 2: Photon connects -> Photon delivers cleanly!
    n2 = drain(_send, ready_platforms={"telegram", "photon"})
    assert n2 == 1
    assert sent == [("job-tg", "Telegram payload"), ("job-photon", "Photon payload")]
    assert get_status("exec-photon-1")["status"] == "delivered"


def test_typed_not_ready_defers_with_exponential_backoff_and_delivers_younger_in_same_drain(
    isolated_cron_home: Path,
) -> None:
    """Even without ready_platforms filter, typed DeliveryDrainResult('not_ready') avoids head-of-line stall."""
    now_box = [1000.0]
    enqueue(
        "exec-p-defer",
        {"id": "j-p", "no_agent": True, "deliver": "photon:+15551112222"},
        "Photon msg",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    enqueue("exec-tg-behind", {"id": "j-tg", "deliver": "telegram:999"}, "TG msg", platform="telegram")

    photon_ready = [False]
    delivered: list[str] = []

    def _send(job: dict, content: str, for_failure: bool):
        if job["id"] == "j-p" and not photon_ready[0]:
            return DeliveryDrainResult(status="not_ready")
        delivered.append(job["id"])
        return None

    # Single drain call: j-p defers with not_before = 1005.0, j-tg delivers IMMEDIATELY in same pass!
    n1 = drain(_send, now_fn=lambda: now_box[0])
    assert n1 == 1
    assert delivered == ["j-tg"]
    p_row = get_status("exec-p-defer")
    assert p_row["status"] == "pending"
    assert p_row["defer_count"] == 1
    assert p_row["not_before"] == pytest.approx(1005.0)

    # Before not_before elapses, drain does not re-claim j-p
    assert drain(_send, now_fn=lambda: 1002.0) == 0

    # Once Photon connects and not_before passes, j-p delivers
    photon_ready[0] = True
    assert drain(_send, now_fn=lambda: 1006.0) == 1
    assert delivered == ["j-tg", "j-p"]
    assert get_status("exec-p-defer")["status"] == "delivered"


def test_drain_delivery_queue_uses_runtime_adapter_readiness_not_config_only(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """drain_delivery_queue checks PhotonAdapter.is_runtime_ready (not config-only is_connected(cfg))."""
    disconnected_photon = _dummy_photon_adapter(connected=False)
    assert disconnected_photon.is_runtime_ready is False
    connected_photon = _dummy_photon_adapter(connected=True)
    assert connected_photon.is_runtime_ready is True

    enqueue(
        "exec-rt-photon",
        {"id": "j-p", "name": "Script", "no_agent": True, "deliver": "photon:+15550001111"},
        "Alert body",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )

    calls: list[str] = []
    monkeypatch.setattr(scheduler, "_deliver_result", lambda job, content, **kw: calls.append(content) or None)
    loop = _DummyLoop()

    # Disconnected Photon adapter -> row stays pending, zero _deliver_result calls!
    assert scheduler.drain_delivery_queue({Platform("photon"): disconnected_photon}, loop) == 0
    assert calls == []
    assert get_status("exec-rt-photon")["status"] == "pending"

    # Connected Photon adapter -> delivers cleanly!
    assert scheduler.drain_delivery_queue({Platform("photon"): connected_photon}, loop) == 1
    assert calls == ["Alert body"]
    assert get_status("exec-rt-photon")["status"] == "delivered"


# ---------------------------------------------------------------------------
# 2. Enqueue from _deliver_result: raw payload, single wrap, attachments,
#    failure_deliver lane, multi-target isolation, and drain re-entry guard
# ---------------------------------------------------------------------------
def test_script_deliver_result_enqueues_raw_content_preserves_attachments_single_wrap_and_multi_target_isolation(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-target script job: Target A (telegram) succeeds, Target B (photon) fails pre-send.
    Only Target B is queued under REAL execution_id with RAW content so drain wraps ONCE and keeps attachment!
    """
    att = isolated_cron_home / "report.png"
    att.write_bytes(b"\x89PNG\r\n\x1a\n")

    cfg = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(enabled=True, token="tg-tok", extra={}),
            Platform("photon"): PlatformConfig(enabled=True, token="", extra={}),
        }
    )
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {"wrap_response": True}})
    monkeypatch.setattr(
        "gateway.platforms.base.BasePlatformAdapter.filter_media_delivery_paths",
        staticmethod(lambda files: files),
    )

    standalone_calls: list[tuple[str, str, list]] = []

    def _fake_standalone_send(t, cleaned_content, media_files):
        standalone_calls.append((t.platform_name, cleaned_content, list(media_files)))
        if t.platform_name == "telegram":
            return {"success": True, "message_id": "tg-1"}, None
        return {
            "error": "sidecar offline",
            "retryable": True,
            "delivery": "none",
            "error_class": "sidecar_unavailable",
        }, None

    monkeypatch.setattr(scheduler_delivery, "_standalone_send", _fake_standalone_send)

    raw_content = f"Weekly metrics ready.\nMEDIA:{att}"
    job = {
        "id": "job-multi",
        "name": "Weekly Metrics",
        "no_agent": True,
        "execution_id": "exec-real-42",
        "deliver": "telegram:111,photon:+15559990000",
    }

    err = scheduler_delivery._deliver_result(job, raw_content, adapters=None, loop=None, for_failure=False)
    assert err is None  # Pre-send Photon outage queued cleanly (error does NOT override queued!)
    assert job.get("last_delivery_queued") is not None
    assert "photon:+15559990000" in job["last_delivery_queued"]

    # Queued under REAL execution_id (no :redeliver: suffix!) pinned ONLY to failed Photon target with RAW content
    row = get_status("exec-real-42")
    assert row is not None and row["status"] == "pending"
    assert row["content"] == raw_content
    assert row["platform"] == "photon"
    import json as _json
    qjob = _json.loads(row["job_json"])
    assert qjob["deliver"] == "photon:+15559990000"
    assert qjob["_from_delivery_queue"] is True

    # Now simulate gateway drain delivering the queued row:
    # Verify single wrap ("Cronjob Response:" appears ONCE!) and attachment preserved!
    drain_delivered: list[tuple[str, str, list]] = []

    def _fake_live_deliver(t, text, media_files, **kw):
        drain_delivered.append((t.platform_name, text, list(media_files)))
        return True

    monkeypatch.setattr(scheduler_delivery, "_deliver_via_live_adapter", _fake_live_deliver)
    monkeypatch.setattr(
        scheduler_delivery,
        "_prepare_target_delivery",
        lambda job, target, **kw: scheduler_delivery._TargetDelivery(
            job=job,
            platform=Platform(target["platform"]),
            platform_name=target["platform"],
            chat_id=target["chat_id"],
            thread_id=target.get("thread_id"),
            transport=object(),
            pconfig=cfg.platforms[Platform("photon")],
            runtime_adapter=None,
            target_adapters={},
            config=cfg,
            loop=_DummyLoop(),
            notify_delivery=True,
            origin={},
            origin_target=False,
            origin_user_id=None,
            is_dm_target=True,
            mirror_text="",
            mirror_this_target=False,
            in_channel_surface=False,
            inchannel_continuable=False,
            opened_thread_id=None,
            live_adapter_ready=True,
        ),
    )

    connected_photon = _dummy_photon_adapter(connected=True)
    assert scheduler.drain_delivery_queue({Platform("photon"): connected_photon}, _DummyLoop()) == 1
    assert len(drain_delivered) == 1
    plat, delivered_text, delivered_media = drain_delivered[0]
    assert plat == "photon"
    assert delivered_text.count("Cronjob Response:") == 1  # ZERO double-wrapping!
    assert len(delivered_media) == 1 and delivered_media[0][0] == str(att)
    assert get_status("exec-real-42")["status"] == "delivered"


def test_failure_deliver_lane_preserved_drain_reentry_blocked_and_terminal_repeat_not_requeued(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra P1-1 & Fable P1-3: failure_deliver pinned, drain never re-enqueues, terminal row not re-queued."""
    cfg = GatewayConfig(platforms={Platform("photon"): PlatformConfig(enabled=True, token="", extra={})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {"wrap_response": False}})
    monkeypatch.setattr(
        scheduler_delivery,
        "_standalone_send",
        lambda t, c, m: (
            {"error": "sidecar offline", "retryable": True, "delivery": "none", "error_class": "sidecar_unavailable"},
            None,
        ),
    )

    # 1. failure_deliver override lane preserved (like d64183335138)
    job = {
        "id": "job-fail-lane",
        "name": "Watchdog",
        "no_agent": True,
        "execution_id": "exec-fail-lane-1",
        "deliver": "local",
        "failure_deliver": "photon:+15558887777",
    }
    err = scheduler_delivery._deliver_result(job, "Script failed", adapters=None, loop=None, for_failure=True)
    assert err is None
    row = get_status("exec-fail-lane-1")
    import json as _json
    qjob = _json.loads(row["job_json"])
    assert qjob["failure_deliver"] == "photon:+15558887777"
    assert bool(row["for_failure"]) is True

    # 2. Drain re-entry guard: _from_delivery_queue=True MUST NOT re-enqueue and MUST return error!
    reentry_job = dict(qjob, execution_id="exec-reentry-99", _from_delivery_queue=True)
    re_err = scheduler_delivery._deliver_result(reentry_job, "Script failed", adapters=None, loop=None, for_failure=True)
    assert re_err is not None and "sidecar offline" in re_err
    assert get_status("exec-reentry-99") is None

    # 3. Repeat enqueue on an already-terminal row MUST NOT pretend queued success!
    enqueue("exec-already-done", {"id": "j-done"}, "old")
    assert delivery_queue.drain(lambda *a: None, execution_id="exec-already-done") == 1
    assert get_status("exec-already-done")["status"] == "delivered"
    repeat_job = {
        "id": "j-done",
        "name": "Done",
        "no_agent": True,
        "execution_id": "exec-already-done",
        "deliver": "photon:+15558887777",
    }
    rep_err = scheduler_delivery._deliver_result(repeat_job, "Duplicate attempt", adapters=None, loop=None, for_failure=False)
    assert rep_err is not None


# ---------------------------------------------------------------------------
# 3. Full Settlement (both finish orders + newer fire guard + partial incident guard + expiry)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("finish_order", ["bookkeeping_then_drain", "drain_then_bookkeeping"])
def test_script_execution_settles_under_real_execution_id_in_both_orders_and_respects_newer_fire(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    finish_order: str,
) -> None:
    """Fable P1-2 + Astra P0-2: script run settles delivery_queued -> ok & ledger queued -> delivered in BOTH orders."""
    created = create_job(prompt="script", schedule="every 1h", name="Photon Script", deliver="photon:+15551112222")
    job_id = created["id"]
    exec_id = create_execution(job_id, source="scheduled")["id"]

    job = dict(get_job(job_id), no_agent=True, execution_id=exec_id)
    enqueue(
        exec_id,
        dict(job, _from_delivery_queue=True),
        "Script output",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    job["last_delivery_queued"] = {"photon:+15551112222": {"status": "pending", "execution_id": exec_id}}

    class _RunD:
        def __init__(self):
            self.job = job
            self.success = True
            self.error = None
            self.delivery_error = None
            self.should_deliver = True
            self.unresolved_origin = False
            self.incident_acked = False
            self.failure_incident_id = None
            self.blocked_config = False
            self.prerun_report = False

    if finish_order == "bookkeeping_then_drain":
        scheduler_bookkeeping.finish_completed_run(_RunD(), fire_owner=None, execution_id=exec_id)
        mid_job = get_job(job_id)
        assert mid_job["last_status"] == "delivery_queued"
        assert exec_id in (mid_job.get("canonical_completions") or [])
        assert get_execution(exec_id)["delivery_outcome"] == "queued"

        assert drain(lambda *a: None, execution_id=exec_id) == 1
    else:
        assert drain(lambda *a: None, execution_id=exec_id) == 1
        scheduler_bookkeeping.finish_completed_run(_RunD(), fire_owner=None, execution_id=exec_id)

    settled_job = get_job(job_id)
    assert settled_job["last_status"] == "ok"
    assert settled_job["last_delivery_error"] is None
    assert settled_job.get("last_delivery_queued") is None
    assert get_execution(exec_id)["delivery_outcome"] == "delivered"

    # Newer fire guard: a late settlement for an older execution_id MUST NOT clobber a newer run!
    newer_exec = create_execution(job_id, source="scheduled")["id"]
    from cron.jobs import mark_job_run
    mark_job_run(job_id, False, "newer run failed", execution_id=newer_exec)
    from cron.delivery_outcome import settle_queued_delivery
    settle_queued_delivery(job_id, exec_id)
    assert get_job(job_id)["last_status"] == "error"


def test_partial_multi_target_success_does_not_resolve_job_wide_delivery_incident(
    isolated_cron_home: Path,
) -> None:
    """Astra P0-2 #3: when another target already failed, queued Photon child success must NOT clear job incident."""
    created = create_job(prompt="script", schedule="every 1h", name="Multi Target", deliver="telegram:1,photon:+1555")
    job_id = created["id"]
    inc_id, _ = upsert_incident(job_id, "output delivery failed", failure_type=DELIVERY_FAILURE_TYPE)
    enqueue(
        "exec-partial-1",
        {"id": job_id, "deliver": "photon:+1555", "_script_redelivery_partial_errors": ["telegram failed"]},
        "Body",
        platform="photon",
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    assert drain(lambda *a: None, execution_id="exec-partial-1") == 1
    inc = get_incident(inc_id)
    assert inc is not None and inc["state"] != "resolved"


def test_scoped_max_age_expiry_expires_script_retry_while_offline_without_touching_ai_cron(
    isolated_cron_home: Path,
) -> None:
    """Fable P0-A #4 + Astra P1-1: script_redelivery expires while Photon is offline; ai_cron stays pending."""
    created = create_job(prompt="script", schedule="every 5m", name="Fast Script", deliver="photon:+15551112222")
    job_id = created["id"]
    exec_id = create_execution(job_id, source="scheduled")["id"]

    job = dict(get_job(job_id), no_agent=True, execution_id=exec_id)
    enqueue(
        exec_id,
        dict(job, _from_delivery_queue=True),
        "Stale 5m output",
        platform="photon",
        max_age_seconds=300.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    enqueue(
        "exec-ai-keep",
        {"id": "ai-job", "deliver": "telegram:1"},
        "AI cron output",
        platform="telegram",
        source_kind="ai_cron",
    )

    job["last_delivery_queued"] = {"photon:+15551112222": {"status": "pending", "execution_id": exec_id}}

    class _RunD:
        def __init__(self):
            self.job = job
            self.success = True
            self.error = None
            self.delivery_error = None
            self.should_deliver = True
            self.unresolved_origin = False
            self.incident_acked = False
            self.failure_incident_id = None
            self.blocked_config = False
            self.prerun_report = False

    scheduler_bookkeeping.finish_completed_run(_RunD(), fire_owner=None, execution_id=exec_id)

    # Advance clock by 2 hours while Photon is STILL offline (ready_platforms=set())
    future_epoch = (datetime.now(timezone.utc) + timedelta(hours=2)).timestamp()
    called: list[str] = []
    drain(lambda j, c, f: called.append(j["id"]) or None, ready_platforms=set(), now_fn=lambda: future_epoch)

    # Script row expired cleanly into terminal failed (NOT delivered!) and settled job -> delivery_failed!
    assert get_status(exec_id)["status"] == "failed"
    assert "script_delivery_expired" in (get_status(exec_id)["error"] or "")
    assert get_job(job_id)["last_status"] == "delivery_failed"
    assert get_execution(exec_id)["delivery_outcome"] == "failed"

    # AI cron row was NOT expired by script max-age logic (still delivered normally, not expired!)
    assert "ai-job" in called
    assert get_status("exec-ai-keep")["status"] == "delivered"


def test_uncertain_live_failure_does_not_fall_through_to_standalone(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra P0-1: when live adapter sets live_uncertain=True, _deliver_result refuses standalone fallback."""
    cfg = GatewayConfig(platforms={Platform("photon"): PlatformConfig(enabled=True, token="", extra={})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {"wrap_response": False}})

    def _uncertain_live(t, text, media_files, *, target_errors, delivery_errors, unverified_targets):
        t.live_uncertain = True
        target_errors.append("live rich-link outcome uncertain")
        return False

    standalone_called = []
    monkeypatch.setattr(scheduler_delivery, "_deliver_via_live_adapter", _uncertain_live)
    monkeypatch.setattr(scheduler_delivery, "_deliver_standalone", lambda *a, **kw: standalone_called.append(True))
    monkeypatch.setattr(
        scheduler_delivery,
        "_prepare_target_delivery",
        lambda job, target, **kw: scheduler_delivery._TargetDelivery(
            job=job,
            platform=Platform("photon"),
            platform_name="photon",
            chat_id=target["chat_id"],
            thread_id=None,
            transport=object(),
            pconfig=cfg.platforms[Platform("photon")],
            runtime_adapter=None,
            target_adapters={},
            config=cfg,
            loop=_DummyLoop(),
            notify_delivery=True,
            origin={},
            origin_target=False,
            origin_user_id=None,
            is_dm_target=True,
            mirror_text="",
            mirror_this_target=False,
            in_channel_surface=False,
            inchannel_continuable=False,
            opened_thread_id=None,
            live_adapter_ready=True,
        ),
    )

    job = {"id": "j-unc", "name": "Uncertain", "no_agent": True, "execution_id": "exec-unc-1", "deliver": "photon:+1555"}
    err = scheduler_delivery._deliver_result(job, "https://cloudseed.co/a", adapters={Platform("photon"): object()}, loop=_DummyLoop())
    assert err is not None and "uncertain" in err
    assert standalone_called == []
    assert get_status("exec-unc-1") is None


# ---------------------------------------------------------------------------
# 4. Fable 5.2 Delta Regressions (P1-1 mixed lanes, P2-2 readiness/defer, P2-4, P2-5)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("finish_order", ["photon_first", "photon_first_then_session_fails", "others_first"])
def test_mixed_no_agent_photon_bot_chat_session_settlement_both_orders(
    isolated_cron_home: Path,
    finish_order: str,
) -> None:
    """Fable P1-1: settling queued Photon row MUST NOT wipe sibling bot-chat/session receipts
    or flip last_status to ok / ledger to delivered while other lanes remain pending!
    """
    from cron.jobs import load_jobs, save_jobs, update_job
    from cron.session_delivery_outcome import settle_receipt

    bot_dlv_id = "a" * 64
    sess_dlv_id = "b" * 64

    created = create_job(
        prompt="script",
        schedule="every 1h",
        name="Mixed Multi-Lane Script",
        deliver="photon:+15551112222",
    )
    job_id = created["id"]
    all_jobs = load_jobs()
    for j in all_jobs:
        if j["id"] == job_id:
            j["no_agent"] = True
            j["deliver"] = "photon:+15551112222,bot-chat:alice,session:sess-wake-1"
    save_jobs(all_jobs)
    exec_id = create_execution(job_id, source="scheduled")["id"]

    job = dict(get_job(job_id), execution_id=exec_id)
    enqueue(
        exec_id,
        dict(job, deliver="photon:+15551112222", _from_delivery_queue=True),
        "Mixed output",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )
    job["last_delivery_queued"] = {
        "photon:+15551112222": {"status": "pending", "execution_id": exec_id, "platform": "photon"},
        "bot-chat:alice": {"status": "queued", "delivery_id": bot_dlv_id},
        "session:sess-wake-1": {"status": "queued", "delivery_id": sess_dlv_id},
    }
    update_job(job_id, {"last_delivery_queued": dict(job["last_delivery_queued"])})

    class _RunD:
        def __init__(self):
            self.job = job
            self.success = True
            self.error = None
            self.delivery_error = None
            self.should_deliver = True
            self.unresolved_origin = False
            self.incident_acked = False
            self.failure_incident_id = None
            self.blocked_config = False
            self.prerun_report = False

    scheduler_bookkeeping.finish_completed_run(_RunD(), fire_owner=None, execution_id=exec_id)
    assert get_job(job_id)["last_status"] == "delivery_queued"
    assert get_execution(exec_id)["delivery_outcome"] == "queued"

    producer = {"id": job_id, "execution_id": exec_id}

    if finish_order in ("photon_first", "photon_first_then_session_fails"):
        # Step 1: Photon settles FIRST -> MUST remove ONLY Photon receipt and stay delivery_queued / queued!
        assert drain(lambda *a: None, execution_id=exec_id) == 1
        mid = get_job(job_id)
        assert mid["last_status"] == "delivery_queued"
        assert get_execution(exec_id)["delivery_outcome"] == "queued"
        remaining = mid["last_delivery_queued"]
        assert "photon:+15551112222" not in remaining
        assert remaining["bot-chat:alice"]["delivery_id"] == bot_dlv_id
        assert remaining["session:sess-wake-1"]["delivery_id"] == sess_dlv_id

        # Step 2: Bot Chat settles -> session wake still pending!
        assert settle_receipt(isolated_cron_home, producer, bot_dlv_id, None, "settled", None) is True
        mid2 = get_job(job_id)
        assert mid2["last_status"] == "delivery_queued"
        assert get_execution(exec_id)["delivery_outcome"] == "queued"
        assert list(mid2["last_delivery_queued"].keys()) == ["session:sess-wake-1"]

        # Step 3: session wake settles (either ok or failed)
        if finish_order == "photon_first":
            assert settle_receipt(isolated_cron_home, producer, sess_dlv_id, "session:sess-wake-1", "settled", None) is True
            done = get_job(job_id)
            assert done["last_status"] == "ok"
            assert done["last_delivery_queued"] is None
            assert get_execution(exec_id)["delivery_outcome"] == "delivered"
        else:
            assert settle_receipt(isolated_cron_home, producer, sess_dlv_id, "session:sess-wake-1", "failed", "wake refused") is True
            done = get_job(job_id)
            assert done["last_status"] == "delivery_failed"
            assert "wake refused" in (done["last_delivery_error"] or "")
            assert done["last_delivery_queued"] is None
            assert get_execution(exec_id)["delivery_outcome"] == "failed"
    else:
        # Reverse order: Bot Chat + session wake settle FIRST, Photon remains queued until drain!
        assert settle_receipt(isolated_cron_home, producer, bot_dlv_id, None, "settled", None) is True
        assert settle_receipt(isolated_cron_home, producer, sess_dlv_id, "session:sess-wake-1", "settled", None) is True
        mid = get_job(job_id)
        assert mid["last_status"] == "delivery_queued"
        assert get_execution(exec_id)["delivery_outcome"] == "queued"
        assert list(mid["last_delivery_queued"].keys()) == ["photon:+15551112222"]

        # Now Photon drains -> settles to ok / delivered!
        assert drain(lambda *a: None, execution_id=exec_id) == 1
        done = get_job(job_id)
        assert done["last_status"] == "ok"
        assert done["last_delivery_queued"] is None
        assert get_execution(exec_id)["delivery_outcome"] == "delivered"


def test_bare_photon_home_lane_preserves_home_routing_mirroring_and_failure_deliver(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fable P2-4 & P2-5: bare deliver='photon' stays 'photon' (not explicit) so home mirroring
    is preserved on drain, and failure_deliver is NOT stripped from the queued job snapshot.
    """
    import json as _json

    home_chat = "+15557778888"
    monkeypatch.setenv("PHOTON_HOME_CHANNEL", home_chat)
    cfg = GatewayConfig(
        platforms={
            Platform("photon"): PlatformConfig(
                enabled=True, token="", extra={"home_channel": home_chat}
            )
        }
    )
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: cfg)
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {"wrap_response": False, "mirror_delivery": True}})
    monkeypatch.setattr(
        scheduler_delivery,
        "_standalone_send",
        lambda t, c, m: (
            {"error": "sidecar offline", "retryable": True, "delivery": "none", "error_class": "sidecar_unavailable"},
            None,
        ),
    )

    job = {
        "id": "job-bare-home",
        "name": "Bare Home Photon",
        "no_agent": True,
        "execution_id": "exec-bare-home-1",
        "deliver": "photon",
        "failure_deliver": "telegram:99999",
    }
    err = scheduler_delivery._deliver_result(job, "Daily home brief", adapters=None, loop=None, for_failure=False)
    assert err is None
    row = get_status("exec-bare-home-1")
    assert row is not None and row["status"] == "pending"
    qjob = _json.loads(row["job_json"])
    # P2-5: bare home lane stays "photon" (NOT rewritten to explicit "photon:+15557778888")!
    assert qjob["deliver"] == "photon"
    # P2-4: failure_deliver is preserved on the queued job snapshot!
    assert qjob["failure_deliver"] == "telegram:99999"

    # Verify draining qjob resolves _resolved_from="home", reaches home_chat, and keeps mirror_this_target=True!
    resolved = scheduler_delivery._resolve_delivery_targets(qjob, for_failure=False)
    assert len(resolved) == 1
    assert resolved[0]["chat_id"] == home_chat
    assert resolved[0]["_resolved_from"] == "home"
    assert scheduler_delivery._target_mirror_eligible(qjob, resolved[0], global_mirror=True) is True


def test_photon_booting_not_ready_and_drain_pre_send_unavailable_defers_not_fails(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fable P2-2: booting sidecar before /healthz is not_ready; pre-send unavailable during drain defers with backoff."""
    cfg = PlatformConfig(enabled=True, token="", extra={})
    adapter = PhotonAdapter(cfg)
    adapter._http_client = object()  # type: ignore[assignment]
    adapter._autostart_sidecar = True
    adapter._sidecar_proc = type("Proc", (), {"poll": lambda self: None})()  # type: ignore[assignment]

    # Before /healthz succeeds -> NOT ready!
    adapter._sidecar_healthy = False
    assert adapter.is_runtime_ready is False
    # After /healthz succeeds -> ready!
    adapter._sidecar_healthy = True
    assert adapter.is_runtime_ready is True

    enqueue(
        "exec-drain-presend",
        {"id": "j-ps", "name": "Script", "no_agent": True, "deliver": "photon:+15550002222"},
        "Body",
        platform="photon",
        max_age_seconds=1800.0,
        source_kind=SCRIPT_REDELIVERY_SOURCE_KIND,
    )

    def _fake_deliver_presend_fail(qjob, qcontent, **kw):
        qjob["_drain_pre_send_unavailable"] = True
        return "live adapter send failed: connect refused"

    monkeypatch.setattr(scheduler, "_deliver_result", _fake_deliver_presend_fail)
    assert scheduler.drain_delivery_queue({Platform("photon"): adapter}, _DummyLoop()) == 0
    row = get_status("exec-drain-presend")
    # Row deferred cleanly with backoff instead of terminalizing as failed!
    assert row["status"] == "pending"
    assert row["defer_count"] == 1
    assert row["not_before"] > 0
