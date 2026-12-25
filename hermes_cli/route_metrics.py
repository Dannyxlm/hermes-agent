"""Bounded, process-local latency/size histograms; never retain request content.

Labels are selected at the transport boundary from the matched server route or
method registry. The GUI logger receives only interval aggregates, not samples.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import deque
from contextlib import contextmanager
from collections.abc import Callable, Sequence
from contextvars import ContextVar
import asyncio
import functools
import gc
import inspect
import json
import logging
import math
import os
import re
import sys
import threading
import time

from hermes_cli.mem_trim import MAX_REFREEZES_BEFORE_THAW, collecting_on_this_thread, refreeze_status

_LOG = logging.getLogger("hermes_cli.web_server.route_metrics")
# Leading product token only; whatever follows the first space is never read.
_LEADING_CLIENT = re.compile(r"(HermesMobile|HermesLiveActivityWidget|HermesDesktop)/([0-9]{1,12})(?: |\Z)", re.ASCII)
_LEADING_NAMES = {"HermesMobile": "phone", "HermesLiveActivityWidget": "widget", "HermesDesktop": "desktop"}
# Hermes Desktop is Electron with Chromium's UA plus a ``Hermes/x.y.z`` product token.
_DESKTOP_PRODUCT = re.compile(r"Hermes/([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})", re.ASCII)
_MAX_USER_AGENT = 256
_MAX_UA_TOKENS = 24
_DURATION_MS = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000)
_BYTES = (0, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216)
_OTHER = ("other", "other", "unknown", "unknown", "other")


def client_label(headers) -> tuple[str, str]:
    """``(client, build)`` with client in phone/widget/desktop/unknown.

    Reads a bounded user agent: the leading product token for the phone and its
    widget, or Electron's space-separated tokens for Desktop. Free text never
    becomes a label; anything else is ``unknown``.
    """
    for key, value in headers:
        if key.lower() == b"user-agent":
            if len(value) <= _MAX_USER_AGENT and value.isascii():
                agent = value.decode("ascii")
                match = _LEADING_CLIENT.match(agent)
                if match:
                    return _LEADING_NAMES[match[1]], match[2]
                tokens = agent.split(" ")
                if len(tokens) <= _MAX_UA_TOKENS and any(t.startswith("Electron/") for t in tokens):
                    for token in tokens:
                        desktop = _DESKTOP_PRODUCT.fullmatch(token)
                        if desktop:
                            return "desktop", desktop[1]
            break
    return ("unknown", "unknown")


def _percentile(histogram, bounds, count, fraction):
    rank = math.ceil(count * fraction)
    total = 0
    for index, frequency in enumerate(histogram):
        total += frequency
        if total >= rank:
            # Fixed upper bounds, with an explicit overflow marker (not a fake bound).
            return bounds[index] if index < len(bounds) else "overflow"


# Fixed names only. Durations sharing one response are summed before aggregation.
_SUBMIT_STAGES = frozenset({
    "slot", "rebind", "rebind_lock", "busy_check", "busy_lock", "admission_wait", "admission", "persist",
    "isolated_dispatch", "inline_start", "invalidate", "authority_lock", "authority_write",
    "compaction_lock", "compaction_join",
})
_INFO_STAGES = frozenset({"lock_wait", "projects_db", "mcp", "ledger", "owner_receipt", "queue_receipts"})
_RPC_STAGES = {"prompt.submit": _SUBMIT_STAGES, "session.info": _INFO_STAGES}


class RouteMetrics:
    """One cheap lock per update; bounded storage, fixed histogram buckets."""

    def __init__(self, max_labels=256, *, role: str | None = None):
        self.max_labels = max_labels
        self._role = role
        self._lock = threading.Lock()
        self._rows = {}

    def record(self, label, duration_ms, output_bytes, *, queue_ms=None, handler_ms=None, submit_ms=None, info_ms=None):
        with self._lock:
            # Reserve the last slot for overflow, so the cap includes `other`.
            if label not in self._rows and len(self._rows) >= self.max_labels - 1:
                label = _OTHER
            row = self._rows.get(label)
            if row is None:
                row = [
                    0, 0,
                    [0] * (len(_DURATION_MS) + 1),
                    [0] * (len(_BYTES) + 1),
                    0, [0] * (len(_DURATION_MS) + 1),
                    0, [0] * (len(_DURATION_MS) + 1),
                    {},
                ]
                self._rows[label] = row
            row[0] += 1
            row[1] += output_bytes
            row[2][bisect_left(_DURATION_MS, duration_ms)] += 1
            row[3][bisect_left(_BYTES, output_bytes)] += 1
            if queue_ms is not None:
                row[4] += 1
                row[5][bisect_left(_DURATION_MS, max(0.0, queue_ms))] += 1
            if handler_ms is not None:
                row[6] += 1
                row[7][bisect_left(_DURATION_MS, max(0.0, handler_ms))] += 1

            stages = submit_ms if label[1] == "prompt.submit" else info_ms
            if stages and label[0] == "rpc" and label[1] in _RPC_STAGES:
                for name, elapsed in stages.items():
                    if name not in _RPC_STAGES[label[1]]:
                        continue
                    if name not in row[8]:
                        row[8][name] = [0] * (len(_DURATION_MS) + 1)
                    row[8][name][bisect_left(_DURATION_MS, elapsed)] += 1

    def emit_summary(self):
        with self._lock:
            rows, self._rows = self._rows, {}
        if not rows:
            return
        summary = []
        for label, (count, byte_total, durations, sizes, q_count, q_hist, h_count, h_hist, stages) in sorted(rows.items()):
            entry = {"label": label, "count": count, "bytes_total": byte_total,
                     "p50_ms": _percentile(durations, _DURATION_MS, count, .50),
                     "p95_ms": _percentile(durations, _DURATION_MS, count, .95),
                     "p99_ms": _percentile(durations, _DURATION_MS, count, .99),
                     "p50_bytes": _percentile(sizes, _BYTES, count, .50),
                     "p95_bytes": _percentile(sizes, _BYTES, count, .95)}
            if self._role is not None:
                entry["role"] = self._role
            if q_count:
                entry["queue_p50_ms"] = _percentile(q_hist, _DURATION_MS, q_count, .50)
                entry["queue_p95_ms"] = _percentile(q_hist, _DURATION_MS, q_count, .95)
                entry["queue_p99_ms"] = _percentile(q_hist, _DURATION_MS, q_count, .99)
            if h_count:
                entry["handler_p50_ms"] = _percentile(h_hist, _DURATION_MS, h_count, .50)
                entry["handler_p95_ms"] = _percentile(h_hist, _DURATION_MS, h_count, .95)
                entry["handler_p99_ms"] = _percentile(h_hist, _DURATION_MS, h_count, .99)
            if stages:
                field = "submit_stages" if label[1] == "prompt.submit" else "info_stages"
                entry[field] = {
                    name: {"count": sum(hist),
                           "over_500_ms": sum(hist[_DURATION_MS.index(500) + 1:]),
                           "p50_ms": _percentile(hist, _DURATION_MS, sum(hist), .50),
                           "p95_ms": _percentile(hist, _DURATION_MS, sum(hist), .95)}
                    for name, hist in sorted(stages.items())
                }
            summary.append(entry)
        _LOG.info("route_metrics %s", json.dumps(summary, separators=(",", ":")))


METRICS = RouteMetrics()
# Scope key a middleware sets to the fixed path template of an endpoint it serves itself.
MIDDLEWARE_ROUTE_KEY = "hermes.route_metrics.template"
_SUMMARY_INTERVAL_S = 60.0
SLOW_PHONE_RPC_MS = 500.0
EVENT_LOOP_LAG_INTERVAL_S = 0.5
EVENT_LOOP_LAG_WARN_S = 0.75
EVENT_LOOP_STALL_WARN_S = 5.0
EVENT_LOOP_LAG_LOG_WINDOW_S = 10.0
EVENT_LOOP_LAG_WATCHDOG_INTERVAL_S = 0.1
EVENT_LOOP_LAG_WATCHDOG_WARN_S = 0.25
EVENT_LOOP_LAG_STACK_COOLDOWN_S = 300.0
GC_PAUSE_LOG_S = 0.05
# Turns that overlap for an hour leave no quiet moment to refreeze in, while every full collection gets longer. After
# one this slow (or a second recorded one), and this long without a quiet moment, the refreeze goes ahead under them.
BUSY_REFREEZE_PAUSE_S = 0.20
BUSY_REFREEZE_WAIT_S = 15.0
THAW_CHECK_INTERVAL_S = 1.0  # the watchdog polls ten times a second; a due thaw needs no such hurry
_MAX_GC_PAUSES = 256  # at 50 ms or more each, about 13 s of solid collection between two drains
_STACK_SIGNATURE_FRAMES = 6
_MAX_STACK_SIGNATURES = 64
_RPC: ContextVar[_RPCObservation | None] = ContextVar("route_metrics_rpc", default=None)
_HTTP: ContextVar[_HTTPObservation | None] = ContextVar("route_metrics_http", default=None)
_CONNECTION: ContextVar[tuple[RouteMetrics, tuple[str, str]] | None] = ContextVar("route_metrics_connection", default=None)
_ENVELOPE_KEY = re.compile(r'\s*[,\{]\s*"(jsonrpc|id|method|result|error|server_ms)"\s*:\s*')
_DECODER = json.JSONDecoder()
# Matched phone-relevant REST routes that carry the content-free Server-Timing header.
_SERVER_TIMING_EXACT = frozenset({
    "/api/sessions",
    "/api/profiles",
    "/api/auth/ws-ticket",
    "/api/webapp/socket-ticket",
    "/api/dashboard/plugins",
})
_SERVER_TIMING_PREFIXES = (
    "/api/sessions/",
    "/api/profiles/",
    "/api/plugins/cloudseed_mobile/",
    "/api/mobile/",
    "/api/media/uploads/",
)


def _server_timing_in_scope(template: str | None) -> bool:
    if not isinstance(template, str) or not template:
        return False
    return template in _SERVER_TIMING_EXACT or template.startswith(_SERVER_TIMING_PREFIXES)


def format_server_timing(duration_ms: float) -> str:
    """Content-free W3C Server-Timing header value with finite nonnegative milliseconds."""
    ms = duration_ms if isinstance(duration_ms, (int, float)) and math.isfinite(duration_ms) and duration_ms >= 0.0 else 0.0
    return f"hermes;dur={ms:.2f}"


def _response_status(text):
    """Read only the server envelope, never deserialize the potentially huge result.

    serialize_frame preserves envelope insertion order: jsonrpc, id, result/error[, server_ms].
    Events/requests have method instead; their payloads are not scanned or counted.
    """
    offset = 0
    for _ in range(4):
        match = _ENVELOPE_KEY.match(text, offset)
        if not match:
            return None
        key = match[1]
        if key == "method":
            return None
        if key in ("result", "error"):
            return "success" if key == "result" else "error"
        _, offset = _DECODER.raw_decode(text, match.end())
    return None


class _RPCObservation:
    def __init__(self, metrics, method, client, *, arrived_at=None):
        self.metrics = metrics
        self.label = ("rpc", method, *client)
        self.started = arrived_at if arrived_at is not None else time.perf_counter()
        self.handler_started = None
        self.handler_finished = None
        self.finished = False
        self.stage_ms = {} if method in _RPC_STAGES else None

    def mark_handler_start(self):
        if self.handler_started is None:
            self.handler_started = time.perf_counter()

    def mark_handler_end(self):
        if self.handler_started is not None:
            self.handler_finished = time.perf_counter()

    def reset_handler_timing(self):
        if self.stage_ms is not None:
            self.stage_ms.clear()
        self.handler_started = None
        self.handler_finished = None

    def sent(self, text):
        if self.finished:
            return
        status = _response_status(text)
        if status is not None:
            self.finished = True
            now = time.perf_counter()
            total_ms = max(0.0, (now - self.started) * 1000.0)
            queue_ms = None
            handler_ms = None
            if self.handler_started is not None:
                queue_ms = max(0.0, (self.handler_started - self.started) * 1000.0)
                handler_ms = max(0.0, ((self.handler_finished if self.handler_finished is not None else now) - self.handler_started) * 1000.0)
            stage_key = "submit_ms" if self.label[1] == "prompt.submit" else "info_ms"
            self.metrics.record((*self.label, status),
                                total_ms,
                                len(text) if text.isascii() else len(text.encode("utf-8")),
                                queue_ms=queue_ms, handler_ms=handler_ms,
                                **({stage_key: self.stage_ms.copy()} if self.stage_ms else {}))
            if self.label[2] == "phone" and total_ms > SLOW_PHONE_RPC_MS:
                _LOG.warning(
                    "slow phone rpc method=%s status=%s total_ms=%.1f queue_ms=%s handler_ms=%s",
                    self.label[1],
                    status,
                    total_ms,
                    f"{queue_ms:.1f}" if queue_ms is not None else "unknown",
                    f"{handler_ms:.1f}" if handler_ms is not None else "unknown",
                )


def current_rpc_observation() -> _RPCObservation | None:
    return _RPC.get()


def rpc_current_start_time(*, fallback_now: bool = False) -> float | None:
    obs = _RPC.get()
    if obs is not None:
        return obs.started
    return time.perf_counter() if fallback_now else None


def rpc_elapsed_ms(started: float | None) -> float | None:
    if started is None:
        return None
    elapsed = (time.perf_counter() - started) * 1000.0
    if not math.isfinite(elapsed):
        return None
    return round(max(0.0, elapsed), 2)


def _rpc_mark(method, stage, start):
    """Start or end a synchronous span on this handler. The reply owns its timings."""
    obs = _RPC.get()
    if obs is None or obs.label[1] != method or obs.finished or obs.handler_finished is not None:
        return None
    now = time.perf_counter()
    if start is not None and obs.stage_ms is not None and stage in _RPC_STAGES[method]:
        obs.stage_ms[stage] = obs.stage_ms.get(stage, 0.0) + max(0.0, (now - start) * 1000)
    return now


def rpc_submit_mark(stage=None, start=None):
    return _rpc_mark("prompt.submit", stage, start)


def rpc_info_mark(stage=None, start=None):
    return _rpc_mark("session.info", stage, start)


@contextmanager
def rpc_submit_stage(stage):
    start = rpc_submit_mark()
    try:
        yield
    finally:
        rpc_submit_mark(stage, start)


@contextmanager
def rpc_info_stage(stage):
    start = rpc_info_mark()
    try:
        yield
    finally:
        rpc_info_mark(stage, start)


def rpc_arrival_time() -> float:
    return time.perf_counter()


@contextmanager
def rpc_handler_timing():
    obs = _RPC.get()
    if obs is None:
        yield
        return
    obs.mark_handler_start()
    try:
        yield
    finally:
        obs.mark_handler_end()


def rpc_handler_reset() -> None:
    obs = _RPC.get()
    if obs is not None:
        obs.reset_handler_timing()


@contextmanager
def rpc_dispatch_metrics(method, registered_methods, *, arrived_at=None):
    """Context propagates through to_thread and the existing pool's copy_context.

    No transport proxy or ID map: both would interfere with transport ownership.
    Only the selected server label survives into the asynchronous response hook.
    """
    connection = _CONNECTION.get()
    if connection is None:
        yield
        return
    metrics, client = connection
    label = method if isinstance(method, str) and method in registered_methods else "unknown_method"
    token = _RPC.set(_RPCObservation(metrics, label, client, arrived_at=arrived_at))
    try:
        yield
    finally:
        _RPC.reset(token)


class _HTTPObservation:
    __slots__ = ("handler_finished", "handler_started", "started")

    def __init__(self, started: float):
        self.started = started
        self.handler_started: float | None = None
        self.handler_finished: float | None = None

    def enter_handler(self) -> None:
        if self.handler_started is None:
            self.handler_started = time.perf_counter()

    def exit_handler(self) -> None:
        if self.handler_started is not None:
            self.handler_finished = time.perf_counter()


def _wrap_endpoint_call(call):
    if getattr(call, "_hermes_route_timed", False):
        return call
    if inspect.iscoroutinefunction(call):
        @functools.wraps(call)
        async def _timed_async(*args, **kwargs):
            obs = _HTTP.get()
            if obs is None:
                return await call(*args, **kwargs)
            obs.enter_handler()
            try:
                return await call(*args, **kwargs)
            finally:
                obs.exit_handler()
        _timed_async._hermes_route_timed = True
        return _timed_async

    @functools.wraps(call)
    def _timed_sync(*args, **kwargs):
        obs = _HTTP.get()
        if obs is None:
            return call(*args, **kwargs)
        obs.enter_handler()
        try:
            return call(*args, **kwargs)
        finally:
            obs.exit_handler()
    _timed_sync._hermes_route_timed = True
    return _timed_sync


def _instrument_route_list(routes) -> None:
    for route in routes:
        dependant = getattr(route, "dependant", None)
        call = getattr(dependant, "call", None)
        if callable(call) and not getattr(call, "_hermes_route_timed", False):
            dependant.call = _wrap_endpoint_call(call)
        sub_routes = getattr(route, "routes", None)
        if sub_routes:
            _instrument_route_list(sub_routes)


def _thread_frames(thread_id: int, *, max_frames: int = 24) -> list[tuple[str, int | None, str]]:
    """The innermost frames of *thread_id*, outermost first: content-free ``(file basename, line, function)``.

    Walks the frames itself: ``traceback`` would also stat and read their source files."""
    frame, frames = sys._current_frames().get(thread_id), []
    while frame is not None and len(frames) < max_frames:
        frames.append((os.path.basename(frame.f_code.co_filename), frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back
    return frames[::-1]


def _format_frames(frames: list[tuple[str, int | None, str]]) -> str:
    return " -> ".join(f"{name}:{line}({function})" for name, line, function in frames) or "unavailable"


class _StackCooldowns:
    """When each blocking stack was last logged, so one that repeats cannot hide a different one.

    A stack is known by its innermost frames without line numbers: the same call blocking on another line, or
    reached another way, is the same finding. A stall under a garbage collection counts separately, because its
    stack only shows where the loop happened to be.
    """

    def __init__(self, cooldown_s: float):
        self._cooldown_s = cooldown_s
        self._logged_at: dict[tuple, float] = {}  # oldest first

    def claim(self, frames: Sequence[tuple[str, int | None, str]], gc_overlap: bool, now: float) -> bool:
        """True when this stack is due for a log line, which starts its cooldown."""
        signature = (gc_overlap, *((name, function) for name, _line, function in frames[-_STACK_SIGNATURE_FRAMES:]))
        last = self._logged_at.get(signature)
        if last is not None and now - last < self._cooldown_s:
            return False
        self._logged_at.pop(signature, None)
        if len(self._logged_at) >= _MAX_STACK_SIGNATURES:
            del self._logged_at[next(iter(self._logged_at))]
        self._logged_at[signature] = now
        return True


class GCPauseMonitor:
    """Times garbage collections, to show whether they are the freezes the lag watchdog reports.

    ``_on_gc`` runs inside the collector with every other thread stopped: it reads a clock and keeps
    numbers, and never logs, locks, does I/O or collects. A normal thread logs them through ``log_pauses``.
    """

    def __init__(self):
        self._open: dict[int, float] = {}
        self._pauses = deque(maxlen=_MAX_GC_PAUSES)
        self._latest: tuple | None = None  # the newest entry of ``_pauses``, kept after it is logged
        self._after_full: Callable[[], bool] | None = None
        self._busy_hook: Callable[[], bool] | None = None
        self._thaw_hook: Callable[[], bool] | None = None
        self._thaw_checked_at = -math.inf
        self._forget_full_collections()
        self._installs = 0
        self._install_lock = threading.Lock()  # never taken by the callback

    def _on_gc(self, phase, info):
        generation = info["generation"]
        # (thread, generation) packed into one int: a tuple key would be a garbage-collected allocation.
        key = threading.get_ident() * 4 + generation
        if phase == "start":
            self._open[key] = time.monotonic()
            return
        started = self._open.pop(key, None)
        if started is None:  # installed while this collection was already running
            return
        stopped = time.monotonic()
        if stopped - started >= GC_PAUSE_LOG_S:
            pause = (started, stopped, generation, info["collected"], info["uncollectable"],
                     collecting_on_this_thread())
            self._latest = pause
            self._pauses.append(pause)

    def install(self):
        """Register once per process, however many lifespans ask; returns this caller's undo."""
        with self._install_lock:
            self._installs += 1
            if self._installs == 1:
                gc.callbacks.append(self._on_gc)
        installed = True

        def _remove() -> None:
            nonlocal installed
            with self._install_lock:
                if not installed:
                    return
                installed = False
                self._installs -= 1
                if self._installs == 0:
                    if self._on_gc in gc.callbacks:
                        gc.callbacks.remove(self._on_gc)
                    self._open.clear()

        return _remove

    def overlaps(self, since: float, until: float) -> bool:
        """Whether a recorded pause touches ``[since, until]`` (``time.monotonic()`` stamps).

        One still open counts: the collector lets other threads run around its Python callbacks and finalizers, so
        the watchdog often reports a stall just before the collection behind it has been recorded.
        """
        latest = self._latest
        if latest is not None and latest[0] <= until and latest[1] >= since:
            return True
        return any(until - started >= GC_PAUSE_LOG_S for started in list(self._open.values()))

    def _forget_full_collections(self) -> None:
        self._after_full_due = False
        self._after_full_since = 0.0  # end of the first slow full collection still waiting for a refreeze
        self._after_full_max_pause_s = 0.0
        self._after_full_missed_count = 0
        self._busy_checked_at = -math.inf

    def after_full_collection(self, hook: Callable[[], bool], *, busy_hook: Callable[[], bool] | None = None,
                              thaw_hook: Callable[[], bool] | None = None) -> Callable[[], None]:
        """Have ``hook`` called from ``log_pauses``, never inside the collector, once an automatic full collection
        was slow enough to be recorded. While it returns False it is called again on every drain.

        ``busy_hook`` is tried after it once it kept declining for ``BUSY_REFREEZE_WAIT_S`` and the collections are
        long enough to matter. ``thaw_hook`` is asked about once a second whether or not a collection was slow; True
        means it refroze the heap itself. One set per process; returns the undo."""
        self._after_full, self._busy_hook, self._thaw_hook = hook, busy_hook, thaw_hook
        self._thaw_checked_at = -math.inf
        self._forget_full_collections()

        def _remove() -> None:
            if self._after_full is hook:
                self._after_full = self._busy_hook = self._thaw_hook = None

        return _remove

    def _thawed(self) -> bool:
        thaw_hook, now = self._thaw_hook, time.monotonic()
        if thaw_hook is None or now - self._thaw_checked_at < THAW_CHECK_INTERVAL_S:
            return False
        self._thaw_checked_at = now
        return thaw_hook()

    def _refreeze_under_turns(self) -> bool:
        busy_hook = self._busy_hook
        if busy_hook is None or not (
            self._after_full_max_pause_s >= BUSY_REFREEZE_PAUSE_S or self._after_full_missed_count >= 2
        ):
            return False
        now = time.monotonic()
        if now - self._after_full_since < BUSY_REFREEZE_WAIT_S or now - self._busy_checked_at < THAW_CHECK_INTERVAL_S:
            return False
        self._busy_checked_at = now
        return busy_hook()

    def _run_after_full(self, logger: logging.Logger, role: str) -> None:
        # Collections run on allocation, so mostly inside a turn, where the hook declines: it stays due until a
        # quiet moment, which on a busy gateway may be a short one, or until turns have left none for too long.
        hook = self._after_full
        if hook is None:
            return
        if self._thawed():
            self._forget_full_collections()
            return
        if not self._after_full_due:
            return
        busy = False
        if not hook():
            busy = self._refreeze_under_turns()
            if not busy:
                return
        self._forget_full_collections()
        count, rss_kib = refreeze_status()
        logger.info("gc refreeze: count=%d/%d rss_kib=%s %srole=%s pid=%d",
                    count, MAX_REFREEZES_BEFORE_THAW, rss_kib, "busy=true " if busy else "", role, os.getpid())

    def log_pauses(self, logger: logging.Logger, role: str) -> None:
        """Log and forget the pauses recorded so far, then run a due ``after_full_collection`` hook. Numbers and
        fixed words only."""
        while self._pauses:
            try:
                started, stopped, generation, collected, uncollectable, trimming = self._pauses.popleft()
            except IndexError:  # another listener's watchdog took the last one
                break
            if generation == 2 and not trimming:
                if not self._after_full_due:
                    self._after_full_due, self._after_full_since = True, stopped
                self._after_full_max_pause_s = max(self._after_full_max_pause_s, stopped - started)
                self._after_full_missed_count += 1
            logger.info(
                "gc pause role=%s pid=%d trigger=%s generation=%d duration_ms=%.1f start_mono=%.3f "
                "stop_mono=%.3f collected=%d uncollectable=%d",
                role, os.getpid(), "mem_trim" if trimming else "auto", generation, (stopped - started) * 1000,
                started, stopped, collected, uncollectable,
            )
        self._run_after_full(logger, role)


