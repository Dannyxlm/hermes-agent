import time
import gc
import threading
"""Tests for the long-lived gateway heap-trim helper."""

from unittest.mock import Mock

import pytest

from hermes_cli import mem_trim


@pytest.fixture(autouse=True)
def _reset_trim_state(monkeypatch):
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_last_alloc_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_probe_done", True)
    monkeypatch.setattr(mem_trim, "_malloc_trim", None)
    monkeypatch.setattr(mem_trim, "_trim_call_count", 0)


def test_config_kill_switch_overrides_force_from_config_file(monkeypatch, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text(
        "context:\n  memory_trim:\n    enabled: false\n",
        encoding="utf-8",
    )
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    token = set_hermes_home_override(hermes_home)

    try:
        assert mem_trim.trim_memory(force=True) is False
        trim.assert_not_called()
    finally:
        reset_hermes_home_override(token)




def test_gc_collect_runs_even_without_platform_primitive(monkeypatch):
    # No page-release primitive (macOS, musl): the rate-limited gc.collect() still runs;
    # only the success flag stays False.
    collect = Mock()
    monkeypatch.setattr(mem_trim.gc, "collect", collect)

    assert mem_trim.trim_memory(force=True, reason="test") is False
    collect.assert_called_once()


def test_collect_memory_snapshot_parses_linux_proc_status(monkeypatch):
    # No ``sys.platform`` pin: the only platform check lives inside
    # ``_read_proc_status``, which is replaced below — the subject here is
    # the /proc/self/status parser, which is host-independent.
    monkeypatch.setattr(
        mem_trim,
        "_read_proc_status",
        lambda: "Name:\tpython\nVmRSS:\t1234 kB\nRssAnon:\t567 kB\n",
    )
    monkeypatch.setattr(mem_trim.threading, "active_count", lambda: 9)

    assert mem_trim.collect_memory_snapshot(history_bytes=42) == {
        "rss_kib": 1234,
        "rss_anon_kib": 567,
        "thread_count": 9,
        "history_bytes": 42,
    }


def test_success_collects_then_trims(monkeypatch):
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="turn", cooldown_seconds=60) is True
    assert calls == ["gc", ("trim", 0)]
    assert mem_trim._last_trim_monotonic == 100.0


def test_collect_false_skips_gc_but_still_trims(monkeypatch):
    """Regression for issue #146375: collect=False must drop the full gc.collect() (the
    multi-second, GIL-holding call that stalls an in-process dashboard's event loop) while
    still asking the allocator to release free pages."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="post-compression", cooldown_seconds=60, collect=False) is True
    assert calls == [("trim", 0)]  # no "gc" entry


def test_collect_defaults_to_true_for_every_existing_caller(monkeypatch):
    """Callers that predate #146375 and never pass collect= must keep running the full
    collection -- this parameter is additive, not a behavior change for them."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="turn", cooldown_seconds=60) is True
    assert calls == ["gc", ("trim", 0)]


def test_cooldown_suppresses_repeated_collection(monkeypatch):
    collect = Mock()
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim.gc, "collect", collect)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 95.0)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(cooldown_seconds=60) is False
    collect.assert_not_called()
    trim.assert_not_called()
    assert mem_trim.trim_memory(force=True, cooldown_seconds=60) is True


def test_config_cooldown_controls_rate_limit(monkeypatch):
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 1.0)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {
            "context": {
                "memory_trim": {"enabled": True, "cooldown_seconds": 120.0}
            }
        },
    )

    assert mem_trim.trim_memory() is False
    trim.assert_not_called()




def test_libc_failure_is_fail_open_and_rate_limited(monkeypatch):
    trim = Mock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="test", cooldown_seconds=60) is False
    assert mem_trim._last_trim_monotonic == 100.0
    assert mem_trim.trim_memory(cooldown_seconds=60) is False
    assert trim.call_count == 1


def test_force_floor_coalesces_burst_closes(monkeypatch):
    """A delegate batch closes N child agents back-to-back, each forcing a
    trim — the short force floor must coalesce the burst instead of stacking
    N uncooled full gc.collect() passes in the same process."""
    collect = Mock()
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim.gc, "collect", collect)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 0.0, 1, 0.0))
    monkeypatch.setattr(
        mem_trim,
        "collect_memory_snapshot",
        lambda: {"rss_kib": 4096, "rss_anon_kib": 3072, "thread_count": 3},
    )
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)

    # t=100: first forced close runs.
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    assert mem_trim.trim_memory(force=True, reason="agent close") is True
    assert trim.call_count == 1

    # t=101..103: three more child closes inside the floor — all coalesced.
    for t in (101.0, 102.0, 103.0):
        monkeypatch.setattr(mem_trim.time, "monotonic", lambda t=t: t)
        assert mem_trim.trim_memory(force=True, reason="agent close") is False
    assert trim.call_count == 1, "burst closes must not stack forced trims"

    # t=106: past the floor — the parent's final close-trim still fires.
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 106.0)
    assert mem_trim.trim_memory(force=True, reason="agent close") is True
    assert trim.call_count == 2


