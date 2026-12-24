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
