"""Garbage collection no longer stops a gateway for long: not while it starts, not as sessions pile up, not when it
goes idle, and not because of agents it is done with. What the watchdog says about a stall that still happens.

``gc.get_objects()`` lists what an automatic collection would walk, so an object missing from it is frozen.
"""
import asyncio
import gc
import io
import json
import logging
import threading
import time
from types import SimpleNamespace
import weakref

import pytest

from agent.review_idle_queue import QUEUE
from gateway import gc_tuning
from gateway.gc_tuning import GCSettings, pause_boot_gc, start_gc_tuning, tune_child_gc
from gateway.run_agent_cache import GatewayAgentCacheMixin
from hermes_cli import mem_trim, route_metrics
from hermes_cli.config_backend import ConfigBackendUnavailable
from tests.fakes.fake_llm_provider import MODEL_ID, FakeLLMServer, Text
from tests.waiting import wait_until


class Node:
    """Something the collector tracks; ``other`` closes a reference cycle."""

    other = None


def walked(obj) -> bool:
    return any(o is obj for o in gc.get_objects())


def cycle() -> Node:
    node = Node()
    node.other = node
    return node


@pytest.fixture(autouse=True)
def _collector(monkeypatch):
    """Every test gets, and leaves, this process's own collector, with no turn running and nothing trimmed yet."""
    before = gc.get_threshold()
    monkeypatch.setattr(QUEUE, "_live_turns", 0)
    monkeypatch.setattr(mem_trim, "_idle_collected_for", None)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_last_alloc_trim_monotonic", 0.0)
    monkeypatch.setattr(route_metrics, "GC_PAUSES", route_metrics.GCPauseMonitor())
    monkeypatch.setattr(gc_tuning, "GC_PAUSES", route_metrics.GC_PAUSES)
    yield
    gc_tuning.resume_boot_gc()
    mem_trim.thaw_heap()
    gc.set_threshold(*before)
    gc.enable()
    gc_tuning._active = False


# -- the collector during a start ---------------------------------------------------------------------------------


def test_a_paused_boot_runs_no_collection_until_it_is_undone():
    undo = pause_boot_gc()
    before = [generation["collections"] for generation in gc.get_stats()]
    kept = [[i] for i in range(200_000)]  # a hundred times the youngest threshold
    assert [generation["collections"] for generation in gc.get_stats()] == before
    del kept

    undo()
    assert gc.isenabled()
    gc.disable()
    undo()  # every exit path of a start undoes it; a later one must not override someone else's choice
    assert not gc.isenabled()


def test_a_start_that_never_finishes_gets_its_collector_back(caplog):
    pause_boot_gc(max_pause_seconds=0.01)
    wait_until(gc.isenabled, what="the safety timer")
    wait_until(lambda: [r for r in caplog.records if r.levelno == logging.WARNING], what="the timer's warning")


def test_a_process_that_runs_without_a_collector_keeps_it_off():
    gc.disable()
    pause_boot_gc()()
    assert not gc.isenabled()


@pytest.mark.parametrize("freeze", [True, False])
def test_the_collector_comes_back_after_the_freeze_not_before(monkeypatch, freeze):
    real, during = mem_trim.freeze_heap, []

    def observed():
        during.append(gc.isenabled())
        return real()

    monkeypatch.setattr(gc_tuning, "freeze_heap", observed)
    pause_boot_gc()
    start_gc_tuning(GCSettings(freeze=freeze))
    assert during == ([False] if freeze else [])
    assert gc.isenabled()


@pytest.mark.asyncio
async def test_a_failed_gateway_start_gets_its_collector_back(monkeypatch):
    from gateway import run_bootstrap
    during = []

    async def fail(*_args):
        during.append(gc.isenabled())
        raise RuntimeError("port taken")

    monkeypatch.setattr(run_bootstrap, "_start_gateway_runtime", fail)
    with pytest.raises(RuntimeError, match="port taken"):
        await run_bootstrap.start_gateway()
    assert during == [False] and gc.isenabled()


# -- child daemons ------------------------------------------------------------------------------------------------


@pytest.fixture
def config():
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "config.yaml"