def test_allocator_only_trim_does_not_suppress_a_forced_collection(monkeypatch):
    """An allocator-only housekeeping trim must not make a forced full collection right after it
    (agent-cache pressure eviction) return early inside the 5 s force floor."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(mem_trim, "_malloc_trim", lambda pad: 1)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 60.0, 1, 0.0))

    assert mem_trim.trim_memory(reason="housekeeping", collect=False) is True
    assert mem_trim.trim_memory(force=True, reason="agent_cache_pressure") is True
    assert calls == ["gc"]


class _Cycle:
    def __init__(self):
        self.me = self


@pytest.mark.parametrize("collect", ["pressure", "idle"])
def test_full_collections_free_garbage_that_was_frozen_alive_and_keep_the_heap_frozen(monkeypatch, collect):
    """An automatic collection never sees a frozen cycle again, so these two passes must (the idle one once enough
    was refrozen)."""
    import gc
    import weakref

    from agent.review_idle_queue import QUEUE

    monkeypatch.setattr(mem_trim, "_idle_collected_for", None)
    monkeypatch.setattr(QUEUE, "quiet_period", lambda: (mem_trim.IDLE_COLLECT_AFTER_SECONDS, 12.0))
    agent, settled = _Cycle(), _Cycle()
    closed = weakref.ref(agent)
    try:
        assert mem_trim.freeze_heap() > 0
        del agent
        gc.collect()
        assert closed() is not None, "frozen: out of reach of an ordinary collection"

        if collect == "pressure":
            mem_trim._last_trim_monotonic = 0.0
            mem_trim.trim_memory(force=True, reason="cache pressure")
        else:
            monkeypatch.setattr(mem_trim, "_refreeze_count", mem_trim.MAX_REFREEZES_BEFORE_THAW)
            mem_trim.trim_memory_when_idle(reason="idle")
        assert closed() is None
        assert not any(o is settled for o in gc.get_objects()), "the survivors are frozen again"
    finally:
        mem_trim.thaw_heap()
    assert any(o is settled for o in gc.get_objects())


def test_a_process_that_never_froze_is_never_frozen_by_a_trim():
    import gc

    live = _Cycle()
    mem_trim.trim_memory(force=True, reason="test")
    mem_trim.thaw_heap()
    assert any(o is live for o in gc.get_objects())
def test_collect_garbage_refreezes_on_exception(monkeypatch):
    """If gc.collect() raises while the heap is frozen, the finally block must keep freeze state consistent."""
    mem_trim.freeze_heap()
    try:
        assert gc.get_freeze_count() > 0

        def _boom(*_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(mem_trim.gc, "collect", _boom)
        with pytest.raises(RuntimeError, match="boom"):
            mem_trim._collect_garbage()
        assert mem_trim._heap_frozen is True
        assert gc.get_freeze_count() > 0
    finally:
        mem_trim.thaw_heap()
        assert gc.get_freeze_count() == 0


def test_thaw_heap_racing_collect_garbage_never_leaves_orphaned_freeze(monkeypatch):
    """Serializing _collect_garbage and thaw_heap prevents a TOCTOU orphaned freeze after shutdown."""
    mem_trim.freeze_heap()
    entered = threading.Event()
    release = threading.Event()
    real_collect = gc.collect

    def _blocking_collect(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return real_collect(*args, **kwargs)

    monkeypatch.setattr(mem_trim.gc, "collect", _blocking_collect)
    t_collect = threading.Thread(target=mem_trim._collect_garbage)
    t_collect.start()
    assert entered.wait(timeout=5)

    thaw_started = threading.Event()

    def _run_thaw():
        thaw_started.set()
        mem_trim.thaw_heap()

    t_thaw = threading.Thread(target=_run_thaw)
    t_thaw.start()
    assert thaw_started.wait(timeout=5)
    for _ in range(100):
        time.sleep(0)
    release.set()
    t_collect.join(timeout=5)
    t_thaw.join(timeout=5)

    assert mem_trim._heap_frozen is False
    assert gc.get_freeze_count() == 0


def test_reentrant_trim_memory_inside_finalizer_does_not_deadlock(monkeypatch):
    """A __del__ finalizer calling trim_memory() during our gc.collect() must return False without deadlocking."""
    reentrant_results = []

    class _Cycle:
        def __del__(self):
            reentrant_results.append(mem_trim.trim_memory(force=True, reason="from_finalizer", collect=False))

    a, b = _Cycle(), _Cycle()
    a.other = b
    b.other = a
    del a, b

    mem_trim._last_trim_monotonic = 0.0
    mem_trim._last_alloc_trim_monotonic = 0.0
    mem_trim.trim_memory(force=True, reason="outer", collect=True)
    assert reentrant_results and all(r is False for r in reentrant_results)


# -- a due thawing collection in a short gap between turns ----------------------------------------------------------

BASE_KIB = 1_000_000


@pytest.fixture
def frozen(monkeypatch):
    """A frozen heap on a settable clock, RSS and quiet period; ``passes`` lists the full collections as "is it a
    thawing one", ``trims`` the allocator trims. ``trimmed_kib`` is what RSS becomes once the allocator is asked."""
    from types import SimpleNamespace

    from agent import review_idle_queue

    queue = review_idle_queue.ReviewIdleQueue()
    state = SimpleNamespace(now=10_000.0, rss=BASE_KIB, trimmed_kib=None, passes=[], trims=[], queue=queue, grew=False)
    queue._now = lambda: state.now
    monkeypatch.setattr(review_idle_queue, "QUEUE", queue)
    monkeypatch.setattr(mem_trim, "time", SimpleNamespace(monotonic=lambda: state.now, perf_counter=time.perf_counter))
    monkeypatch.setattr(mem_trim, "collect_memory_snapshot", lambda: {"rss_kib": state.rss})
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 60.0, 1, 0.0))
    monkeypatch.setattr(mem_trim, "_idle_collected_for", None)
    monkeypatch.setattr(mem_trim, "_agent_closed_since_idle_collect", False)
    monkeypatch.setattr(mem_trim, "read_resident_pages", lambda *_: 0)  # not this whole pytest process, every time
    monkeypatch.setattr(mem_trim, "_unfrozen_heap_grew", lambda: state.grew)
    monkeypatch.setattr(mem_trim, "_settle_unfinished", False)

    def trim(_pad):
        state.trims.append(state.now)
        if state.trimmed_kib is not None:
            state.rss = state.trimmed_kib
        return 1

    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    mem_trim.freeze_heap()
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: state.passes.append(gc.get_freeze_count() == 0) or 0)

    def turn_ended(seconds_ago):
        queue.note_turn_started()
        queue.note_turn_finished()
        state.now += seconds_ago

    state.turn_ended = turn_ended
    yield state
    monkeypatch.undo()
    mem_trim.thaw_heap()


