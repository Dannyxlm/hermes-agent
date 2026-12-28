"""Slow garbage collections are timed inside the collector and logged from an ordinary thread."""
import asyncio
import gc
import logging
import os
import re
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from hermes_cli import mem_trim, route_metrics

LINE = re.compile(
    r"gc pause role=(?P<role>\w+) pid=(?P<pid>\d+) trigger=(?P<trigger>auto|mem_trim) generation=(?P<generation>\d) "
    r"duration_ms=(?P<ms>[\d.]+) start_mono=(?P<start>[\d.]+) stop_mono=(?P<stop>[\d.]+) "
    r"collected=(?P<collected>\d+) uncollectable=(?P<uncollectable>\d+)")


class Recorder:
    """A logger that keeps each parsed pause; an unexpected line fails the parse."""

    def __init__(self):
        self.pauses, self.warnings, self.logged = [], [], threading.Event()

    def info(self, message, *args):
        match = LINE.fullmatch(message % args)
        assert match, message % args
        self.pauses.append(match.groupdict())
        self.logged.set()

    def warning(self, message, *args):
        self.warnings.append(message % args)
        self.logged.set()


@pytest.fixture
def monitor():
    """A fresh monitor and the callback it registers, with no real collection interleaving."""
    gc.disable()
    fresh = route_metrics.GCPauseMonitor()
    remove = fresh.install()
    fresh.callback = gc.callbacks[-1]
    yield fresh
    remove()
    gc.enable()


@pytest.fixture
def clock(monkeypatch):
    """Settable time and thread identity for the callback."""
    state = SimpleNamespace(now=1000.0, thread=7)
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(route_metrics, "threading", SimpleNamespace(get_ident=lambda: state.thread))
    return state


def info(generation, collected=0, uncollectable=0):
    return {"generation": generation, "collected": collected, "uncollectable": uncollectable}


def logged(monitor, role="gateway"):
    log = Recorder()
    monitor.log_pauses(log, role)
    return log.pauses


def test_one_registration_per_process_and_removal_spares_other_callbacks():
    def someone_elses(phase, info):
        pass

    monitor = route_metrics.GCPauseMonitor()
    before = list(gc.callbacks)
    gc.callbacks.append(someone_elses)
    try:
        first, second = monitor.install(), monitor.install()
        assert len(gc.callbacks) == len(before) + 2
        first()
        first()  # a repeated undo must not take the second listener's registration
        assert len(gc.callbacks) == len(before) + 2
        second()
        assert gc.callbacks == [*before, someone_elses]
    finally:
        gc.callbacks.remove(someone_elses)


def test_removal_tolerates_a_callback_list_someone_else_cleared():
    monitor = route_metrics.GCPauseMonitor()
    before = list(gc.callbacks)
    remove = monitor.install()
    gc.callbacks[:] = before
    remove()
    assert gc.callbacks == before