@pytest.mark.parametrize("freeze", [True, False])
def test_the_read_plane_serves_with_its_start_frozen(monkeypatch, config, freeze):
    import uvicorn
    from hermes_cli import web_server_read_plane

    config.write_text(f"gateway:\n  gc_freeze: {str(freeze).lower()}\n  gc_thresholds: [3000, 11, 60]\n", encoding="utf-8")
    settled, seen, before = Node(), {}, gc.get_threshold()

    def create_app(**_kwargs):
        seen["paused while importing"] = not gc.isenabled()
        return SimpleNamespace(state=SimpleNamespace())

    def serve(_app, **_kwargs):
        seen.update(frozen=not walked(settled), collecting=gc.isenabled(), thresholds=gc.get_threshold())

    monkeypatch.setattr(web_server_read_plane, "create_read_plane_app", create_app)
    monkeypatch.setattr(web_server_read_plane, "_configure_read_plane_logging", lambda: None)
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "")  # restored after the test: the daemon sets both for itself
    monkeypatch.setenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "")

    web_server_read_plane.run_read_plane()
    assert seen == {"paused while importing": True, "frozen": freeze, "collecting": True, "thresholds": (3000, 11, 60)}
    assert walked(settled) and gc.get_threshold() == before


def test_the_compute_host_is_tuned_before_it_says_hello(monkeypatch):
    """``hello`` tells the parent that frames are answered from now on, so no freeze may follow it."""
    from tui_gateway import compute_host

    monkeypatch.setenv("HERMES_COMPUTE_HOST_HEARTBEAT_SECS", "0")
    monkeypatch.setenv("HERMES_COMPUTE_HOST_CHILD", "0")
    settled, at_hello = Node(), []

    class Pipe(io.StringIO):
        def write(self, text):
            if '"hello"' in text:
                at_hello.append((walked(settled), gc.isenabled(), len(gc.callbacks)))
            return super().write(text)

    callbacks, stdout = len(gc.callbacks), Pipe()
    monkeypatch.setattr(compute_host, "GC_PAUSES", route_metrics.GC_PAUSES)
    compute_host.run_host(stdin=io.StringIO(""), stdout=stdout)
    assert at_hello == [(False, True, callbacks + 1)]
    assert walked(settled) and len(gc.callbacks) == callbacks


def test_the_compute_host_heartbeat_logs_slow_collections(monkeypatch, caplog):
    """It runs no event loop, so no watchdog would."""
    from tui_gateway import compute_host

    monkeypatch.setattr(compute_host, "GC_PAUSES", route_metrics.GC_PAUSES)
    route_metrics.GC_PAUSES._pauses.append((1.0, 1.4, 2, 7, 0, False))
    stdout = io.StringIO()
    with caplog.at_level(logging.INFO, logger=compute_host.logger.name):
        host = compute_host.ComputeHost(stdout=stdout, heartbeat_secs=0.01)
        try:
            wait_until(lambda: "gc pause role=compute_host" in caplog.text, what="the pause being logged")
        finally:
            host._closed.set()
    assert json.loads(stdout.getvalue().splitlines()[0])["type"] == "hb"


def test_an_idle_compute_host_leaves_nothing_for_its_next_turn_to_walk(monkeypatch):
    """No full collection has been slow yet, no turn has ended, and none of what it loaded since its start is frozen."""
    from tui_gateway import compute_host

    monkeypatch.setattr(compute_host, "GC_PAUSES", route_metrics.GC_PAUSES)
    monkeypatch.setattr(QUEUE, "_quiet_since", None)
    undo = tune_child_gc()
    gained = [Node() for _ in range(5000)]
    gc.collect(1)
    monkeypatch.setattr(mem_trim, "_settled_monotonic", time.monotonic() - mem_trim.IDLE_COLLECT_AFTER_SECONDS)
    assert walked(gained[0])
    host = compute_host.ComputeHost(stdout=io.StringIO(), heartbeat_secs=0.01)
    try:
        wait_until(lambda: not walked(gained[0]), what="the idle process being settled")
    finally:
        host._closed.set()
        undo()