def _saturate(state, monkeypatch, bound):
    if bound == "count":
        monkeypatch.setattr(mem_trim, "_refreeze_count", mem_trim.MAX_REFREEZES_BEFORE_THAW)
    else:
        state.rss = BASE_KIB + mem_trim.FULL_THAW_RSS_DELTA_KIB


@pytest.mark.parametrize("caller", ["watchdog", "timer"])
@pytest.mark.parametrize("bound", ["count", "rss"])
def test_a_due_thaw_runs_in_a_short_gap_between_turns(frozen, monkeypatch, bound, caller):
    def ask():
        if caller == "watchdog":
            return mem_trim.maybe_thaw_when_quiet()
        mem_trim.trim_memory_when_idle(reason="housekeeping")
        return bool(frozen.passes)

    _saturate(frozen, monkeypatch, bound)
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS - 1)
    assert not ask() and frozen.passes == []
    frozen.now += 1
    assert ask() and frozen.passes == [True]
    assert gc.get_freeze_count() > 0 and not mem_trim._full_thaw_due()
    assert mem_trim.refreeze_unfrozen_heap(), "refreezing goes on from here"
    assert frozen.trims[-1] == frozen.now, "the pages it freed are returned even right after the trim before it"


def test_no_thaw_without_need_quiet_or_permission(frozen, monkeypatch):
    frozen.turn_ended(mem_trim.IDLE_COLLECT_AFTER_SECONDS)
    assert not mem_trim.maybe_thaw_when_quiet(), "nothing is due"
    _saturate(frozen, monkeypatch, "count")
    frozen.queue.note_turn_started()
    assert not mem_trim.maybe_thaw_when_quiet(), "a turn runs"
    frozen.queue.note_turn_finished()
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (False, 60.0, 1, 0.0))
    assert not mem_trim.maybe_thaw_when_quiet(), "switched off"
    assert frozen.passes == [] and frozen.trims == []