def test_gateway_and_read_plane_lifespans_register_and_unregister(monkeypatch):
    from hermes_cli import web_server_app, web_server_read_plane

    async def idle(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("hermes_cli.cloud_agents.machines.start_discovery", lambda _name: None)
    monkeypatch.setattr(web_server_app, "_prewarm_compute_host_at_boot", lambda: None)
    monkeypatch.setattr(web_server_app, "run_reaper", idle)
    monkeypatch.setattr("hermes_cli.web_server._dashboard_selftest_loop", idle)
    before = list(gc.callbacks)

    async def run(lifespan):
        async with lifespan(FastAPI()):
            return len(gc.callbacks) - len(before)

    for lifespan in (web_server_app.http_lifespan, web_server_read_plane._read_plane_lifespan):
        assert asyncio.run(run(lifespan)) == 1
        assert gc.callbacks == before


def test_starts_and_stops_pair_by_thread_and_generation(monitor, clock):
    monitor.callback("start", info(2))
    clock.now, clock.thread = 1000.1, 8
    monitor.callback("start", info(2))
    clock.now = 1000.2
    monitor.callback("start", info(0))
    clock.now = 1000.3
    monitor.callback("stop", info(0, collected=3))
    clock.now, clock.thread = 1000.5, 7
    monitor.callback("stop", info(2, collected=11, uncollectable=1))
    clock.now, clock.thread = 1000.8, 8
    monitor.callback("stop", info(2, collected=5))

    rows = [(p["generation"], p["ms"], p["start"], p["stop"], p["collected"], p["uncollectable"]) for p in logged(monitor)]
    assert rows == [
        ("0", "100.0", "1000.200", "1000.300", "3", "0"),
        ("2", "500.0", "1000.000", "1000.500", "11", "1"),
        ("2", "700.0", "1000.100", "1000.800", "5", "0"),
    ]


def test_unmatched_and_repeated_events_record_nothing_false(monitor, clock):
    monitor.callback("stop", info(1))  # registered while this collection was running
    monitor.callback("start", info(2))
    clock.now = 1005.0
    monitor.callback("start", info(2))  # re-entered: the newer start is the one its stop belongs to
    clock.now = 1005.2
    monitor.callback("stop", info(2))
    clock.now = 1009.0
    monitor.callback("stop", info(2))
    assert [p["ms"] for p in logged(monitor)] == ["200.0"]


def test_only_slow_pauses_are_kept_in_a_bounded_buffer_and_logged_once(monitor, clock):
    def pause(seconds, collected):
        monitor.callback("start", info(2))
        clock.now += seconds
        monitor.callback("stop", info(2, collected=collected))

    pause(0.049, 1)
    pause(0.051, 2)
    assert [p["collected"] for p in logged(monitor)] == ["2"]
    assert logged(monitor) == []

    for n in range(1000):
        pause(0.1, n)
    kept = [int(p["collected"]) for p in logged(monitor)]
    assert 0 < len(kept) < 1000
    assert kept == list(range(1000 - len(kept), 1000))


def test_memory_trims_are_told_apart_from_automatic_collections(monitor, monkeypatch):
    from agent.review_idle_queue import QUEUE

    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    monkeypatch.setattr(mem_trim, "_malloc_trim", None)
    monkeypatch.setattr(mem_trim, "_probe_done", True)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_idle_collected_for", None)

    gc.collect()
    mem_trim.trim_memory(force=True, reason="cache pressure")
    gc.collect()
    monkeypatch.setattr(QUEUE, "quiet_period", lambda: (mem_trim.IDLE_COLLECT_AFTER_SECONDS, 12.0))
    mem_trim.trim_memory_when_idle(reason="idle")
    gc.collect()

    pauses = logged(monitor, "read_plane")
    assert [p["trigger"] for p in pauses] == ["auto", "mem_trim", "auto", "mem_trim", "auto"]
    assert {(p["role"], p["pid"]) for p in pauses} == {("read_plane", str(os.getpid()))}


def test_a_trim_on_one_thread_does_not_claim_another_threads_collection(monitor, monkeypatch):
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)

    def collect_elsewhere():
        other = threading.Thread(target=lambda: (monitor.callback("start", info(0)), monitor.callback("stop", info(0))))
        other.start()
        other.join(timeout=10)
        return 0

    monkeypatch.setattr(mem_trim.gc, "collect", collect_elsewhere)
    mem_trim.trim_memory(force=True, reason="test")
    assert [p["trigger"] for p in logged(monitor)] == ["auto"]


def test_a_failed_trim_collection_leaves_later_ones_unattributed(monitor, monkeypatch):
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)

    def fail():
        raise RuntimeError("collector failed")

    with monkeypatch.context() as patch:
        patch.setattr(mem_trim.gc, "collect", fail)
        assert mem_trim.trim_memory(force=True, reason="test") is False
    gc.collect()
    assert [p["trigger"] for p in logged(monitor)] == ["auto"]


class BlockedLoop:
    """An event loop that never ticks, so the watchdog sees it blocked from the start."""

    def time(self):
        return 0.0

    def call_later(self, *_args):
        return SimpleNamespace(cancel=lambda: None)


def test_the_watchdog_logs_pauses_even_while_its_stack_warning_is_suppressed(monitor, monkeypatch):
    monkeypatch.setattr(route_metrics, "GC_PAUSES", monitor)
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    log = Recorder()
    cancel = route_metrics.install_event_loop_lag_monitor(
        BlockedLoop(), interval_s=0.02, warn_threshold_s=0.02, stack_cooldown_s=3600.0,
        logger=log, metrics=route_metrics.RouteMetrics(), capture_stack=True, role="gateway")
    try:
        assert log.logged.wait(timeout=10) and log.warnings, "the first block is reported with a stack"
        log.logged.clear()
        gc.collect()
        assert log.logged.wait(timeout=10)
    finally:
        cancel()
    assert len(log.warnings) == 1 and len(log.pauses) == 1


def test_pauses_still_buffered_at_shutdown_are_logged(monitor, monkeypatch):
    monkeypatch.setattr(route_metrics, "GC_PAUSES", monitor)
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    log = Recorder()
    cancel = route_metrics.install_event_loop_lag_monitor(
        BlockedLoop(), interval_s=3600.0, warn_threshold_s=7200.0,
        logger=log, metrics=route_metrics.RouteMetrics(), capture_stack=True, role="gateway")
    gc.collect()
    assert log.pauses == []
    cancel()
    assert log.logged.wait(timeout=10)
    assert len(log.pauses) == 1


