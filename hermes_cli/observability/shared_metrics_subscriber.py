"""Relay subscriber for the persisted Hermes shared-metrics slice."""

from __future__ import annotations

import contextlib
import logging
import platform
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.relay_runtime import RUNTIME_INSTANCE_KEY
from hermes_constants import get_hermes_home

from . import shared_metrics_engagement as engagement
from . import shared_metrics_signals as signals
from . import shared_metrics as _shared_metrics
from .shared_metrics import SharedMetricsStore, _compact_json
from .shared_metrics_fields import milestones_for
from .shared_metrics_install import client_os_name, detect_client_install_method
from .shared_metrics_contract import (
    CLIENT_ACTIVE_METRIC,
    COMMIT_TICKET_KEY,
    CONFIG_OFF_DEFAULT_METRIC,
    FEATURE_DISABLED_METRIC,
    FEATURE_USED_MARK,
    INSTALL_SNAPSHOT_METRIC,
    MODEL_ROUTE_METRIC,
    SESSION_METRIC,
    TASK_FINISHED_METRIC,
    TOOL_CALL_METRIC,
    TOOL_LATENCY_METRIC,
    TOOL_USAGE_METRIC,
    client_active_counter,
    client_resource,
    decision_counter,
    install_snapshot_counter,
    model_call_dimensions,
    model_token_counters,
    skill_counter,
    task_counter,
    task_duration_counter,
    tool_approval_counter,
    tool_call_dimensions,
    tool_latency_dimensions,
    tool_usage_dimensions,
)

logger = logging.getLogger(__name__)

# Contract projections; each yields (metric_name, dimensions) or None. One tool end event feeds
# the category, per-tool and latency counters (one task end event the task and duration counters),
# so every match is recorded.
_COUNTERS = (
    client_active_counter,
    install_snapshot_counter,
    lambda event: _named(MODEL_ROUTE_METRIC, model_call_dimensions(event)),
    lambda event: _named(TOOL_CALL_METRIC, tool_call_dimensions(event)),
    lambda event: _named(TOOL_USAGE_METRIC, tool_usage_dimensions(event)),
    lambda event: _named(TOOL_LATENCY_METRIC, tool_latency_dimensions(event)),
    task_counter,
    task_duration_counter,
    tool_approval_counter,
    skill_counter,
    decision_counter,
    signals.feature_used_counter,
)


def _named(metric_name: str, dimensions: dict | None) -> tuple[str, dict] | None:
    return None if dimensions is None else (metric_name, dimensions)


@dataclass
class _Ticket:
    """Progress of one caller waiting on its own marks (``COMMIT_TICKET_KEY``)."""

    expected: int
    seen: int = 0
    saved: int = 0


