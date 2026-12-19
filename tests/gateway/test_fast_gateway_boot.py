"""Regression tests for PR0D / U17 fast Hermes gateway boot optimizations."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import run as gateway_run
from gateway import run_runtime
from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.run_fast_boot import (
    await_profile_mcp_discovery,
    cancel_gateway_mcp_discovery,
    discover_gateway_mcp_tools_parallel,
    pop_secondary_prewarm,
    prewarm_secondary_profiles_io,
    schedule_channel_directory_build,
    schedule_post_ready_planned_restart_notice,
    start_gateway_mcp_discovery,
    wait_for_profile_mcp_discovery_sync,
)
from gateway.session_authority import (
    backfill_compression_created_sources,
    backfill_legacy_session_owners,
)
from hermes_constants import get_hermes_home
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.waiting import async_wait_until


# ── Speedup 2A: parallel MCP discovery + Turn #1 per-profile wait ────────────────────────────────


@pytest.mark.asyncio
async def test_multiplex_mcp_discovery_runs_concurrently_and_preserves_profile_scope(
    tmp_path, monkeypatch
):
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()
    barrier = threading.Barrier(2, timeout=3.0)
    observed_homes: list[Path] = []
    lock = threading.Lock()

    def fake_discover():
        home = get_hermes_home().resolve()
        barrier.wait()
        with lock:
            observed_homes.append(home)
        return []

    monkeypatch.setattr("tools.mcp.manager.discover_mcp_tools", fake_discover)
    monkeypatch.setattr(
        gateway_run,
        "_multiplex_profile_homes",
        lambda _cfg: [("alpha", alpha), ("beta", beta)],
    )

    cfg = SimpleNamespace(multiplex_profiles=True)
    await asyncio.wait_for(discover_gateway_mcp_tools_parallel(cfg), timeout=5.0)
    assert set(observed_homes) == {alpha.resolve(), beta.resolve()}


@pytest.mark.asyncio
async def test_background_mcp_discovery_overlaps_start_and_turn_waits_only_for_own_profile(
    tmp_path, monkeypatch
):
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()

    alpha_started = threading.Event()
    alpha_release = threading.Event()
    alpha_done_flag = {"ready": False}
    beta_done_flag = {"ready": False}

    def fake_discover():
        home = get_hermes_home().resolve()
        if home == alpha.resolve():
            alpha_started.set()
            alpha_release.wait(timeout=5.0)
            alpha_done_flag["ready"] = True
        elif home == beta.resolve():
            beta_done_flag["ready"] = True
        return []

    monkeypatch.setattr("tools.mcp.manager.discover_mcp_tools", fake_discover)
    monkeypatch.setattr(
        gateway_run,
        "_multiplex_profile_homes",
        lambda _cfg: [("alpha", alpha), ("beta", beta)],
    )

    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True))
    try:
        tasks = start_gateway_mcp_discovery(runner)
        assert len(tasks) == 2
        await async_wait_until(alpha_started.is_set, timeout=3.0, what="alpha discovery to start")

        # Beta turn completes immediately even though alpha is still discovering.
        assert await asyncio.wait_for(await_profile_mcp_discovery(runner, beta, timeout=3.0), timeout=3.0) is True
        assert beta_done_flag["ready"] is True
        assert alpha_done_flag["ready"] is False

        # Alpha sync worker wait blocks until alpha finishes, then observes alpha tools ready.
        sync_result: dict[str, bool] = {}

        def _sync_waiter():
            sync_result["ok"] = wait_for_profile_mcp_discovery_sync(alpha, timeout=5.0)

        waiter_thread = threading.Thread(target=_sync_waiter, daemon=True)
        waiter_thread.start()
        async_waiter = asyncio.create_task(await_profile_mcp_discovery(runner, alpha, timeout=5.0))
        await asyncio.sleep(0)
        assert not async_waiter.done()

        alpha_release.set()
        assert await asyncio.wait_for(async_waiter, timeout=3.0) is True
        waiter_thread.join(timeout=3.0)
        assert sync_result.get("ok") is True
        assert alpha_done_flag["ready"] is True
    finally:
        alpha_release.set()
        await cancel_gateway_mcp_discovery(runner)


@pytest.mark.asyncio
async def test_cancel_gateway_mcp_discovery_cleans_pending_tasks_and_releases_sync_waiters(
    tmp_path, monkeypatch
):
    alpha = tmp_path / "alpha"
    alpha.mkdir()
    started = threading.Event()
    never_release = threading.Event()

    def slow_discover():
        started.set()
        never_release.wait(timeout=5.0)
        return []

    monkeypatch.setattr("tools.mcp.manager.discover_mcp_tools", slow_discover)
    monkeypatch.setattr(gateway_run, "_multiplex_profile_homes", lambda _cfg: [("alpha", alpha)])

    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True))
    try:
        start_gateway_mcp_discovery(runner)
        await async_wait_until(started.is_set, timeout=3.0, what="slow discovery to start")
        await cancel_gateway_mcp_discovery(runner, drain_timeout=0.5)
        assert runner._mcp_discovery_tasks == {}
        assert wait_for_profile_mcp_discovery_sync(alpha, timeout=0.5) is True
    finally:
        never_release.set()


# ── Speedup 3: parallel authority init + durable state_meta backfill gates ───────────────────────


@pytest.mark.asyncio
async def test_initialize_gateway_runtime_builds_secondaries_concurrently_and_parks_corrupt(
    tmp_path, monkeypatch
):
    launch = (tmp_path / "default").resolve()
    alpha = (tmp_path / "alpha").resolve()
    beta = (tmp_path / "beta").resolve()
    corrupt = (tmp_path / "corrupt").resolve()
    for p in (launch, alpha, beta, corrupt):
        p.mkdir()

    arrived: set[str] = set()
    both_entered = asyncio.Event()
    parked: list[tuple[str, Path, str]] = []

    async def fake_build(runner, name, home, *, register):
        if name == "corrupt":
            raise RuntimeError("corrupt state.db")
        if name in ("alpha", "beta"):
            arrived.add(name)
            if arrived == {"alpha", "beta"}:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=3.0)
        auth = SimpleNamespace(
            profile_id=str(home),
            epoch=1 if register else 2,
            retiring=False,
            store_reference=None,
        )
        runner.session_authorities.add(home, None, name=name)
        runner.session_authorities.replace(home, auth)
        return auth

    monkeypatch.setattr(
        run_runtime,
        "reserved_profile_homes",
        lambda _runner: [("default", launch), ("alpha", alpha), ("corrupt", corrupt), ("beta", beta)],
    )
    monkeypatch.setattr(run_runtime, "_build_profile_authority", fake_build)
    monkeypatch.setattr(
        run_runtime,
        "_park_reserved_profile",
        lambda runner, name, home, exc: parked.append((name, home, str(exc))),
    )
    monkeypatch.setattr(run_runtime, "_record_parked_profiles", lambda _p: None)
    monkeypatch.setattr(run_runtime, "release_unknown_turn_markers", lambda _r: None)
    monkeypatch.setattr("gateway.runtime_ownership.process_ownership.owns", lambda _home: True)

    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True))
    await asyncio.wait_for(run_runtime.initialize_gateway_runtime(runner), timeout=5.0)

    assert both_entered.is_set(), "secondary authorities must build concurrently"
    assert [entry["profile_id"] for entry in runner.session_runtime_descriptor["served_profiles"]] == [
        str(launch), str(alpha), str(beta),
    ]
    assert parked == [("corrupt", corrupt, "corrupt state.db")]


def test_backfill_once_with_meta_skips_repeat_table_scans(_isolate_hermes_home, monkeypatch):
    from hermes_constants import get_default_hermes_root

    store = storage_handle(get_default_hermes_root())
    seed_session(store, "legacy-owner-row", "cli")
    raw_holder(store)._execute_write(
        lambda conn: conn.execute("UPDATE sessions SET profile_name = NULL WHERE id = ?", ("legacy-owner-row",))
    )

    owner_calls = 0
    real_owner_backfill = store.sessions.backfill_session_owners

    def counted_owner_backfill(*, stamp=None):
        nonlocal owner_calls
        owner_calls += 1
        return real_owner_backfill(stamp=stamp)

    monkeypatch.setattr(store.sessions, "backfill_session_owners", counted_owner_backfill)

    assert backfill_legacy_session_owners(store) == 1
    assert owner_calls == 1
    assert store.state_meta.get("backfill_legacy_session_owners_v1") == "default"
    # Second boot skips the full table scan completely.
    assert backfill_legacy_session_owners(store) == 0
    assert owner_calls == 1

    lineage_calls = 0
    real_lineage_backfill = store.lineage.stamp_legacy_compression_chains

    def counted_lineage_backfill():
        nonlocal lineage_calls
        lineage_calls += 1
        return real_lineage_backfill()

    monkeypatch.setattr(store.lineage, "stamp_legacy_compression_chains", counted_lineage_backfill)

    assert backfill_compression_created_sources(store) == 0
    assert lineage_calls == 1
    assert store.state_meta.get("backfill_compression_created_sources_v1") == "1"
    # Second boot skips the full lineage scan completely.
    assert backfill_compression_created_sources(store) == 0
    assert lineage_calls == 1


# ── Speedup 4: parallel secondary off-loop prewarm ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_secondary_prewarm_runs_concurrently_across_profiles(tmp_path, monkeypatch):
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()

    barrier = threading.Barrier(2, timeout=3.0)

    def fake_hydrate(home):
        barrier.wait()

    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", fake_hydrate)
    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", lambda home, **kw: [])

    runner = SimpleNamespace(_sessions_only=False)
    prewarmed = await asyncio.wait_for(
        prewarm_secondary_profiles_io(
            runner,
            "default",
            [("default", tmp_path), ("alpha", alpha), ("beta", beta)],
            lambda h: f"sig:{h.name}",
        ),
        timeout=5.0,
    )
    runner._secondary_prewarm = prewarmed
    item_a = pop_secondary_prewarm(runner, "alpha", alpha)
    item_b = pop_secondary_prewarm(runner, "beta", beta)
    assert item_a is not None and item_a.hydrated and item_a.scan_signature == "sig:alpha"
    assert item_b is not None and item_b.hydrated and item_b.scan_signature == "sig:beta"


# ── Speedup 5: background channel dir, Discord-gated sleep, concurrent post-ready notices ────────


@pytest.mark.asyncio
async def test_channel_directory_build_runs_in_background_without_blocking(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_build(_adapters):
        started.set()
        await release.wait()
        return {"platforms": {"telegram": [{"id": "1"}]}}

    monkeypatch.setattr("gateway.channel_directory.build_channel_directory", slow_build)
    runner = SimpleNamespace(adapters={Platform.TELEGRAM: object()}, _background_tasks=set())

    task = schedule_channel_directory_build(runner)
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert not task.done()
    assert task in runner._background_tasks
    release.set()
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_discord", [False, True])
async def test_startup_sleep_gated_to_discord_only(monkeypatch, with_discord):
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        await real_sleep(0)

    async def noop(*_a, **_kw):
        return None

    monkeypatch.setattr("gateway.run_startup.asyncio.sleep", spy_sleep)
    monkeypatch.setattr(gateway_run, "_restart_notification_pending", lambda: False)
    monkeypatch.setattr(gateway_run, "_planned_restart_notification_pending", lambda: False)
    monkeypatch.setattr("gateway.shutdown_flush.recover_gateway_pending", lambda _r: 0)
    monkeypatch.setattr("gateway.run_runtime.recover_gateway_native_sessions", noop)
    monkeypatch.setattr("gateway.cron_store_notices.install_cron_store_notices", lambda *_a, **_kw: None)

    adapters = {Platform.DISCORD: object()} if with_discord else {Platform.TELEGRAM: object()}
    runner: Any = SimpleNamespace(
        adapters=adapters,
        _profile_adapters={},
        _start_post_connect_services=noop,
        _await_startup_boot_sends=noop,
        _schedule_resume_pending_sessions=lambda: None,
        _finish_startup_restore=noop,
        _send_session_db_warning_notifications=noop,
        _spawn_supervised=lambda *a, **k: None,
        _start_pending_background_processes=lambda: None,
    )

    await gateway_run.GatewayRunner._start_finish_wiring(runner, 1)
    if with_discord:
        assert 1.0 in sleeps
    else:
        assert 1.0 not in sleeps


@pytest.mark.asyncio
async def test_home_channel_notices_send_concurrently_and_post_ready_preserves_marker(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_startup_restore_drain_timeout_secs", lambda: 0)

    arrived: set[str] = set()
    both_sending = asyncio.Event()

    def make_concurrent_adapter(label: str):
        async def send(chat_id, content, reply_to=None, metadata=None):
            arrived.add(label)
            if arrived == {"tg", "sl"}:
                both_sending.set()
            await asyncio.wait_for(both_sending.wait(), timeout=3.0)
            return SendResult(success=True, message_id=f"msg-{label}")

        return SimpleNamespace(send_path_degraded=False, send=AsyncMock(side_effect=send))

    tg_adapter = make_concurrent_adapter("tg")
    sl_adapter = make_concurrent_adapter("sl")

    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(
                enabled=True,
                gateway_restart_notification=True,
                home_channel=HomeChannel(platform=Platform.TELEGRAM, chat_id="100", name="TG"),
            ),
            Platform.SLACK: PlatformConfig(
                enabled=True,
                gateway_restart_notification=True,
                home_channel=HomeChannel(platform=Platform.SLACK, chat_id="C200", name="SL"),
            ),
        },
        sessions_dir=tmp_path / "sessions",
    )
    runner.adapters = {Platform.TELEGRAM: tg_adapter, Platform.SLACK: sl_adapter}
    runner._profile_configs = {}
    runner._profile_adapters = {}
    runner._background_tasks = set()
    runner._planned_restart_notice_lock = None
    runner._defer_planned_restart_notice = True
    runner._claim_pending_obligations = AsyncMock(return_value=[])
    runner._redeliver_claimed_obligations = AsyncMock(return_value=0)
    runner._send_restart_notification = AsyncMock(return_value=None)

    marker = tmp_path / ".restart_pending.json"
    marker.write_text(json.dumps({}), encoding="utf-8")

    # During runner.start() boot sends, deferred planned-restart notices do NOT block or unlink marker.
    await runner._await_startup_boot_sends(planned_restart_notification_pending=True)
    assert marker.exists()
    assert tg_adapter.send.await_count == 0
    assert sl_adapter.send.await_count == 0

    # Immediately after ready is published, post-ready task sends both chats concurrently and unlinks marker.
    task = schedule_post_ready_planned_restart_notice(runner)
    assert task is not None
    await asyncio.wait_for(task, timeout=4.0)

    assert both_sending.is_set(), "home-channel notices must send concurrently"
    tg_adapter.send.assert_awaited_once()
    sl_adapter.send.assert_awaited_once()
    assert not marker.exists()