def test_free_pages_are_returned_before_a_thaw_is_paid_for(frozen, monkeypatch):
    _saturate(frozen, monkeypatch, "rss")
    frozen.trimmed_kib = BASE_KIB + mem_trim.FULL_THAW_RSS_DELTA_KIB - 1
    mem_trim._last_alloc_trim_monotonic = frozen.now  # another trim just ran: no reason to skip this one
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    assert not mem_trim.maybe_thaw_when_quiet()
    assert frozen.passes == [] and len(frozen.trims) == 1
    # RSS nudging back across the boundary within the pre-thaw floor neither loops malloc_trim nor thaws prematurely.
    frozen.rss = BASE_KIB + mem_trim.FULL_THAW_RSS_DELTA_KIB
    frozen.now += 1.0
    assert not mem_trim.maybe_thaw_when_quiet()
    assert frozen.passes == [] and len(frozen.trims) == 1
    frozen.rss = BASE_KIB + mem_trim.FULL_THAW_RSS_DELTA_KIB - 1
    assert mem_trim.refreeze_unfrozen_heap()


def test_a_large_steady_working_set_is_not_thawed_over_and_over(frozen, monkeypatch):
    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    assert mem_trim.maybe_thaw_when_quiet()
    trims = len(frozen.trims)

    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.IDLE_COLLECT_AFTER_SECONDS)
    assert not mem_trim.maybe_thaw_when_quiet() and len(frozen.trims) == trims
    mem_trim.trim_memory_when_idle(reason="housekeeping")
    assert frozen.passes == [True, False], "the ordinary idle collection still runs, without the thaw"
    frozen.now += mem_trim.FULL_THAW_MIN_INTERVAL_SECONDS
    assert mem_trim.maybe_thaw_when_quiet(), "the same quiet period, once the interval is over"
    assert frozen.passes == [True, False, True]


def test_the_idle_collection_is_not_repeated_after_a_thaw_in_the_same_quiet_period(frozen, monkeypatch):
    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    assert mem_trim.maybe_thaw_when_quiet()
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    mem_trim.trim_memory_when_idle(reason="housekeeping")
    assert frozen.passes == [True]


def test_two_threads_never_thaw_at_once(frozen, monkeypatch):
    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    for lock in (mem_trim._thaw_lock, mem_trim._gc_lock):
        with lock:  # someone else is at it: decline, do not wait
            assert not mem_trim.maybe_thaw_when_quiet()
    assert frozen.passes == []
    assert mem_trim.maybe_thaw_when_quiet()


def test_a_thaw_that_failed_is_not_retried_at_once(frozen, monkeypatch):
    def fail():
        raise RuntimeError("collector failed")

    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    monkeypatch.setattr(mem_trim.gc, "collect", fail)
    with pytest.raises(RuntimeError):
        mem_trim.maybe_thaw_when_quiet()
    assert not mem_trim.maybe_thaw_when_quiet()
    assert not mem_trim._thaw_lock.locked() and not mem_trim._gc_lock.locked()


def test_a_busy_refreeze_passes_the_soft_bound_but_never_the_hard_ones(frozen, monkeypatch):
    def busy():
        return mem_trim.refreeze_unfrozen_heap(require_quiet=False, allow_soft_rss_overage=True)

    frozen.queue.note_turn_started()
    frozen.rss = BASE_KIB + mem_trim.FULL_THAW_RSS_DELTA_KIB
    assert not mem_trim.refreeze_unfrozen_heap(require_quiet=False)
    assert busy() and mem_trim._full_thaw_due(), "the next gap still thaws"
    frozen.rss = BASE_KIB + mem_trim.FULL_THAW_RSS_HARD_DELTA_KIB - 1
    assert busy()
    frozen.rss += 1
    assert not busy()
    frozen.rss = BASE_KIB
    monkeypatch.setattr(mem_trim, "_refreeze_count", mem_trim.MAX_REFREEZES_BEFORE_THAW)
    assert not busy()