GC_PAUSES = GCPauseMonitor()


def install_event_loop_lag_monitor(
    loop,
    *,
    interval_s: float = EVENT_LOOP_LAG_INTERVAL_S,
    warn_threshold_s: float = EVENT_LOOP_LAG_WARN_S,
    stall_threshold_s: float = EVENT_LOOP_STALL_WARN_S,
    log_window_s: float = EVENT_LOOP_LAG_LOG_WINDOW_S,
    logger: logging.Logger = _LOG,
    metrics: RouteMetrics = METRICS,
    capture_stack: bool = False,
    stack_cooldown_s: float = EVENT_LOOP_LAG_STACK_COOLDOWN_S,
    role: str | None = None,
):
    """Schedule a cheap ``call_later`` monitor that warns and records bounded lag metrics.

    Always reschedules before logging so a logger failure cannot terminate the monitor.
    Preserves the legacy ``event loop stalled`` message (matched by ``scripts/iso-certify.py``)
    strictly at ``stall_threshold_s`` (5.0 s), and emits a distinct rate-limited
    ``event loop lag`` warning (at most once per ``log_window_s`` with an event count)
    at ``warn_threshold_s``. When ``capture_stack=True``, a lightweight daemon helper thread
    captures the event-loop thread's content-free Python frame chain while the loop is blocked (each
    distinct stack at most once per ``stack_cooldown_s``, tagged with whether a garbage collection
    overlapped the block), and logs the collections ``GC_PAUSES`` timed.
    """
    cancelled = False
    handle = None
    last_lag_log_at: float | None = None
    suppressed_count = 0
    window_max_drift = 0.0
    heartbeat = [time.monotonic()]
    stop_event = threading.Event()
    watchdog_thread: threading.Thread | None = None
    loop_thread_id = threading.get_ident()

    def _tick(expected: float) -> None:
        nonlocal handle, last_lag_log_at, suppressed_count, window_max_drift
        if cancelled:
            return
        now = loop.time()
        drift = now - expected
        heartbeat[0] = time.monotonic()
        # Reschedule before any logging or metric work so an exception never ends the chain.
        handle = loop.call_later(interval_s, _tick, now + interval_s)
        if drift < warn_threshold_s:
            return
        metrics.record(("loop", "event_loop_lag", "server", "internal", "warn"), drift * 1000.0, 0)
        if drift >= stall_threshold_s:
            logger.warning("event loop stalled %.1fs (GIL pressure suspected)", drift)
            return
        suppressed_count += 1
        window_max_drift = max(window_max_drift, drift)
        if last_lag_log_at is None or (now - last_lag_log_at) >= log_window_s:
            count = suppressed_count
            max_drift = window_max_drift
            last_lag_log_at = now
            suppressed_count = 0
            window_max_drift = 0.0
            logger.warning(
                "event loop lag %.2fs (threshold %.2fs; %d events in last %.0fs, max %.2fs)",
                drift, warn_threshold_s, count, log_window_s, max_drift,
            )

    handle = loop.call_later(interval_s, _tick, loop.time() + interval_s)

    if capture_stack:
        poll_s = max(0.02, min(interval_s, warn_threshold_s / 2.0))
        block_threshold_s = interval_s + warn_threshold_s
        role_label = role or "http"

        def _log_gc_pauses() -> None:
            try:
                GC_PAUSES.log_pauses(logger, role_label)
            except Exception:  # health: allow BLE001 -- logged here; one failed line must not end the watchdog
                _LOG.debug("GC pause logging failed", exc_info=True)

        def _watchdog_loop() -> None:
            cooldowns = _StackCooldowns(stack_cooldown_s)
            last_dumped_beat = -1.0
            while not stop_event.wait(poll_s):
                # Before every early exit below: a stack in its cooldown must not hide the pauses behind it.
                _log_gc_pauses()
                beat = heartbeat[0]
                now_mono = time.monotonic()
                blocked_s = now_mono - beat
                if blocked_s < block_threshold_s:
                    continue
                if beat == last_dumped_beat:
                    continue
                frames = _thread_frames(loop_thread_id)
                gc_overlap = GC_PAUSES.overlaps(beat, now_mono)
                # A stack in its cooldown leaves the block open: it may still move on to one not seen yet.
                if not cooldowns.claim(frames, gc_overlap, now_mono):
                    continue
                last_dumped_beat = beat
                try:
                    logger.warning(
                        "event loop watchdog (%s) blocked %.2fs (threshold %.2fs) stack=%s gc_overlap=%s",
                        role_label, blocked_s, warn_threshold_s, _format_frames(frames),
                        "true" if gc_overlap else "false",
                    )
                except Exception:  # health: allow BLE001 -- watchdog helper must never crash on logger failure
                    pass
            _log_gc_pauses()

        watchdog_thread = threading.Thread(
            target=_watchdog_loop,
            name=f"event-loop-watchdog-{role_label}",
            daemon=True,
        )
        watchdog_thread.start()

    def _cancel() -> None:
        nonlocal cancelled
        cancelled = True
        stop_event.set()
        if handle is not None:
            handle.cancel()
        if watchdog_thread is not None and watchdog_thread is not threading.current_thread():
            watchdog_thread.join(timeout=0.2)

    return _cancel


