"""The gateway hides its settled heap from automatic garbage collections and spaces the full ones out.

``gc.get_objects()`` lists what a collection would walk, so an object missing from it is frozen.
"""
import asyncio
import gc
import logging
import threading
import weakref

import pytest

from gateway import gc_tuning
from gateway.gc_tuning import DEFAULT_GC_THRESHOLDS, GCSettings, start_gc_tuning
from hermes_cli import mem_trim
from tests.waiting import async_wait_until


class Node:
    """Something the collector tracks; ``other`` closes a reference cycle."""

    other = None


def walked(obj) -> bool:
    return any(o is obj for o in gc.get_objects())


@pytest.fixture(autouse=True)
def _collector():
    """Every test gets, and leaves, this process's own collector settings."""
    before = gc.get_threshold()
    yield
    mem_trim.thaw_heap()
    gc.set_threshold(*before)
    gc_tuning._active = False


def test_freezes_the_heap_and_the_undo_restores_everything():
    before, settled = gc.get_threshold(), Node()
    undo = start_gc_tuning(GCSettings(thresholds=(3000, 11, 60)))
    later = Node()
    assert gc.get_threshold() == (3000, 11, 60)
    assert not walked(settled) and walked(later)

    undo()
    assert gc.get_threshold() == before
    assert walked(settled)


def test_garbage_present_at_startup_is_freed_not_frozen():
    node = Node()
    node.other = node
    gone = weakref.ref(node)
    del node
    start_gc_tuning(GCSettings())
    assert gone() is None


@pytest.mark.parametrize("off", [False, "false", "off", "no", 0])
def test_freeze_opt_out_still_applies_the_thresholds(off):
    settled = Node()
    start_gc_tuning(GCSettings.from_config({"gc_freeze": off, "gc_thresholds": [3000, 11, 60]}))
    assert walked(settled)
    assert gc.get_threshold() == (3000, 11, 60)


@pytest.mark.parametrize("section", [None, {}, "nonsense", {"gc_freeze": None, "gc_thresholds": None}])
def test_unset_settings_use_the_defaults_quietly(section, caplog):
    assert GCSettings.from_config(section) == GCSettings(freeze=True, thresholds=DEFAULT_GC_THRESHOLDS)
    assert not caplog.records


def test_the_documented_config_defaults_are_the_ones_in_force():
    from hermes_cli.config import DEFAULT_CONFIG  # the gateway reads raw YAML, never this dict
    assert GCSettings.from_config(DEFAULT_CONFIG["gateway"]) == GCSettings()


@pytest.mark.parametrize("value", [
    [0, 10, 50],  # would turn collection off
    [2000, 10, 0], [-1, 10, 50], [2000, 10], [2000, 10, 50, 1], [], 2000, "2000,10,50", {"gen2": 50},
    [2000, 10, "50"], [2000, 10, 50.0], [True, 10, 50], [2000, 10, None], [2000, 10, 2**40],
])
def test_invalid_thresholds_fall_back_with_a_warning(value, caplog):
    start_gc_tuning(GCSettings.from_config({"gc_freeze": False, "gc_thresholds": value}))
    assert gc.get_threshold() == DEFAULT_GC_THRESHOLDS
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "gateway.gc_thresholds" in warnings[0]


def test_only_the_first_caller_tunes_until_it_is_undone():
    before, settled = gc.get_threshold(), Node()
    undo = start_gc_tuning(GCSettings(thresholds=(3000, 11, 60)))
    second_undo = start_gc_tuning(GCSettings(thresholds=(4000, 12, 70)))
    second_undo()
    assert gc.get_threshold() == (3000, 11, 60) and not walked(settled)

    undo()
    again = start_gc_tuning(GCSettings(freeze=False, thresholds=(5000, 13, 80)))
    undo()  # a repeated undo must not take the next caller's settings
    assert gc.get_threshold() == (5000, 13, 80)
    again()
    assert gc.get_threshold() == before