def test_a_failing_logger_does_not_stop_the_watchdog(monitor, monkeypatch):
    monkeypatch.setattr(route_metrics, "GC_PAUSES", monitor)
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)

    class FailsOnce(Recorder):
        failed = False

        def info(self, message, *args):
            if not self.failed:
                self.failed = True
                raise OSError("log volume full")
            super().info(message, *args)

    log = FailsOnce()
    gc.collect()
    gc.collect()
    cancel = route_metrics.install_event_loop_lag_monitor(
        BlockedLoop(), interval_s=0.02, warn_threshold_s=7200.0,
        logger=log, metrics=route_metrics.RouteMetrics(), capture_stack=True, role="gateway")
    try:
        assert log.logged.wait(timeout=10)
    finally:
        cancel()
    assert len(log.pauses) == 1


def test_real_logger_receives_info_records(monitor, monkeypatch, caplog):
    monkeypatch.setattr(route_metrics, "GC_PAUSE_LOG_S", 0.0)
    gc.collect()
    assert not caplog.records, "nothing is logged from inside the collection"
    with caplog.at_level(logging.INFO, logger="test.gc_pauses"):
        monitor.log_pauses(logging.getLogger("test.gc_pauses"), "gateway")
    assert [r.levelno for r in caplog.records] == [logging.INFO]
    assert LINE.fullmatch(caplog.records[0].getMessage())


# -- refreezing when turns leave no quiet moment --------------------------------------------------------------------


@pytest.fixture
def hooks(monitor, clock, caplog):
    """The three hooks, each answering what the test sets, and the names of those called."""
    state = SimpleNamespace(quiet=False, busy=True, thaw=False, calls=[], monitor=monitor, clock=clock)

    def hook(name):
        return lambda: state.calls.append(name) or getattr(state, name)

    monitor.after_full_collection(hook("quiet"), busy_hook=hook("busy"), thaw_hook=hook("thaw"))
    log = logging.getLogger("test.busy_refreeze")
    caplog.set_level(logging.INFO, logger=log.name)

    def pause(seconds, generation=2):
        monitor.callback("start", info(generation))
        clock.now += seconds
        monitor.callback("stop", info(generation))

    def drain(after=0.0):
        """What one watchdog poll called, ``after`` seconds from now."""
        clock.now += after
        state.calls.clear()
        monitor.log_pauses(log, "gateway")
        return list(state.calls)

    state.pause, state.drain = pause, drain
    state.lines = lambda: [m for m in caplog.messages if m.startswith("gc refreeze: ")]
    return state


def test_a_slow_collection_under_endless_turns_is_refrozen_after_the_wait(hooks):
    hooks.pause(route_metrics.BUSY_REFREEZE_PAUSE_S + 0.01)
    assert "busy" not in hooks.drain()
    assert "busy" not in hooks.drain(after=route_metrics.BUSY_REFREEZE_WAIT_S - 0.1)
    assert hooks.lines() == []
    assert hooks.drain(after=0.2)[-2:] == ["quiet", "busy"]
    [line] = hooks.lines()
    assert re.fullmatch(r"gc refreeze: count=\d+/48 rss_kib=\w+ busy=true role=gateway pid=\d+", line)
    assert hooks.drain(after=60.0) == ["thaw"], "done until the next slow collection"


def test_a_turn_that_ends_within_the_wait_gets_the_quiet_refreeze(hooks):
    hooks.pause(1.0)
    hooks.drain(after=10.0)
    hooks.quiet = True
    assert "busy" not in hooks.drain(after=10.0)
    [line] = hooks.lines()
    assert "busy" not in line


def test_short_collections_escalate_only_when_they_repeat(hooks):
    hooks.pause(0.1)
    hooks.pause(0.4, generation=1)
    assert "busy" not in hooks.drain(after=100.0)
    hooks.pause(0.1)
    assert "busy" in hooks.drain()


def test_a_declined_busy_refreeze_stays_due(hooks):
    hooks.busy = False
    hooks.pause(1.0)
    assert "busy" in hooks.drain(after=20.0) and hooks.lines() == []
    hooks.busy = True
    assert "busy" not in hooks.drain(after=0.1) and hooks.lines() == []
    assert "busy" in hooks.drain(after=1.0) and len(hooks.lines()) == 1


def test_a_thaw_makes_the_refreeze_unnecessary_and_is_asked_about_once_a_second(hooks):
    assert hooks.drain() == ["thaw"], "also when no collection was slow"
    hooks.pause(1.0)
    hooks.thaw = True
    assert hooks.drain(after=1.0) == ["thaw"]
    assert hooks.drain(after=0.1) == [] and hooks.lines() == []


def test_a_plain_hook_never_escalates_and_the_undo_drops_every_hook(monitor, clock, hooks):
    calls = []
    undo = monitor.after_full_collection(lambda: calls.append("plain") or False)
    hooks.pause(1.0)
    hooks.pause(1.0)
    assert hooks.drain(after=100.0) == [] and calls == ["plain"]
    undo()
    hooks.drain()
    assert calls == ["plain"]