def test_a_daemon_without_its_config_runs_untuned(monkeypatch, caplog):
    def unavailable():
        raise ConfigBackendUnavailable("the config plane is down")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", unavailable)
    settled, before = Node(), gc.get_threshold()
    pause_boot_gc()
    tune_child_gc()()
    assert gc.isenabled() and walked(settled) and gc.get_threshold() == before
    assert "the config plane is down" in caplog.text


# -- refreezing what live sessions keep ---------------------------------------------------------------------------


def _fastest(call, times=3) -> float:
    """Seconds of the quickest run: what the call costs when nothing else had the CPU."""
    def timed():
        started = time.perf_counter()
        call()
        return time.perf_counter() - started
    return min(timed() for _ in range(times))


def test_a_refreeze_hides_survivors_in_under_five_milliseconds():
    mem_trim.freeze_heap()
    live = [[i] for i in range(500_000)]
    survivor = Node()
    assert walked(survivor)
    assert _fastest(lambda: mem_trim.refreeze_unfrozen_heap() or pytest.fail("refused"), times=5) < 0.005
    assert not walked(survivor) and len(live) == 500_000


def test_full_collections_stay_flat_while_live_sessions_pile_up():
    """Without the refreeze each one walks every session opened since the start."""
    gc.disable()  # only the collections below
    mem_trim.freeze_heap()
    sessions = []

    def grow():
        sessions.append([{"role": "user", "content": [str(i)]} for i in range(60_000)])

    for _ in range(4):
        grow()
    unfrozen = _fastest(gc.collect)
    rounds = []
    for _ in range(4):
        grow()
        assert mem_trim.refreeze_unfrozen_heap()
        rounds.append(_fastest(gc.collect))
    assert max(rounds) < unfrozen / 4, (rounds, unfrozen)
    assert len(sessions) == 8


def test_a_running_turn_is_not_frozen_unless_the_caller_insists():
    mem_trim.freeze_heap()
    temporary = Node()
    QUEUE.note_turn_started()
    assert not mem_trim.refreeze_unfrozen_heap() and walked(temporary)
    assert mem_trim.refreeze_unfrozen_heap(require_quiet=False) and not walked(temporary)
    QUEUE.note_turn_finished()
    assert mem_trim.refreeze_unfrozen_heap()


def test_a_process_that_never_froze_is_not_frozen_by_a_refreeze():
    live = Node()
    assert not mem_trim.refreeze_unfrozen_heap() and walked(live)


def _rss(monkeypatch, kib: int) -> None:
    monkeypatch.setattr(mem_trim, "collect_memory_snapshot", lambda: {"rss_kib": kib})


def test_refreezing_stops_at_its_count_and_at_its_growth_bound(monkeypatch):
    _rss(monkeypatch, 1_000_000)
    mem_trim.freeze_heap()
    for _ in range(mem_trim.MAX_REFREEZES_BEFORE_THAW):
        assert mem_trim.refreeze_unfrozen_heap()
    assert not mem_trim.refreeze_unfrozen_heap()

    mem_trim.freeze_heap()  # a thawing collection starts both bounds over
    _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_DELTA_KIB - 1)
    assert mem_trim.refreeze_unfrozen_heap()
    _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_DELTA_KIB)
    assert not mem_trim.refreeze_unfrozen_heap()


@pytest.mark.parametrize("bound", ["none", "count", "growth"])
def test_an_idle_gateway_walks_its_frozen_heap_only_once_a_bound_is_reached(monkeypatch, bound):
    quiet_since = iter(range(1, 10))
    monkeypatch.setattr(QUEUE, "quiet_period", lambda: (mem_trim.IDLE_COLLECT_AFTER_SECONDS, next(quiet_since)))
    _rss(monkeypatch, 1_000_000)
    old_session = cycle()
    mem_trim.freeze_heap()
    closed_old, recent_session = weakref.ref(old_session), cycle()
    closed_recent = weakref.ref(recent_session)
    del old_session, recent_session
    for _ in range(mem_trim.MAX_REFREEZES_BEFORE_THAW if bound == "count" else 0):
        mem_trim.refreeze_unfrozen_heap()
    if bound == "growth":
        _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_DELTA_KIB)

    mem_trim.trim_memory_when_idle(reason="housekeeping")
    assert closed_recent() is None
    assert (closed_old() is None) == (bound != "none")
    still_frozen = Node()
    assert mem_trim.refreeze_unfrozen_heap() and not walked(still_frozen), "refreezing goes on from here"


