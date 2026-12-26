"""Shorter, rarer full garbage collections for the long-lived messaging gateway and its child daemons.

A full collection walks every container object with the GIL held, so it stops every thread for as long as the heap
is big: over a second on a busy gateway. Two process-wide settings under ``gateway`` in config.yaml, meant to be
used together:

* ``gc_freeze``: once startup has settled, the heap it built (modules, tool schemas, adapters) is hidden from
  automatic collections, which then walk only what was allocated since.
* ``gc_thresholds``: CPython holds a full collection back until the objects that survived since the last one reach
  a quarter of the heap it walks. Freezing shrinks that heap, so on its own it makes full collections shorter but
  more frequent; the raised third threshold spaces them out again.

A start builds that heap from nothing, so automatic collections during it walk everything again and again and free
next to nothing: ``pause_boot_gc`` turns them off until the freeze. After it, whatever live sessions keep is frozen
too (``refreeze_unfrozen_heap``) once an automatic full collection showed it had become slow to walk: between turns,
or under them when they overlap for so long that there is no between. A process that has been quiet for minutes does
not wait for that slow collection.

``hermes_cli.mem_trim``'s own thawing collections (a gap between turns once enough was refrozen, memory pressure)
still cover the frozen heap.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import gc
import logging
import threading
import time
from typing import Any

from utils.booleans import parse_bool as _coerce_bool
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.mem_trim import (
    collect_memory_snapshot, freeze_heap, maybe_thaw_when_quiet, refreeze_unfrozen_heap, thaw_heap)
from hermes_cli.route_metrics import GC_PAUSES

logger = logging.getLogger(__name__)

# CPython's own first two, so young garbage is collected as before; full collections need 5x the allocations.
DEFAULT_GC_THRESHOLDS = (2000, 10, 50)
_MAX_THRESHOLD = 1_000_000
# A start that hangs, or never reaches the freeze, must not run without a collector for longer than this.
MAX_BOOT_GC_PAUSE_SECONDS = 120.0

_active = False


def _nothing_paused() -> None:
    """The undo of a pause that never happened."""


_resume_boot_gc: Callable[[], None] = _nothing_paused


def pause_boot_gc(max_pause_seconds: float = MAX_BOOT_GC_PAUSE_SECONDS) -> Callable[[], None]:
    """Turn automatic collection off while a process starts; returns the undo, which may run more than once.

    ``start_gc_tuning`` undoes it after its freeze and a timer undoes it after ``max_pause_seconds``; the caller
    still undoes it on every other way out of the start. No-op when collection is already off.
    """
    global _resume_boot_gc
    if not gc.isenabled():
        return _nothing_paused
    lock = threading.Lock()  # held while pausing, so a timer that fires at once still resumes after the pause
    resumed = False

    def _resume() -> bool:
        nonlocal resumed
        with lock:
            if resumed:
                return False
            resumed = True
            gc.enable()
        timer.cancel()
        return True

    def _expire() -> None:
        if _resume():
            logger.warning("gc boot pause: the start did not finish within %.0f s; automatic collection is back on",
                           max_pause_seconds)

    timer = threading.Timer(max_pause_seconds, _expire)
    timer.daemon, timer.name = True, "boot-gc-pause-limit"
    with lock:
        timer.start()  # first: if no thread can start, the collector was never turned off
        gc.disable()

    def _undo() -> None:
        _resume()

    _resume_boot_gc = _undo
    return _undo


def resume_boot_gc() -> None:
    """Undo this process's ``pause_boot_gc``, if one is in force."""
    _resume_boot_gc()


def _parse_thresholds(value: Any) -> tuple[int, int, int]:
    if value is None:
        return DEFAULT_GC_THRESHOLDS
    # From 1: a first threshold of 0 would turn automatic collection off.
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(
            type(n) is int and 1 <= n <= _MAX_THRESHOLD for n in value):
        return value[0], value[1], value[2]
    logger.warning("Invalid gateway.gc_thresholds. Expected three whole numbers from 1 to %d. Falling back to %s.",
                   _MAX_THRESHOLD, list(DEFAULT_GC_THRESHOLDS))
    return DEFAULT_GC_THRESHOLDS