@pytest.mark.asyncio
async def test_the_freeze_waits_for_the_warm_up():
    release, loaded = asyncio.Event(), []

    async def warm():
        await release.wait()
        loaded.append(Node())

    warmup = asyncio.create_task(warm())
    settled = Node()
    start_gc_tuning(GCSettings(thresholds=(3000, 11, 60)), warmup)
    assert gc.get_threshold() == (3000, 11, 60)
    await asyncio.sleep(0)
    assert walked(settled)
    release.set()
    await async_wait_until(lambda: not walked(settled), what="heap frozen")
    assert not walked(loaded[0]), "what the warm-up loaded is part of the settled heap"


@pytest.mark.asyncio
async def test_a_warm_up_that_ends_after_the_undo_freezes_nothing():
    release = asyncio.Event()
    warmup, settled = asyncio.create_task(release.wait()), Node()
    undo = start_gc_tuning(GCSettings(), warmup)
    undo()
    release.set()
    await warmup
    await asyncio.sleep(0)
    assert walked(settled)


def test_startup_logs_what_an_operator_compares(caplog):
    with caplog.at_level(logging.INFO, logger="gateway.gc_tuning"):
        start_gc_tuning(GCSettings(thresholds=(3000, 11, 60)))
    tuning, freeze = (r.getMessage() for r in caplog.records)
    assert tuning.startswith("gc tuning: thresholds=[3000, 11, 60] (were [") and tuning.endswith("freeze=on")
    fields = dict(part.split("=") for part in freeze.removeprefix("gc freeze: ").split())
    assert int(fields["frozen"]) > 0 and float(fields["duration_ms"]) >= 0 and "rss_kib" in fields


async def _run_gateway(monkeypatch, *, idle_exit=False, observe):
    """Drive the real ``start_gateway`` with a real runner; ``observe`` runs where it would serve."""
    from gateway import run_bootstrap, run_runtime
    from gateway.config import GatewayConfig
    from hermes_constants import get_hermes_home

    get_hermes_home().chmod(0o700)
    stopped = threading.Event()

    def start_owned_threads(_runner):
        threads = [threading.Thread(target=stopped.wait, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        return stopped, None, *threads

    monkeypatch.setattr(run_bootstrap, "_start_gateway_start_cron_and_housekeeping", start_owned_threads)
    monkeypatch.setattr(run_runtime, "wait_gateway_runtime", observe)
    try:
        await asyncio.wait_for(run_bootstrap.start_gateway(GatewayConfig(), idle_exit=idle_exit), 120)
    finally:
        stopped.set()


@pytest.mark.asyncio
async def test_a_served_gateway_is_tuned_from_config_and_leaves_no_trace(monkeypatch):
    from hermes_constants import get_hermes_home
    (get_hermes_home() / "config.yaml").write_text("gateway:\n  gc_thresholds: [3000, 11, 60]\n", encoding="utf-8")
    before, settled, seen = gc.get_threshold(), Node(), {}

    async def serving(runner):
        seen["thresholds"] = gc.get_threshold()
        await async_wait_until(lambda: not walked(settled), timeout=60, what="heap frozen after the dashboard mount")
        seen["dashboard"] = runner.session_api.app.loaded

    await _run_gateway(monkeypatch, observe=serving)
    assert seen == {"thresholds": (3000, 11, 60), "dashboard": True}
    assert gc.get_threshold() == before and walked(settled)


@pytest.mark.asyncio
async def test_a_clients_own_idle_exit_gateway_is_left_alone(monkeypatch):
    before, settled, seen = gc.get_threshold(), Node(), {}

    async def serving(_runner):
        seen.update(thresholds=gc.get_threshold(), walked=walked(settled))

    await _run_gateway(monkeypatch, idle_exit=True, observe=serving)
    assert seen == {"thresholds": before, "walked": True}
def test_gc_tuning_is_preloaded_in_stop_path_modules():
    from gateway.run_bootstrap import STOP_PATH_MODULES

    assert "gateway.gc_tuning" in STOP_PATH_MODULES


def test_sync_freeze_base_exception_undoes_tuning(monkeypatch):
    import gateway.gc_tuning as gc_tuning

    before = gc.get_threshold()

    def _interrupt():
        raise KeyboardInterrupt()

    monkeypatch.setattr(gc_tuning, "freeze_heap", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        gc_tuning.start_gc_tuning(gc_tuning.GCSettings(freeze=True, thresholds=(2000, 10, 50)))

    assert gc_tuning._active is False
    assert gc.get_threshold() == before
    assert gc.get_freeze_count() == 0
