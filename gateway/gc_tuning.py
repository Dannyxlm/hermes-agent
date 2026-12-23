"""Shorter, rarer full garbage collections for the long-lived messaging gateway.

A full collection walks every container object with the GIL held, so it stops every thread for as long as the heap
is big: over a second on a busy gateway. Two process-wide settings under ``gateway`` in config.yaml, meant to be
used together:

* ``gc_freeze``: once startup has settled, the heap it built (modules, tool schemas, adapters) is hidden from
  automatic collections, which then walk only what was allocated since.
* ``gc_thresholds``: CPython holds a full collection back until the objects that survived since the last one reach
  a quarter of the heap it walks. Freezing shrinks that heap, so on its own it makes full collections shorter but
  more frequent; the raised third threshold spaces them out again.

``hermes_cli.mem_trim``'s own full collections (idle, memory pressure) still cover the frozen heap.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import gc
import logging
import time
from typing import Any

from gateway.config import _coerce_bool
from hermes_cli.mem_trim import collect_memory_snapshot, freeze_heap, thaw_heap

logger = logging.getLogger(__name__)

# CPython's own first two, so young garbage is collected as before; full collections need 5x the allocations.
DEFAULT_GC_THRESHOLDS = (2000, 10, 50)
_MAX_THRESHOLD = 1_000_000

_active = False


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


def start_gc_tuning(settings: GCSettings, warmup: asyncio.Task | None = None) -> Callable[[], None]:
    """Set the thresholds now and freeze the heap once ``warmup`` ends (now without one); returns the undo.

    Process-wide, so only the first caller tunes: until it is undone, another changes nothing and gets an undo that
    does nothing.
    """
    global _active
    if _active:
        return lambda: None
    _active = True
    undone = False
    previous = gc.get_threshold()
    gc.set_threshold(*settings.thresholds)
    logger.info("gc tuning: thresholds=%s (were %s) freeze=%s",
                list(gc.get_threshold()), list(previous), "on" if settings.freeze else "off")

    def _freeze(_warmup: asyncio.Task | None = None) -> None:
        if undone or (_warmup is not None and _warmup.cancelled()):  # the warm-up ended because the gateway is stopping
            return
        started = time.perf_counter()
        frozen = freeze_heap()
        logger.info("gc freeze: frozen=%d duration_ms=%.1f rss_kib=%s",
                    frozen, (time.perf_counter() - started) * 1000, collect_memory_snapshot()["rss_kib"])

    def _undo() -> None:
        global _active
        nonlocal undone
        if undone:
            return
        undone, _active = True, False
        gc.set_threshold(*previous)
        thaw_heap()

    if settings.freeze:
        try:
            if warmup is None:
                _freeze()
            else:
                warmup.add_done_callback(_freeze)
        except BaseException:
            _undo()
            raise
    return _undo


def tune_gateway_gc(runner) -> None:
    """Tune this process for ``runner``, whose dashboard mount is the last import-heavy step of a start."""
    from gateway.run import _load_gateway_config
    runner._undo_gc_tuning = start_gc_tuning(
        GCSettings.from_config(_load_gateway_config().get("gateway")),
        getattr(runner, "_gateway_dashboard_warmup", None))


def restore_gateway_gc(runner) -> None:
    """Undo ``tune_gateway_gc``; no-op for a runner that was never tuned."""
    undo = getattr(runner, "_undo_gc_tuning", None)
    if undo is not None:
        undo()