class SharedMetricsSubscriber:
    """Persist validated Hermes counters from Relay lifecycle events."""

    def __init__(
        self,
        store: SharedMetricsStore,
        hermes_version: str,
        *,
        runtime_id: str | None = None,
    ) -> None:
        self.store = store
        self._client_resource = client_resource(
            hermes_version,
            os_name=client_os_name(),
            architecture=platform.machine(),
            install_method=detect_client_install_method(),
        )
        self._runtime_id = runtime_id
        self._active = True
        self._lock = threading.RLock()
        self._settled = threading.Condition(self._lock)
        self._milestones_done: set[str] = set(store.recorded_milestones())
        self._features_done: set[str] = set(store.recorded_features())
        self._tickets: dict[str, _Ticket] = {}
        # Events arrive on the Relay thread, which carries no profile binding.
        self._hermes_home = get_hermes_home()
        self._counter_buffer: dict[tuple[str, str, str, str, str, str, str], int] = {}
        self._engagement: list[tuple[int, str | None, tuple[str, str] | None]] = []
        self._flush_lock = threading.RLock()
        self._buffer_lock = threading.Lock()
        self._flush_timer: threading.Timer | None = None
        store.register_flush_hook(self.flush)

    _COUNTER_FLUSH_INTERVAL_S = 5.0
    _COUNTER_BUFFER_MAX_ENTRIES = 256
    _BOUNDARY_METRICS = frozenset({TASK_FINISHED_METRIC, SESSION_METRIC})

    def _arm_flush_timer_locked(self) -> None:
        if self._flush_timer is None and self._active and (self._counter_buffer or self._engagement):
            timer = threading.Timer(self._COUNTER_FLUSH_INTERVAL_S, self._background_flush)
            timer.daemon = True
            self._flush_timer = timer
            timer.start()

    def _background_flush(self) -> None:
        with self._buffer_lock:
            self._flush_timer = None
        try:
            self.flush()
        except Exception:
            logger.debug("Background shared-metrics subscriber flush failed", exc_info=True)

    def flush(self, *, raise_on_error: bool = False) -> None:
        """Serialize timer, boundary, ticket and store flushes in observation order."""
        with self._flush_lock:
            self._flush_buffers(raise_on_error)

    def _flush_buffers(self, raise_on_error: bool) -> None:
        with self._buffer_lock:
            timer = self._flush_timer
            self._flush_timer = None
            batch, self._counter_buffer = self._counter_buffer, {}
            interactions, self._engagement = self._engagement, []
        if timer is not None:
            timer.cancel()
        if interactions:
            try:
                self._flush_engagement(interactions)
            except Exception:  # health: allow BLE001 -- an optional rollup cannot strand the counter batch
                logger.warning("Unable to update the Hermes engagement rollup", exc_info=True)
        if not batch:
            return
        rows = [(*key, total) for key, total in batch.items()]
        try:
            self.store.record_counters_batch(rows, raise_on_error=raise_on_error)
        except Exception:
            if not raise_on_error:
                with self._buffer_lock:
                    for key, total in batch.items():
                        self._counter_buffer[key] = self._counter_buffer.get(key, 0) + total
                    self._arm_flush_timer_locked()
            raise

    def deactivate(self) -> None:
        """Stop accepting events before telemetry is disabled or torn down."""
        with self._buffer_lock:
            timer = self._flush_timer
            self._flush_timer = None
        if timer is not None:
            timer.cancel()
        with self._settled:
            self._active = False
            self._settled.notify_all()  # a ticket waiter must not outlive collection

    @staticmethod
    def _classify(event: Any) -> list[tuple[str, dict, int]]:
        """Return every ``(metric_name, dimensions, amount)`` the event satisfies."""
        counted = [(*m, 1) for m in (project(event) for project in _COUNTERS) if m is not None]
        return counted + model_token_counters(event)

    def _record_milestones(self, metric_name: str, dimensions: dict) -> None:
        """Latch every install milestone this counter reaches (each once per install, ever)."""
        reached = [m for m in milestones_for(metric_name, dimensions) if m not in self._milestones_done]
        if not reached:
            return
        from .shared_metrics_snapshot import install_age_bucket

        age = install_age_bucket(self._hermes_home)
        for milestone in reached:
            self.store.record_milestone(milestone, age, self._client_resource)
            self._milestones_done.add(milestone)

    def _record_engagement(self, event: Any, classified: list[tuple[str, dict, int]]) -> None:
        """Fold a turn start/end or an attended turn's model into the local daily engagement rollup."""
        surface, route = engagement.interaction_surface(classified), engagement.turn_route(event)
        if surface is None and route is None:
            return
        with self._lock:
            if not self._active:
                return
            with self._buffer_lock:
                self._engagement.append((engagement._now_ms(), surface, route))
                full = len(self._engagement) >= self._COUNTER_BUFFER_MAX_ENTRIES
                if not full:
                    self._arm_flush_timer_locked()
            if full:
                self.flush()

    def _flush_engagement(self, interactions) -> None:
        """Fold all observations in one store transaction, retaining event times
        for the active-minute cap and checking root consent separately."""
        from .shared_metrics_busy import day_peak

        home = Path(self.store.database_path).parent.parent.parent
        root = engagement._root_home(home)
        owner = root == home
        profile = engagement._profile_hash(home)
        resource = self._client_resource

        def update(state):
            rows = []
            peaks = {}

            def peak(day):
                if day not in peaks:
                    peaks[day] = day_peak(home, day)
                return peaks[day]

            for stamp, surface, route in interactions:
                state, closed = engagement.apply(
                    state, now_ms=stamp, resource=resource, surface=surface, route=route,
                    profile=profile if owner and surface else None, owner=owner, busy_peak=peak)
                rows.extend(closed)
            return state, rows

        self.store.update_rollup_state(engagement.STATE_KEY, update)
        if not owner:
            days = {engagement._utc_day(t): t for t, surface, _ in interactions if surface}
            if days and engagement._collects(root):
                for stamp in days.values():
                    engagement._root_store(root).update_rollup_state(
                        engagement.STATE_KEY, lambda state, t=stamp: engagement.apply(
                            state, now_ms=t, resource=resource, profile=profile, owner=True))

    def _persist(self, metric_name: str, dimensions: dict, amount: int) -> None:
        store, resource = self.store, self._client_resource
        special = {
            FEATURE_USED_MARK: lambda: None,  # a first-use fact, not a counter row
            FEATURE_DISABLED_METRIC: lambda: store.record_counter_once_per_day(metric_name, dimensions, resource),
            CONFIG_OFF_DEFAULT_METRIC: lambda: store.record_counter_once_per_day(metric_name, dimensions, resource),
            CLIENT_ACTIVE_METRIC: lambda: store.record_client_active(resource),
            INSTALL_SNAPSHOT_METRIC: lambda: store.record_install_snapshot(dimensions, resource),
        }.get(metric_name)
        if special is not None:
            special()
        else:
            store._validate_counter(metric_name, dimensions, resource)
            store._validate_counter_amount(metric_name, amount)
            period_start = _shared_metrics._utc_now().date().isoformat()
            key = (
                period_start,
                metric_name,
                resource["hermes_version"],
                resource["os_family"],
                resource["architecture"],
                resource["install_method"],
                _compact_json(dimensions),
            )
            should_flush = False
            with self._buffer_lock:
                self._counter_buffer[key] = self._counter_buffer.get(key, 0) + amount
                if len(self._counter_buffer) >= self._COUNTER_BUFFER_MAX_ENTRIES:
                    should_flush = True
                else:
                    self._arm_flush_timer_locked()
            if should_flush:
                self.flush()

    def _record_features(self, metric_name: str, dimensions: dict) -> None:
        """Latch each feature's first real use (once per install, with the owning profile's age)."""
        reached = [f for f in signals.features_for(metric_name, dimensions) if f not in self._features_done]
        if not reached:
            return
        age = signals.days_since_install_bucket(self._hermes_home)
        for feature in reached:
            try:
                self.store.record_feature_adoption(feature, age, self._client_resource)
            except Exception:  # the counter row is saved; a later use retries the latch
                logger.debug("Feature adoption not latched: %s", feature, exc_info=True)
                continue
            self._features_done.add(feature)

    @contextlib.contextmanager
    def awaiting(self, ticket: str, expected: int) -> Iterator[Callable[[float], int]]:
        """Track ``ticket`` while the caller emits its ``expected`` marks; yields ``wait(timeout)``,
        which returns how many of them settled without a store error. Waits on this caller's own events
        only: ``subscribers.flush()`` also waits for every managed tool/LLM call in ANY session."""
        with self._lock:
            self._tickets[ticket] = _Ticket(expected)
        try:
            yield lambda timeout: self._wait_saved(ticket, timeout)
        finally:
            with self._lock:
                self._tickets.pop(ticket, None)

    def _wait_saved(self, ticket: str, timeout: float) -> int:
        with self._settled:
            entry = self._tickets[ticket]
            self._settled.wait_for(lambda: entry.seen >= entry.expected or not self._active, timeout)
            # Expire under the same lock as __call__ so a late mark cannot persist after wait returns.
            self._tickets.pop(ticket, None)
            return entry.saved

    def __call__(self, event: Any) -> None:
        metadata = getattr(event, "metadata", None)
        if self._runtime_id is not None:
            if (
                not isinstance(metadata, dict)
                or metadata.get(RUNTIME_INSTANCE_KEY) != self._runtime_id
            ):
                return
        ticket = metadata.get(COMMIT_TICKET_KEY) if isinstance(metadata, dict) else None
        if not ticket:
            self._record(event)
            return
        with self._settled:
            entry = self._tickets.get(ticket)
            if entry is None:  # waiter timed out or aborted; drop so a caller retry never double-counts
                return
            saved = False
            try:
                # Drain prior non-ticketed counters via the defer-on-busy path first so a busy
                # raising flush below only rejects this ticket's rows, never unrelated counters.
                self.flush()
                saved = self._record(event, flush_boundary=False)
                if saved:
                    self.flush(raise_on_error=True)
            except Exception:
                saved = False
                logger.warning("Unable to flush shared metric for ticket %s", ticket, exc_info=True)
            finally:
                # Counted however it ended, so a store error wakes its waiter now, not at the timeout.
                entry.seen += 1
                entry.saved += saved and self._active
                if entry.seen >= entry.expected:
                    self._settled.notify_all()

    def _record(self, event: Any, *, flush_boundary: bool = True) -> bool:
        """Persist every counter ``event`` satisfies; False on a store error or after deactivation."""
        saved = True  # a row the contract rejects is settled too: no retry can change that
        classified = self._classify(event)
        self._record_engagement(event, classified)
        boundary = False
        for metric_name, dimensions, amount in classified:
            if metric_name in self._BOUNDARY_METRICS:
                boundary = True
            with self._lock:
                if not self._active:
                    return False
                try:
                    self._persist(metric_name, dimensions, amount)
                    self._record_milestones(metric_name, dimensions)
                    self._record_features(metric_name, dimensions)
                except Exception:
                    saved = False
                    logger.warning(
                        "Unable to persist the Hermes shared metric: %s", metric_name, exc_info=True
                    )
        if saved and boundary and flush_boundary:
            try:
                self.flush()
            except Exception:
                saved = False
                logger.warning("Unable to flush batched shared-metrics counters", exc_info=True)
        return saved