# -- when a refreeze happens --------------------------------------------------------------------------------------


@pytest.fixture
def monitor(monkeypatch):
    """A monitor on a settable clock, fed through its own collector callback."""
    fresh, clock = route_metrics.GCPauseMonitor(), SimpleNamespace(now=1000.0)
    monkeypatch.setattr(route_metrics, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def collection(generation, seconds):
        fresh._on_gc("start", {"generation": generation})
        clock.now += seconds
        fresh._on_gc("stop", {"generation": generation, "collected": 0, "uncollectable": 0})

    fresh.clock, fresh.collection = clock, collection
    return fresh


def _refreezes(caplog) -> list[str]:
    return [m for m in caplog.messages if m.startswith("gc refreeze: ")]


def test_a_slow_automatic_full_collection_is_followed_by_one_refreeze(monitor, monkeypatch, caplog):
    _rss(monkeypatch, 777)
    mem_trim.freeze_heap()
    log = logging.getLogger("test.refreeze")
    monitor.after_full_collection(mem_trim.refreeze_unfrozen_heap)
    with caplog.at_level(logging.INFO, logger=log.name):
        monitor.collection(1, 0.4)
        monitor.collection(2, 0.01)
        mem_trim._collecting_threads.add(threading.get_ident())  # as inside this module's own collections
        try:
            monitor.collection(2, 0.4)
        finally:
            mem_trim._collecting_threads.clear()
        monitor.log_pauses(log, "gateway")
        assert _refreezes(caplog) == []

        monitor.collection(2, 0.4)
        assert mem_trim.refreeze_status()[0] == 0, "never inside the collector's own callback"
        monitor.log_pauses(log, "gateway")
        monitor.log_pauses(log, "gateway")
    [line] = _refreezes(caplog)
    assert line.startswith(f"gc refreeze: count=1/{mem_trim.MAX_REFREEZES_BEFORE_THAW} rss_kib=777")


def test_a_refreeze_that_met_a_running_turn_waits_for_it_to_end(monitor, caplog):
    """Collections are caused by allocation, so nearly all of them happen inside a turn."""
    mem_trim.freeze_heap()
    log = logging.getLogger("test.refreeze")
    monitor.after_full_collection(mem_trim.refreeze_unfrozen_heap)
    QUEUE.note_turn_started()
    with caplog.at_level(logging.INFO, logger=log.name):
        monitor.collection(2, 0.4)
        monitor.log_pauses(log, "gateway")
        assert _refreezes(caplog) == []
        QUEUE.note_turn_finished()
        monitor.log_pauses(log, "gateway")
    assert len(_refreezes(caplog)) == 1


def test_a_gateway_whose_turns_never_pause_keeps_its_full_collections_flat(monitor, monkeypatch, caplog):
    """The night of overlapping turns: quiet never came, so each full collection walked more than the last."""
    monkeypatch.setattr(gc_tuning, "GC_PAUSES", monitor)
    gc.disable()  # only the collections below
    _rss(monkeypatch, 1_000_000)
    log = logging.getLogger("test.busy")
    caplog.set_level(logging.INFO, logger=log.name)
    undo = start_gc_tuning(GCSettings(), log=log)
    sessions = []

    def grow():
        sessions.append([{"role": "user", "content": [str(i)]} for i in range(60_000)])

    try:
        QUEUE.note_turn_started()
        for _ in range(4):
            grow()
        unfrozen, flat = _fastest(gc.collect), []
        _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_DELTA_KIB)  # and past both soft bounds
        monkeypatch.setattr(mem_trim, "_refreeze_count", mem_trim.MAX_REFREEZES_BEFORE_THAW)
        for _ in range(4):
            grow()
            monitor.collection(2, 0.4)
            monitor.log_pauses(log, "gateway")
            assert walked(sessions[-1]), "not at once: the turn may be a short one"
            monitor.clock.now += route_metrics.BUSY_REFREEZE_WAIT_S
            monitor.log_pauses(log, "gateway")
            assert not walked(sessions[-1])
            flat.append(_fastest(gc.collect))
        assert max(flat) < unfrozen / 4, (flat, unfrozen)
        assert [" busy=true " in line for line in _refreezes(caplog)] == [True] * 4

        grow()
        _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_HARD_DELTA_KIB)
        monitor.collection(2, 0.4)
        monitor.log_pauses(log, "gateway")
        monitor.clock.now += 1000.0
        monitor.log_pauses(log, "gateway")
        assert walked(sessions[-1]), "the hard bound holds"
    finally:
        QUEUE.note_turn_finished()
        undo()


