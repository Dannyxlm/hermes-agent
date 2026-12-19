"""Monotonic supervisor shutdown budget threaded through every gateway teardown phase.

Signal-driven stops under systemd or launchd race a hard supervisor SIGKILL deadline
(``TimeoutStopSec`` or live ``ExitTimeOut``). Computing ONE monotonic deadline at signal entry
and flowing ``remaining()`` / ``bounded()`` through drain, settle, interrupt grace, adapter
teardown, executor quiesce, and terminal status flush ensures graceful teardown and the thread
watchdog both finish strictly before SIGKILL without closing SQLite under live writers.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any, Callable, Optional, cast

from gateway.restart import (
    DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT,
    DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT,
    SYSTEMD_STOP_CLEANUP_RESERVE_S,
    SYSTEMD_WATCHDOG_DUMP_MARGIN_S,
    effective_stop_drain_timeout,
    effective_stop_watchdog_delay,
    resolve_cron_drain_budget,
    systemd_stop_timeout_s,
)


@dataclasses.dataclass(frozen=True)
class ShutdownBudget:
    """Single monotonic deadline for one ``stop()`` invocation."""

    started_at: float
    configured_drain: float
    effective_drain: float
    watchdog_leash: float
    supervisor_kind: Optional[str] = None
    supervisor_limit: Optional[float] = None

    @property
    def deadline(self) -> float:
        return self.started_at + self.watchdog_leash

    @property
    def supervisor_deadline(self) -> Optional[float]:
        return None if self.supervisor_limit is None else self.started_at + self.supervisor_limit

    def elapsed(self, *, now: Optional[float] = None) -> float:
        return max(0.0, (time.monotonic() if now is None else float(now)) - self.started_at)

    def remaining(self, reserve_s: float = 0.0, *, now: Optional[float] = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        return max(0.0, self.deadline - ts - max(0.0, reserve_s))

    def bounded(self, cap_s: float, *, reserve_s: float = 0.0, now: Optional[float] = None) -> float:
        return max(0.0, min(max(0.0, float(cap_s)), self.remaining(reserve_s=reserve_s, now=now)))

    def drain_timeout(self, *, now: Optional[float] = None) -> float:
        """Chat drain budget remaining after signal-entry lag."""
        if self.supervisor_kind == "systemd":
            # Reserve post-drain teardown headroom inside the watchdog leash.
            reserve = max(0.0, SYSTEMD_STOP_CLEANUP_RESERVE_S - SYSTEMD_WATCHDOG_DUMP_MARGIN_S)
            return self.bounded(self.effective_drain, reserve_s=reserve, now=now)
        if self.supervisor_kind == "launchd":
            return self.bounded(self.effective_drain, reserve_s=8.0, now=now)
        return self.effective_drain

    def flush_timeout(self, default_s: float = 2.0, *, now: Optional[float] = None) -> float:
        """Terminal status flush bound: never outlive either launchd or systemd signal budget."""
        if self.supervisor_deadline is None:
            return default_s
        ts = time.monotonic() if now is None else float(now)
        return max(0.0, min(default_s, self.supervisor_deadline - ts, self.deadline - ts))


def record_signal_stop_entry(runner: object, *, now: Optional[float] = None) -> float:
    """Stamp monotonic signal-entry time once on signal-driven stops (never SIGUSR1/takeover)."""
    ts = time.monotonic() if now is None else float(now)
    target = cast(Any, runner)
    target._stop_requested_by_signal = True
    existing = getattr(runner, "_stop_signal_monotonic", None)
    if not isinstance(existing, (int, float)):
        target._stop_signal_monotonic = ts
        return ts
    return float(existing)


def build_shutdown_budget(
    runner: object,
    *,
    resolve_watchdog_delay: Callable[[float], float],
    now: Optional[float] = None,
) -> ShutdownBudget:
    """Compute ONE monotonic shutdown budget from signal entry (or ``stop()`` entry)."""
    ts = time.monotonic() if now is None else float(now)
    signal_stop = bool(getattr(runner, "_stop_requested_by_signal", False))
    signal_ts = getattr(runner, "_stop_signal_monotonic", None) if signal_stop else None
    started_at = float(signal_ts) if isinstance(signal_ts, (int, float)) else ts

    configured = float(getattr(runner, "_restart_drain_timeout", DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT) or 0.0)
    effective_drain = float(effective_stop_drain_timeout(runner))
    watchdog_leash = float(effective_stop_watchdog_delay(runner, resolve_watchdog_delay(effective_drain)))

    supervisor_kind: Optional[str] = None
    supervisor_limit: Optional[float] = None
    if signal_stop:
        launchd_limit = getattr(runner, "_launchd_exit_timeout_s", None)
        systemd_limit = systemd_stop_timeout_s(runner)
        candidates: list[tuple[float, str]] = []
        if isinstance(launchd_limit, (int, float)) and not isinstance(launchd_limit, bool) and launchd_limit > 0:
            candidates.append((float(launchd_limit), "launchd"))
        if systemd_limit is not None and systemd_limit > 0:
            candidates.append((float(systemd_limit), "systemd"))
        if candidates:
            supervisor_limit, supervisor_kind = min(candidates, key=lambda item: item[0])

    return ShutdownBudget(
        started_at=started_at,
        configured_drain=configured,
        effective_drain=effective_drain,
        watchdog_leash=watchdog_leash,
        supervisor_kind=supervisor_kind,
        supervisor_limit=supervisor_limit,
    )


def fallback_shutdown_budget(
    runner: object,
    *,
    resolve_watchdog_delay: Callable[[float], float],
    now: Optional[float] = None,
) -> ShutdownBudget:
    """Supervisor-less monotonic budget used if full budget computation raises unexpectedly."""
    ts = time.monotonic() if now is None else float(now)
    raw = getattr(runner, "_restart_drain_timeout", DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)
    try:
        configured = max(float(raw), 0.0) if raw is not None else float(DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)
    except (TypeError, ValueError):
        configured = float(DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)
    return ShutdownBudget(
        started_at=ts,
        configured_drain=configured,
        effective_drain=configured,
        watchdog_leash=float(resolve_watchdog_delay(configured)),
    )


def cron_drain_timeout_for_budget(
    runner: object, budget: ShutdownBudget, *, drain_timeout: Optional[float] = None, now: Optional[float] = None,
) -> float:
    """Compute cron/API drain ceiling inside the monotonic watchdog leash."""
    cron_cfg = getattr(runner, "_cron_drain_timeout", DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT)
    base_drain = budget.effective_drain if drain_timeout is None else float(drain_timeout)
    return resolve_cron_drain_budget(
        base_drain, cron_cfg, watchdog_delay=budget.watchdog_leash, elapsed=budget.elapsed(now=now),
    )


def drain_cap_warning(budget: ShutdownBudget) -> Optional[tuple[str, tuple[object, ...]]]:
    """Return ``(fmt, args)`` when signal supervision capped the configured drain, else None."""
    if budget.effective_drain >= budget.configured_drain or budget.supervisor_limit is None:
        return None
    label = budget.supervisor_kind or "supervisor"
    return (
        "Shutdown drain capped to %.0fs (configured %.0fs) to fit the live %s stop timeout of %.0fs — "
        "%s SIGKILLs past it",
        (budget.effective_drain, budget.configured_drain, label, budget.supervisor_limit, label),
    )