class RouteMetricsMiddleware:
    """Pure ASGI counting preserves streaming and never buffers HTTP bodies."""

    def __init__(self, app, metrics=None, *, role: str | None = None):
        self.app = app
        if metrics is None:
            metrics = RouteMetrics(role=role) if role is not None else METRICS
        self.metrics = metrics
        self._instrumented_count = -1
        self._instrumentation_disabled = False
        self._reporter: asyncio.Task | None = None

    def _ensure_routes_instrumented(self) -> None:
        if self._instrumentation_disabled:
            return
        try:
            cur = self.app
            for _ in range(32):
                routes = getattr(cur, "routes", None)
                if routes is not None:
                    count = len(routes)
                    if count != self._instrumented_count:
                        _instrument_route_list(routes)
                        self._instrumented_count = count
                    return
                nxt = getattr(cur, "app", None)
                if nxt is None or nxt is cur:
                    return
                cur = nxt
        except Exception:  # health: allow BLE001 -- fail-open middleware boundary: never 500 requests if FastAPI internals change
            self._instrumentation_disabled = True
            _LOG.warning(
                "route_metrics per-route handler timing disabled after instrumentation error; requests continue untimed",
                exc_info=True,
            )

    async def _report_periodically(self):
        while True:
            await asyncio.sleep(_SUMMARY_INTERVAL_S)
            await asyncio.to_thread(self.metrics.emit_summary)

    def start_reporter(self) -> None:
        self._ensure_routes_instrumented()
        if self._reporter is None or self._reporter.done():
            self._reporter = asyncio.create_task(self._report_periodically())

    async def stop_reporter(self) -> None:
        reporter, self._reporter = self._reporter, None
        if reporter is not None:
            reporter.cancel()
            try:
                await reporter
            except asyncio.CancelledError:
                pass

    async def _lifespan(self, scope, receive, send):
        async def lifespan_send(message):
            if message["type"] == "lifespan.startup.complete":
                self.start_reporter()
            await send(message)

        try:
            await self.app(scope, receive, lifespan_send)
        finally:
            await self.stop_reporter()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._lifespan(scope, receive, send)
        if scope["type"] == "websocket":
            token = _CONNECTION.set((self.metrics, client_label(scope.get("headers", ()))))

            async def measured_ws_send(message):
                observation = _RPC.get()
                await send(message)
                if observation is not None and message["type"] == "websocket.send":
                    observation.sent(message.get("text", ""))

            try:
                return await self.app(scope, receive, measured_ws_send)
            finally:
                _CONNECTION.reset(token)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        self._ensure_routes_instrumented()
        started = time.perf_counter()
        obs = _HTTPObservation(started)
        http_token = _HTTP.set(obs)
        client = client_label(scope.get("headers", ()))
        status, size = 500, 0

        async def measured_send(message):
            nonlocal status, size
            if message["type"] == "http.response.start":
                status = message["status"]
                route = scope.get("route")
                template = getattr(route, "path", None) or scope.get(MIDDLEWARE_ROUTE_KEY)
                if status != 401 and _server_timing_in_scope(template):
                    raw_headers = message.get("headers") or ()
                    if not any(k.lower() == b"server-timing" for k, _ in raw_headers):
                        dur_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
                        headers: list[tuple[bytes, bytes]] = list(raw_headers)
                        headers.append((b"server-timing", format_server_timing(dur_ms).encode("ascii")))
                        message = {**message, "headers": headers}
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, measured_send)
        finally:
            _HTTP.reset(http_token)
            now = time.perf_counter()
            route = scope.get("route")
            # Middleware-served endpoints (no router match) name their fixed template.
            template = getattr(route, "path", None) or scope.get(MIDDLEWARE_ROUTE_KEY)
            if template is None:
                template = "rejected" if status in (400, 401, 403, 413) else "unmatched"
            label = ("http", template, *client, f"{status // 100}xx")
            queue_ms = None
            handler_ms = None
            if obs.handler_started is not None:
                queue_ms = max(0.0, (obs.handler_started - obs.started) * 1000.0)
                handler_ms = max(0.0, ((obs.handler_finished if obs.handler_finished is not None else now) - obs.handler_started) * 1000.0)
            self.metrics.record(label, max(0.0, (now - started) * 1000.0), size,
                                queue_ms=queue_ms, handler_ms=handler_ms)


def _iter_route_metrics_middlewares(app) -> list[RouteMetricsMiddleware]:
    stack = getattr(app, "middleware_stack", None)
    if stack is None and callable(getattr(app, "build_middleware_stack", None)):
        app.middleware_stack = app.build_middleware_stack()
        stack = app.middleware_stack
    found: list[RouteMetricsMiddleware] = []
    cur = stack
    for _ in range(32):
        if cur is None:
            break
        if isinstance(cur, RouteMetricsMiddleware):
            found.append(cur)
        nxt = getattr(cur, "app", None)
        if nxt is None or nxt is cur:
            break
        cur = nxt
    return found


def start_route_metrics_reporters(app) -> int:
    """Start RouteMetricsMiddleware reporters when an app's lifespan is entered without ASGI lifespan."""
    middlewares = _iter_route_metrics_middlewares(app)
    for mw in middlewares:
        mw.start_reporter()
    return len(middlewares)


async def stop_route_metrics_reporters(app) -> None:
    """Stop RouteMetricsMiddleware reporters started by ``start_route_metrics_reporters``."""
    for mw in _iter_route_metrics_middlewares(app):
        await mw.stop_reporter()