@pytest.mark.parametrize("bound", ["count", "growth"])
def test_the_watchdog_thaws_a_saturated_gateway_in_a_short_gap(monitor, monkeypatch, bound):
    monkeypatch.setattr(gc_tuning, "GC_PAUSES", monitor)
    _rss(monkeypatch, 1_000_000)
    log, quiet = logging.getLogger("test.gap"), [0.0]
    monkeypatch.setattr(QUEUE, "quiet_period", lambda: (quiet[0], 5.0))
    old_session = cycle()
    undo = start_gc_tuning(GCSettings(), log=log)
    closed = weakref.ref(old_session)
    del old_session
    try:
        if bound == "count":
            while mem_trim.refreeze_unfrozen_heap():
                pass
        else:
            _rss(monkeypatch, 1_000_000 + mem_trim.FULL_THAW_RSS_DELTA_KIB)
        for quiet[0] in (0.0, mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS - 1):
            monitor.log_pauses(log, "gateway")
            monitor.clock.now += 2.0
        assert closed() is not None
        quiet[0] = mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS
        monitor.log_pauses(log, "gateway")
        assert closed() is None and mem_trim.refreeze_unfrozen_heap()
    finally:
        undo()


# -- agents that are done -----------------------------------------------------------------------------------------


class Turn:
    """What a turn leaves on an agent: callbacks bound to an object that holds the agent."""

    def __init__(self, agent):
        self.agent = agent
        for name in ("tool_progress_callback", "stream_delta_callback", "status_callback", "clarify_callback",
                     "clarify_context_callback", "background_review_callback", "prompt_cache_callback"):
            setattr(agent, name, self.report)

    def report(self, *_args, **_kwargs):
        return None


@pytest.mark.parametrize("ending", ["close", "evict"])
def test_an_agent_that_is_done_is_freed_without_the_collector(ending):
    from run_agent import AIAgent

    with FakeLLMServer([Text("hello there")]) as model:
        agent = AIAgent(model=MODEL_ID, api_key="test", base_url=model.base_url, provider="custom", max_iterations=3,
                        quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s1",
                        enabled_toolsets=["file"])
        Turn(agent)
        gc.collect()
        gc.disable()
        assert agent.run_conversation("hi", conversation_history=[])["final_response"] == "hello there"
        if ending == "close":
            agent.close()
        else:
            GatewayAgentCacheMixin()._release_evicted_agent_soft(agent)
        gone = weakref.ref(agent)
        del agent
        # Not at once: helper threads of the turn may still be on their way out with a reference.
        wait_until(lambda: gone() is None, what="the agent being freed by reference counting")


def test_a_review_still_running_keeps_the_callback_that_delivers_it():
    from run_agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._background_review_run = object()
    agent.background_review_callback = agent.status_callback = deliver = lambda _summary: None
    agent.drop_turn_references()
    assert agent.background_review_callback is deliver and agent.status_callback is None
    agent._background_review_run = None
    agent.drop_turn_references()
    assert agent.background_review_callback is None


@pytest.mark.parametrize("rss_mb, passes", [(900, [False]), (1000, [False, True]), (None, [False, True])])
def test_memory_pressure_pays_for_a_full_collection_only_when_evicting_was_not_enough(monkeypatch, rss_mb, passes):

    trims = []
    monkeypatch.setattr("gateway.agent_cache_pressure.read_anon_rss_mb", lambda: rss_mb)
    monkeypatch.setattr(mem_trim, "trim_memory", lambda *, force, reason, collect=True: trims.append(collect))
    runner = GatewayAgentCacheMixin()
    monkeypatch.setattr(runner, "_agent_cache_bounds", lambda: SimpleNamespace(memory_high_mb=1000), raising=False)
    runner._release_pressure_batch([])
    assert trims == passes