@dataclass(frozen=True)
class GCSettings:
    freeze: bool = True
    thresholds: tuple[int, int, int] = DEFAULT_GC_THRESHOLDS

    @classmethod
    def from_config(cls, gateway_section: Any) -> GCSettings:
        section = gateway_section if isinstance(gateway_section, dict) else {}
        return cls(freeze=_coerce_bool(section.get("gc_freeze"), True),
                   thresholds=_parse_thresholds(section.get("gc_thresholds")))


def _refreeze_under_turns() -> bool:
    return refreeze_unfrozen_heap(require_quiet=False, allow_soft_rss_overage=True)


def start_gc_tuning(settings: GCSettings, warmup: asyncio.Task | None = None, *,
                    log: logging.Logger = logger) -> Callable[[], None]:
    """Set the thresholds now and freeze the heap once ``warmup`` ends (now without one); returns the undo.

    Ends a ``pause_boot_gc`` at that same moment, freeze or not. Process-wide, so only the first caller tunes: until
    it is undone, another changes nothing and gets an undo that does nothing.
    """
    global _active
    if _active:
        return lambda: None
    _active = True
    undone = False
    stop_refreezing = _nothing_paused
    previous = gc.get_threshold()
    gc.set_threshold(*settings.thresholds)
    log.info("gc tuning: thresholds=%s (were %s) freeze=%s",
             list(gc.get_threshold()), list(previous), "on" if settings.freeze else "off")

    def _freeze() -> None:
        nonlocal stop_refreezing
        started = time.perf_counter()
        frozen = freeze_heap()
        log.info("gc freeze: frozen=%d duration_ms=%.1f rss_kib=%s",
                 frozen, (time.perf_counter() - started) * 1000, collect_memory_snapshot()["rss_kib"])
        stop_refreezing = GC_PAUSES.after_full_collection(
            refreeze_unfrozen_heap, busy_hook=_refreeze_under_turns, thaw_hook=maybe_thaw_when_quiet)

    def _settle(_warmup: asyncio.Task | None = None) -> None:
        # Undone or cancelled: the warm-up ended because the gateway is stopping.
        stopping = undone or (_warmup is not None and _warmup.cancelled())
        try:
            if settings.freeze and not stopping:
                _freeze()
        finally:
            # Not before: the first automatic collection would walk the whole heap the freeze is about to hide.
            resume_boot_gc()

    def _undo() -> None:
        global _active
        nonlocal undone
        if undone:
            return
        undone, _active = True, False
        stop_refreezing()
        gc.set_threshold(*previous)
        thaw_heap()
        resume_boot_gc()

    try:
        if warmup is None:
            _settle()
        else:
            warmup.add_done_callback(_settle)
    except BaseException:
        _undo()
        raise
    return _undo


def tune_child_gc(log: logging.Logger = logger) -> Callable[[], None]:
    """Tune a gateway child daemon (compute host, read plane) under the gateway's own settings; returns the undo.

    Call it once its imports are done and before it serves."""
    from hermes_cli.config import load_config_readonly
    try:
        settings = GCSettings.from_config(load_config_readonly().get("gateway"))
    except ConfigBackendUnavailable as exc:  # a SystemExit: this is no reason for a daemon to die at its start
        log.warning("gc tuning skipped, config is unavailable: %s", exc)
        resume_boot_gc()
        return _nothing_paused
    return start_gc_tuning(settings, log=log)


def tune_gateway_gc(runner, *, idle_exit: bool = False) -> None:
    """Tune this process for ``runner``, whose dashboard mount is the last import-heavy step of a start.

    A client's own idle-exit gateway is short-lived: it only gets its collector back."""
    if idle_exit:
        resume_boot_gc()
        return
    from gateway.run import _load_gateway_config
    from hermes_constants import get_hermes_home
    runner._undo_gc_tuning = start_gc_tuning(
        GCSettings.from_config(_load_gateway_config(get_hermes_home() / "config.yaml").get("gateway")),
        getattr(runner, "_gateway_dashboard_warmup", None))


def restore_gateway_gc(runner) -> None:
    """Undo ``tune_gateway_gc``; no-op for a runner that was never tuned."""
    undo = getattr(runner, "_undo_gc_tuning", None)
    if undo is not None:
        undo()