def test_a_thaw_fetches_the_heap_before_it_stops_every_thread(frozen, monkeypatch):
    order = []
    monkeypatch.setattr(mem_trim, "read_resident_pages",
                        lambda *_: order.append(("read", mem_trim._gc_lock.locked())) or 0)
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: order.append(("collect", mem_trim._gc_lock.locked())) or 0)
    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    assert mem_trim.maybe_thaw_when_quiet()
    assert order == [("read", False), ("collect", True)]


def test_a_turn_that_starts_during_the_fetch_puts_the_thaw_off(frozen, monkeypatch):
    def read(should_stop):
        assert not should_stop()
        frozen.queue.note_turn_started()
        assert should_stop()
        return 0

    monkeypatch.setattr(mem_trim, "read_resident_pages", read)
    _saturate(frozen, monkeypatch, "count")
    frozen.turn_ended(mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS)
    assert not mem_trim.maybe_thaw_when_quiet() and frozen.passes == []
    frozen.queue.note_turn_finished()
    frozen.now += mem_trim.THAW_IDLE_COLLECT_AFTER_SECONDS
    monkeypatch.setattr(mem_trim, "read_resident_pages", lambda *_: 0)
    assert mem_trim.maybe_thaw_when_quiet(), "still due in the next gap"


def test_a_quiet_process_freezes_what_it_gained_without_waiting_for_a_slow_collection(frozen):
    frozen.grew = True
    frozen.now += 2 * mem_trim.IDLE_COLLECT_AFTER_SECONDS
    frozen.turn_ended(mem_trim.IDLE_COLLECT_AFTER_SECONDS - 1)
    assert not mem_trim.maybe_thaw_when_quiet() and frozen.passes == [], "long since the freeze, not since the turn"
    frozen.now += 1
    assert mem_trim.maybe_thaw_when_quiet()
    assert frozen.passes == [False] and mem_trim.refreeze_status()[0] == 1, "the frozen part is left out"
    frozen.now += 1
    assert not mem_trim.maybe_thaw_when_quiet(), "not every second"
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    frozen.grew = False
    assert not mem_trim.maybe_thaw_when_quiet() and frozen.passes == [False], "nothing new to freeze"


def test_a_process_without_turns_settles_its_start_and_never_uses_up_its_refreezes(frozen):
    frozen.grew = True
    settled = 0
    for _ in range(2 * mem_trim.MAX_REFREEZES_BEFORE_THAW):
        frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
        settled += mem_trim.maybe_thaw_when_quiet()
    assert settled == 1 and frozen.passes == [False] and not mem_trim._full_thaw_due()


def test_the_timer_lane_freezes_too_when_it_comes_first(frozen):
    frozen.grew = True
    frozen.turn_ended(mem_trim.IDLE_COLLECT_AFTER_SECONDS)
    mem_trim.trim_memory_when_idle(reason="housekeeping")
    assert frozen.passes == [False] and mem_trim.refreeze_status()[0] == 1


def test_a_turn_that_beats_the_freeze_only_puts_it_off(frozen, monkeypatch):
    monkeypatch.setattr(mem_trim, "_unfrozen_heap_grew", lambda: frozen.grew or mem_trim._settle_unfinished)
    frozen.grew = True
    frozen.turn_ended(mem_trim.IDLE_COLLECT_AFTER_SECONDS)

    def collect():
        frozen.grew = False  # as the collector's own counters
        frozen.queue.note_turn_started()
        return 0

    with monkeypatch.context() as patched:
        patched.setattr(mem_trim.gc, "collect", collect)
        assert not mem_trim.maybe_thaw_when_quiet() and mem_trim.refreeze_status()[0] == 0
    frozen.queue.note_turn_finished()
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    assert mem_trim.maybe_thaw_when_quiet() and mem_trim.refreeze_status()[0] == 1


def test_a_process_is_not_settled_under_a_turn_or_against_the_config(frozen, monkeypatch):
    frozen.grew = True
    frozen.queue.note_turn_started()
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    assert not mem_trim.maybe_thaw_when_quiet()
    frozen.queue.note_turn_finished()
    frozen.now += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (False, 60.0, 1, 0.0))
    assert not mem_trim.maybe_thaw_when_quiet() and frozen.passes == []


def test_growth_is_read_from_the_collector(monkeypatch):
    monkeypatch.setattr(mem_trim, "_settle_unfinished", False)
    gc.disable()
    try:
        gc.collect()
        assert not mem_trim._unfrozen_heap_grew()
        gc.collect(1)
        assert mem_trim._unfrozen_heap_grew()
    finally:
        gc.enable()