# -- what the watchdog says ---------------------------------------------------------------------------------------


def _recurse(depth, block):
    return _recurse(depth - 1, block) if depth else block()


def _tools_import(block):
    block()


def _session_scan(block):
    block()


def _watchdog_stacks(*blocks) -> list[str]:
    """Block one event loop with each of ``blocks`` in turn; the watchdog lines that came out."""
    lines, polls = [], [0]
    drain = route_metrics.GC_PAUSES.log_pauses

    def counted(logger, role):
        polls[0] += 1
        drain(logger, role)

    route_metrics.GC_PAUSES.log_pauses = counted
    log = SimpleNamespace(info=lambda *_: None, warning=lambda message, *args: lines.append(message % args))

    def long_enough():
        """Block until the watchdog has looked at this stall several times past its threshold (0.22 s)."""
        started = time.monotonic()
        wait_until(lambda: time.monotonic() - started > 0.25, what="the threshold")
        seen = polls[0]
        wait_until(lambda: polls[0] > seen + 3, what="the watchdog looking")

    async def run():
        stop = route_metrics.install_event_loop_lag_monitor(
            asyncio.get_running_loop(), interval_s=0.02, warn_threshold_s=0.2, logger=log, capture_stack=True,
            metrics=route_metrics.RouteMetrics(role="gateway"), role="gateway")
        try:
            for block in blocks:
                beats = asyncio.get_running_loop().time() + 0.1
                while asyncio.get_running_loop().time() < beats:
                    await asyncio.sleep(0)  # let the monitor's tick run between two stalls
                block(long_enough)
        finally:
            stop()

    asyncio.run(run())
    return [line for line in lines if line.startswith("event loop watchdog (gateway) blocked ")]


def test_a_repeating_stall_does_not_hide_a_different_one():
    lines = _watchdog_stacks(_tools_import, _tools_import, _session_scan, _tools_import)
    assert sum("_tools_import" in line for line in lines) == 1
    assert sum("_session_scan" in line for line in lines) == 1


def test_the_stack_reaches_past_the_library_frames_to_the_caller():
    line = _watchdog_stacks(lambda block: _recurse(60, block))[0]
    stack = line.partition(" stack=")[2].removesuffix(" gc_overlap=false")
    assert len(stack.split(" -> ")) == 24


def test_a_stall_says_whether_a_collection_overlapped_it():
    def collecting(block):
        """A collection holds every thread; its callbacks run on the blocked one, before and after."""
        route_metrics.GC_PAUSES._on_gc("start", {"generation": 2})
        block()
        route_metrics.GC_PAUSES._on_gc("stop", {"generation": 2, "collected": 0, "uncollectable": 0})

    lines = _watchdog_stacks(_tools_import, collecting)
    assert any("_tools_import" in line and line.endswith(" gc_overlap=false") for line in lines)
    assert any("(collecting)" in line and line.endswith(" gc_overlap=true") for line in lines)


def test_only_a_collection_that_touches_the_stall_counts(monitor):
    monitor.collection(2, 0.4)  # 1000.0 to 1000.4
    assert monitor.overlaps(1000.3, 1000.9) and not monitor.overlaps(1000.5, 1000.9)
    monitor.clock.now = 1001.0
    monitor._on_gc("start", {"generation": 2})
    assert monitor.overlaps(1001.0, 1001.3), "still running"
    assert not monitor.overlaps(1001.0, 1001.01), "too short to be the reason for anything"


def test_stack_cooldowns_expire_and_stay_bounded():
    cooldowns = route_metrics._StackCooldowns(300.0)
    stack = [("a.py", 1, "outer"), ("b.py", 2, "inner")]
    assert cooldowns.claim(stack, False, 0.0)
    assert not cooldowns.claim([("a.py", 1, "outer"), ("b.py", 9, "inner")], False, 299.0), "same call, other line"
    assert cooldowns.claim(stack, True, 299.0), "a collection's stall is another finding"
    assert cooldowns.claim(stack, False, 300.0)
    for i in range(1000):
        cooldowns.claim([("c.py", 1, f"f{i}")], False, 301.0)
    assert len(cooldowns._logged_at) <= 64
