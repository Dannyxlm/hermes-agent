"""Contract tests for monotonic systemd shutdown budget and post-await rescan guards."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import gateway.run as gw_mod
from gateway import run_shutdown
from gateway.config import Platform
from gateway.restart import (
    SYSTEMD_WATCHDOG_DUMP_MARGIN_S,
    effective_stop_drain_timeout,
    effective_stop_watchdog_delay,
    resolve_systemd_timeout_stop_sec,
    systemd_stop_timeout_s,
)
from gateway.run_adapters import GatewayAdapterLifecycleMixin
from gateway.run_profile_reconcile import GatewayProfileReconcileMixin
from gateway.shutdown_budget import (
    build_shutdown_budget,
    cron_drain_timeout_for_budget,
    record_signal_stop_entry,
)
from gateway.shutdown_watchdog import resolve_shutdown_watchdog_delay
from tests.gateway.test_shutdown_executor_quiesce import _FakeGateway


def test_systemd_signal_stop_clamps_watchdog_and_tail_strictly_inside_210s_while_sigusr1_keeps_configured(monkeypatch):
    """Signal-driven systemd stop with 180s configured drain + 120s cron drain derives ONE monotonic
    deadline strictly inside 210s (TimeoutStopSec); SIGUSR1 / non-signal stop keeps configured drain."""
    monkeypatch.setenv("INVOCATION_ID", "unit-invocation-210")

    # 1. Signal-driven systemd stop
    sig_runner = SimpleNamespace(
        _restart_drain_timeout=180.0,
        _cron_drain_timeout=120.0,
        _launchd_exit_timeout_s=None,
        _stop_requested_by_signal=False,
    )
    t0 = 1000.0
    record_signal_stop_entry(sig_runner, now=t0)
    assert sig_runner._stop_requested_by_signal is True
    assert systemd_stop_timeout_s(sig_runner) == float(resolve_systemd_timeout_stop_sec(180.0, 120.0)) == 210.0

    budget = build_shutdown_budget(
        sig_runner, resolve_watchdog_delay=resolve_shutdown_watchdog_delay, now=t0 + 2.0,
    )
    assert budget.started_at == t0
    assert budget.supervisor_kind == "systemd"
    assert budget.supervisor_limit == 210.0
    assert budget.watchdog_leash == 210.0 - SYSTEMD_WATCHDOG_DUMP_MARGIN_S == 205.0
    assert budget.watchdog_leash < 210.0 < resolve_shutdown_watchdog_delay(180.0)
    # Monotonic remaining time accounts for the 2s signal-entry lag.
    assert budget.remaining(now=t0 + 2.0) == pytest.approx(203.0)
    assert budget.drain_timeout(now=t0 + 2.0) == pytest.approx(178.0)

    # Cron drain budget never pushes past the 205s watchdog leash.
    assert cron_drain_timeout_for_budget(sig_runner, budget, now=t0 + 2.0) <= budget.watchdog_leash

    # Missed tail calc #1 (executor quiesce) and #2 (status flush) both respect the systemd deadline.
    assert budget.bounded(2.0, reserve_s=1.0, now=t0 + 204.5) == 0.0
    assert budget.flush_timeout(2.0, now=t0 + 204.2) == pytest.approx(0.8)
    assert budget.flush_timeout(2.0, now=t0 + 209.5) == 0.0

    # 2. In-band SIGUSR1 restart (_stop_requested_by_signal=False) keeps configured drain + leash untouched!
    usr1_runner = SimpleNamespace(
        _restart_drain_timeout=180.0,
        _cron_drain_timeout=120.0,
        _launchd_exit_timeout_s=None,
        _stop_requested_by_signal=False,
    )
    assert effective_stop_drain_timeout(usr1_runner) == 180.0
    assert effective_stop_watchdog_delay(usr1_runner, resolve_shutdown_watchdog_delay(180.0)) == 240.0
    usr1_budget = build_shutdown_budget(
        usr1_runner, resolve_watchdog_delay=resolve_shutdown_watchdog_delay, now=t0,
    )
    assert usr1_budget.supervisor_kind is None
    assert usr1_budget.watchdog_leash == 240.0
    assert usr1_budget.drain_timeout(now=t0) == 180.0


@pytest.mark.asyncio
async def test_systemd_stop_with_stuck_worker_slow_adapter_and_active_cron_fits_inside_210s_without_closing_db(
    monkeypatch,
):
    """End-to-end _stop_impl under systemd signal stop: arms watchdog < 210s, flows remaining budget
    to settle/quiesce/flush/adapter teardown, preserves pre-drain resume_pending, skips SQLite close
    while a live writer survives, and finishes cleanly with watchdog disarmed."""
    monkeypatch.setenv("INVOCATION_ID", "unit-invocation-e2e")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    events: list[str] = []
    gw: Any = cast(Any, _FakeGateway(events))
    gw._restart_drain_timeout = 180.0
    gw._cron_drain_timeout = 120.0
    gw._launchd_exit_timeout_s = None
    gw._running_agents = {"chat:stuck": SimpleNamespace(interrupt=lambda *_a, **_kw: events.append("interrupt"))}
    gw._active_cron_job_count = lambda: 1  # active cron job still running -> DB must stay open!

    # Record pre-drain resume_pending marking.
    marked: list[str] = []

    async def _fake_mark(self, label):
        marked.append(label)
        return list(self._running_agents.keys())

    monkeypatch.setattr(gw_mod.GatewayRunner, "_mark_running_sessions_resume_pending", _fake_mark)

    # Simulate drain timing out at +180s on a stuck worker without sleeping 180 real seconds.
    clock = [1000.0]
    monkeypatch.setattr("gateway.shutdown_budget.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(run_shutdown.time, "monotonic", lambda: clock[0])

    record_signal_stop_entry(gw, now=clock[0])

    armed_delays: list[float] = []
    disarmed = []

    def _fake_arm(delay, *, done_event, snapshot_fn, exit_code):
        armed_delays.append(delay)
        events.append(f"arm:{delay:.1f}")

    monkeypatch.setattr(run_shutdown, "arm_shutdown_watchdog", _fake_arm)

    async def _fake_drain(self, timeout, cron_timeout=None):
        events.append(f"drain:{timeout:.1f}:{cron_timeout:.1f}")
        clock[0] += timeout  # advance simulated clock by full drain timeout
        return dict(self._running_agents), True

    gw._drain_active_agents = lambda timeout, cron_timeout=None: _fake_drain(gw, timeout, cron_timeout)
    monkeypatch.setattr(gw_mod.GatewayRunner, "_post_interrupt_grace_timeout", lambda _self: 0.0)
    interrupted_reasons: list[str] = []

    def _fake_interrupt(reason: str) -> None:
        interrupted_reasons.append(reason)
        gw._running_agents.clear()  # active cron job still stays alive!

    gw._interrupt_running_agents = _fake_interrupt

    async def _fake_kill_subprocs(phase: str):
        clock[0] += 5.0 if phase == "post-interrupt" else 0.5
        return []

    async def _fake_notify_cron(_jobs):
        return None

    monkeypatch.setattr(
        gw_mod.GatewayRunner,
        "_stop_kill_tool_subprocesses_off_loop",
        staticmethod(_fake_kill_subprocs),
    )
    gw._notify_interrupted_cron_jobs = _fake_notify_cron
    gw._increment_restart_failure_counts = lambda _keys: None

    settle_budgets: list[float] = []

    async def _fake_settle(_runner, budget=None, reason=None):
        assert budget is not None
        settle_budgets.append(float(budget))
        clock[0] += 5.0  # settle takes 5s (190s elapsed, 15s left)

    import gateway.run_runtime as rr_mod

    monkeypatch.setattr(rr_mod, "settle_gateway_runtime", _fake_settle)

    # Slow adapter that records the bounded timeout it receives under the active shutdown budget.
    adapter_timeouts: list[float] = []

    class _SlowAdapter:
        async def cancel_background_tasks(self):
            return None

        async def disconnect(self):
            return None

    gw.adapters = {Platform.TELEGRAM: _SlowAdapter()}
    gw._adapter_disconnect_timeout_secs = lambda: 30.0

    async def _record_adapter_teardown(self, adapter, platform, *, profile=None):
        timeout = self._adapter_disconnect_timeout_secs()
        budget = getattr(self, "_active_shutdown_budget", None)
        if budget is not None and budget.supervisor_limit is not None:
            timeout = budget.bounded(timeout, reserve_s=3.0)
        adapter_timeouts.append(timeout)
        clock[0] += 12.0  # slow adapter consumes 12s (202s elapsed; +0.5s final kill -> 2.5s left)

    gw._bounded_adapter_teardown = lambda adapter, platform, *, profile=None: _record_adapter_teardown(gw, adapter, platform, profile=profile)

    quiesce_budgets: list[float] = []

    def _fake_shutdown_executor(self, *, drain_timeout=0.0):
        quiesce_budgets.append(float(drain_timeout))
        clock[0] += min(drain_timeout, 1.0)  # 203.5s elapsed, 1.5s left
        return 0  # executor clean; active cron job still prevents DB close

    monkeypatch.setattr(gw_mod.GatewayRunner, "_shutdown_executor", _fake_shutdown_executor)

    flush_timeouts: list[float] = []

    async def _fake_flush(timeout=2.0):
        flush_timeouts.append(float(timeout))
        return True

    import gateway.status as status_mod

    monkeypatch.setattr(status_mod, "flush_runtime_status_async", _fake_flush)
    monkeypatch.setattr(gw_mod, "_shutdown_gateway_health_export", lambda _self: disarmed.append(True))

    await gw_mod.GatewayRunner.stop(gw)

    # Watchdog armed strictly inside 210s systemd limit!
    assert len(armed_delays) == 1
    assert armed_delays[0] == pytest.approx(205.0)
    assert armed_delays[0] < 210.0

    # Pre-drain resume_pending ran before drain AND post-timeout mark ran before interrupt.
    assert "pre-drain mark_resume_pending" in marked
    assert "mark_resume_pending" in marked
    assert len(interrupted_reasons) == 1

    # Settle, slow adapter teardown, executor quiesce, and flush all received strictly clamped monotonic budgets.
    assert settle_budgets == [pytest.approx(20.0)]  # 205 - 185 = 20s
    assert adapter_timeouts == [pytest.approx(12.0)]  # 205 - 190 - 3 = 12s (clamped from 30s!)
    assert quiesce_budgets == [pytest.approx(1.5)]  # 205 - 202.5 - 1.0 = 1.5s (clamped from 2s!)
    assert flush_timeouts == [pytest.approx(1.5)]  # 205 - 203.5 = 1.5s (clamped from 2s on systemd too!)

    # Total elapsed finished strictly inside 205s watchdog and 210s systemd TimeoutStopSec.
    total_elapsed = clock[0] - 1000.0
    assert total_elapsed < armed_delays[0]
    assert armed_delays[0] < 210.0
    assert gw._shutdown_watchdog_done.is_set()
    assert disarmed == [True]
    # Live cron writer survived -> SQLite close/checkpoint MUST be skipped!
    assert "close:session_db" not in events


@pytest.mark.asyncio
async def test_profile_rescan_aborts_quietly_after_await_when_shutdown_begins_without_touching_executor(tmp_path):
    """A profile rescan resuming after an await once shutdown starts must abort quietly without
    accessing the executor or connecting adapters."""
    executor_touched = []

    class _Runner(GatewayProfileReconcileMixin, GatewayAdapterLifecycleMixin):
        pass

    runner: Any = cast(Any, object.__new__(_Runner))
    runner._stop_task = None
    runner._restart_requested = False
    runner._draining = False
    runner._stop_requested_by_signal = False
    runner._planned_takeover_shutdown = False
    runner._shutdown_event = asyncio.Event()
    runner._profile_adapters = {}
    runner._profile_configs = {}
    runner._multiplex_on = lambda: True

    async def _forbidden_executor(*_a, **_kw):
        executor_touched.append(True)
        raise AssertionError("executor must not be accessed after shutdown starts")

    runner._run_in_executor_with_context = _forbidden_executor

    # 1. _prepare_one_profile_adapters: shutdown flips during _load_secondary_profile_config await.
    async def _load_cfg(_name, _home):
        runner._draining = True  # shutdown started mid-await!
        return SimpleNamespace(platforms={Platform.TELEGRAM: SimpleNamespace(enabled=True)})

    runner._load_secondary_profile_config = _load_cfg
    connected = await runner._start_one_profile_adapters("beta", tmp_path / "beta", {})
    assert connected == 0
    assert executor_touched == []

    # 2. _create_adapter_off_loop_deps: already draining before await -> never touches executor.
    assert await runner._create_adapter_off_loop_deps(Platform.TELEGRAM, SimpleNamespace(enabled=True)) is None
    assert executor_touched == []
