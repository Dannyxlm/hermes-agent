"""Rate-limited heap release for long-lived Hermes gateway processes.

On Linux/glibc, ``malloc_trim(0)`` can return pages from freed Python/C allocations to the OS. Every
platform runs the rate-limited ``gc.collect()``; only the page release is glibc-only. Behavior is configured
under ``context.memory_trim`` in ``config.yaml``.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import platform
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hermes_cli.resident_pages import read_resident_pages

logger = logging.getLogger(__name__)

_DEFAULT_COOLDOWN_SECONDS = 60.0
_DEFAULT_LOG_EVERY_N = 1
_DEFAULT_INFO_LOG_MIN_DELTA_MB = 0.0
# Even forced trims honor a short floor: AIAgent.close() forces a trim, and delegate
# batches close N child subagents back-to-back in the SAME process — without a floor
# that stacks N+1 uncooled full gc.collect() passes (50-500ms each in a large gateway
# process). 5s coalesces the burst while keeping the parent's final close-trim effective.
_FORCE_FLOOR_SECONDS = 5.0
_trim_lock = threading.Lock()
_last_trim_monotonic = 0.0
# ``_last_trim_monotonic`` stamps collecting trims only, so an allocator-only trim (housekeeping tick, agent
# close) never pushes a later forced collection (cache-pressure eviction) inside its floor.
_last_alloc_trim_monotonic = 0.0
_probe_done = False
_malloc_trim: Callable[[int], int] | None = None
_trim_call_count = 0
# Threads inside one of this module's own full collections. A GC callback reads it, so it is a plain set:
# add, discard and lookup are each atomic, and a lookup allocates nothing.
_collecting_threads: set[int] = set()
# Serializes ``_heap_frozen`` transitions and full collections (thaw -> collect -> refreeze) across threads.
# Lock ordering is strictly ``_trim_lock -> _gc_lock``; ``trim_memory`` skips re-entrant calls from GC finalizers.
_gc_lock = threading.Lock()
# This process keeps its settled heap in the collector's permanent generation (``freeze_heap``). A flag, because
# ``gc.get_freeze_count()`` walks every frozen object to count it.
_heap_frozen = False
# ``refreeze_unfrozen_heap`` hides survivors without collecting, so a cycle that dies afterwards stays until the next
# full thaw. These two bounds are how much of that may build up before a thawing collection is due.
MAX_REFREEZES_BEFORE_THAW = 48
FULL_THAW_RSS_DELTA_KIB = 512 * 1024
# How far RSS may grow while refreezing still goes on under turns that never pause: the thaw is due from the bound
# above, but a gateway that cannot take it yet must not go back to walking everything allocated since the freeze.
FULL_THAW_RSS_HARD_DELTA_KIB = 1024 * 1024
# The same for the count: about a day of turns without a 20 s pause, at the 12 to 17 refreezes an hour a busy gateway
# makes. Counted as well as measured, because frozen garbage that was swapped out no longer shows in RSS.
MAX_REFREEZES_UNDER_TURNS = 8 * MAX_REFREEZES_BEFORE_THAW
# A thawing collection stops every thread for seconds on a big heap. A process whose working set simply is that much
# larger than after its last one would otherwise pay for it at every short gap between turns.
FULL_THAW_MIN_INTERVAL_SECONDS = 600.0
_PRE_THAW_TRIM_FLOOR_SECONDS = 30.0
_last_full_thaw_monotonic = 0.0  # end of the last thawing collection; 0.0 when there was none since the freeze
_last_pre_thaw_trim_monotonic = 0.0
_settled_monotonic = 0.0  # when ``_settle_when_quiet`` last ran, or the heap was frozen
_settle_unfinished = False  # the last ``_settle`` collected but could not freeze
_refreeze_count = 0  # since the last thawing collection
_full_thaw_rss_kib: int | None = None  # RSS right after that collection; None before the first and off Linux
_last_refreeze_rss_kib: int | None = None


def _collect_garbage_locked(thaw: bool = True) -> int:
    """Run ``gc.collect()`` with ``_gc_lock`` held; ``thaw`` includes a frozen heap, refrozen atomically."""
    global _refreeze_count, _full_thaw_rss_kib, _last_full_thaw_monotonic
    ident = threading.get_ident()
    thaw = thaw and _heap_frozen
    _collecting_threads.add(ident)
    try:
        if thaw:
            gc.unfreeze()
        try:
            collected = gc.collect()
        finally:
            if thaw:
                gc.freeze()
                _last_full_thaw_monotonic = time.monotonic()  # also when it failed: that is no reason to retry at once
    finally:
        _collecting_threads.discard(ident)
    if thaw:
        _refreeze_count, _full_thaw_rss_kib = 0, collect_memory_snapshot()["rss_kib"]
    return collected


def _collect_garbage(*, thaw: bool = True) -> int:
    """``gc.collect()``, attributable: ``collecting_on_this_thread`` is true while it runs.

    A frozen heap is thawed for the pass and frozen again after it. Automatic collections skip frozen objects, so
    this module's thawing collections are what still frees a cycle that was alive when it was frozen.
    ``thaw=False`` leaves the frozen heap out: it costs what was allocated since, not the whole heap.
    """
    with _gc_lock:
        return _collect_garbage_locked(thaw)


def freeze_heap() -> int:
    """Collect, then hide every surviving object from automatic collections; returns how many are frozen.

    Costs one full collection plus the count. Calling it again also freezes what was allocated since.
    """
    global _heap_frozen, _last_full_thaw_monotonic, _last_pre_thaw_trim_monotonic, _settled_monotonic
    with _gc_lock:
        _heap_frozen = True
        _collect_garbage_locked()
        _last_full_thaw_monotonic = 0.0  # the start's own collection does not hold back the first thaw
        _last_pre_thaw_trim_monotonic = 0.0
        _settled_monotonic = time.monotonic()
        return gc.get_freeze_count()


def thaw_heap() -> None:
    """Undo ``freeze_heap``: automatic collections see the whole heap again. No-op when nothing is frozen."""
    global _heap_frozen, _refreeze_count, _full_thaw_rss_kib, _last_full_thaw_monotonic, _last_pre_thaw_trim_monotonic
    with _gc_lock:
        if _heap_frozen:
            _heap_frozen, _last_full_thaw_monotonic, _last_pre_thaw_trim_monotonic = False, 0.0, 0.0
            _refreeze_count, _full_thaw_rss_kib = 0, None
            gc.unfreeze()


def _rss_grown(rss_kib: int | None, delta_kib: int) -> bool:
    """Whether RSS grew by ``delta_kib`` since the last thawing collection. Unknown reads as no."""
    return (rss_kib is not None and _full_thaw_rss_kib is not None
            and rss_kib - _full_thaw_rss_kib >= delta_kib)


def _full_thaw_due() -> bool:
    """Whether refreezing has hidden enough that only a thawing collection can give the memory back."""
    return _heap_frozen and (_refreeze_count >= MAX_REFREEZES_BEFORE_THAW
                             or _rss_grown(collect_memory_snapshot()["rss_kib"], FULL_THAW_RSS_DELTA_KIB))


def _full_thaw_cooled_down() -> bool:
    return (_last_full_thaw_monotonic == 0.0
            or time.monotonic() - _last_full_thaw_monotonic >= FULL_THAW_MIN_INTERVAL_SECONDS)


def _turn_running() -> bool:
    """Whether an agent turn is executing in this process right now.

    Not ``QUEUE.quiet_period()``: its ``(0.0, None)`` also means "no turn has finished yet", which is every process
    before its first turn and a process that never runs one (the read plane).
    """
    from agent.review_idle_queue import QUEUE
    return QUEUE._live_turns > 0


def refreeze_unfrozen_heap(*, require_quiet: bool = True, allow_soft_overage: bool = False) -> bool:
    """Also freeze what survived since the heap was frozen; True when it did.

    ``gc.freeze()`` alone only relinks the generations (about 0.003 ms whatever the heap size), so automatic full
    collections stay as short as they were right after startup instead of growing with every live session. It hides
    garbage along with the survivors, hence the bounds above, and ``require_quiet``: a running turn's temporaries
    are not survivors. False without waiting when the heap is not frozen, a turn runs, a bound is reached or
    another thread is collecting.

    ``require_quiet=False, allow_soft_overage=True`` is for turns that overlap without a pause: a frozen
    temporary is still freed by reference counting when its turn drops it, only a cycle waits for the next thaw.
    It goes on up to ``FULL_THAW_RSS_HARD_DELTA_KIB`` and ``MAX_REFREEZES_UNDER_TURNS`` while the thaw stays due.
    """
    global _refreeze_count, _last_refreeze_rss_kib
    max_count = MAX_REFREEZES_UNDER_TURNS if allow_soft_overage else MAX_REFREEZES_BEFORE_THAW
    if not _heap_frozen or _refreeze_count >= max_count or (require_quiet and _turn_running()):
        return False
    rss_kib = collect_memory_snapshot()["rss_kib"]
    bound_kib = FULL_THAW_RSS_HARD_DELTA_KIB if allow_soft_overage else FULL_THAW_RSS_DELTA_KIB
    if _rss_grown(rss_kib, bound_kib) or not _gc_lock.acquire(blocking=False):
        return False
    try:
        if not _heap_frozen:  # thawed for good while this looked at the process
            return False
        gc.freeze()
        _refreeze_count += 1
        _last_refreeze_rss_kib = rss_kib
        return True
    finally:
        _gc_lock.release()


def refreeze_status() -> tuple[int, int | None]:
    """``(refreezes since the last thawing collection, RSS in KiB at the latest one)``, for the refreeze log line."""
    return _refreeze_count, _last_refreeze_rss_kib


def collecting_on_this_thread() -> bool:
    """Whether the collection running on this thread is one this module asked for. Safe in a GC callback."""
    return threading.get_ident() in _collecting_threads


def _config_settings() -> tuple[bool, float, int, float]:
    """Return fail-open ``(enabled, cooldown, log_every_n, info_log_min_delta_mb)`` from config."""
    settings: Any = None
    try:
        # Read-only, no-deepcopy variant: this runs on EVERY trim attempt (before the
        # cooldown check), and a full-config deepcopy per attempt is exactly the
        # allocator garbage this module exists to release.
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
        context = config.get("context") if isinstance(config, dict) else None
        settings = context.get("memory_trim") if isinstance(context, dict) else None
    except Exception:
        pass
    if not isinstance(settings, dict):
        settings = {}
    enabled = settings["enabled"] if isinstance(settings.get("enabled"), bool) else True
    return (
        enabled,
        _cooldown_seconds(settings.get("cooldown_seconds")),
        _coerce(settings.get("log_every_n"), _DEFAULT_LOG_EVERY_N, int, 1),
        _coerce(settings.get("info_log_min_delta_mb"), _DEFAULT_INFO_LOG_MIN_DELTA_MB, float, 0.0))


def _coerce(value: Any, default, cast, floor):
    """``cast(value)`` clamped to ``floor``; bools and unparseable values fall back to ``default``."""
    if isinstance(value, bool):
        return default
    try:
        return max(floor, cast(value))
    except (TypeError, ValueError):
        return default


def _cooldown_seconds(value: Any) -> float:
    return _coerce(value, _DEFAULT_COOLDOWN_SECONDS, float, 0.0)


def _read_proc_status() -> str | None:
    """Read Linux process status without making non-Linux callers special-case."""
    if sys.platform != "linux":
        return None
    try:
        return Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None


def collect_memory_snapshot(history_bytes: int | None = None) -> dict[str, int | None]:
    """Lightweight process-memory telemetry for trim logs and canaries.

    ``VmRSS`` / ``RssAnon`` are Linux-only best effort; deliberately psutil-free.
    """
    snapshot: dict[str, int | None] = {
        "rss_kib": None, "rss_anon_kib": None, "thread_count": threading.active_count()}
    status = _read_proc_status()
    if status:
        for line in status.splitlines():
            key, separator, raw_value = line.partition(":")
            if not separator or key not in {"VmRSS", "RssAnon"}:
                continue
            value = raw_value.strip().split(maxsplit=1)
            if value and value[0].isdigit():
                snapshot["rss_kib" if key == "VmRSS" else "rss_anon_kib"] = int(value[0])
    if isinstance(history_bytes, int) and history_bytes >= 0:
        snapshot["history_bytes"] = history_bytes
    return snapshot


def _should_log_trim(
    *, force: bool, log_every_n: int, call_count: int, before: dict[str, int | None],
    after: dict[str, int | None], info_log_min_delta_mb: float) -> bool:
    # Called only after malloc_trim reported success; a forced successful trim is an
    # explicit observability event regardless of RSS.
    if force:
        return True
    if call_count % log_every_n:
        return False
    before_rss = before.get("rss_kib")
    after_rss = after.get("rss_kib")
    if before_rss is None or after_rss is None:
        return True
    return abs(after_rss - before_rss) >= info_log_min_delta_mb * 1024


def _probe_glibc_malloc_trim() -> Callable[[int], int] | None:
    """Resolve glibc's malloc_trim once; return None on unsupported systems."""
    global _malloc_trim, _probe_done
    if _probe_done:
        return _malloc_trim
    _probe_done = True
    if sys.platform != "linux":
        return None
    try:
        if platform.libc_ver()[0].lower() != "glibc":
            return None
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        _malloc_trim = trim
    except Exception as exc:
        logger.debug("malloc_trim unavailable: %s", exc)
    return _malloc_trim


def trim_memory(
    *, force: bool = False, reason: str = "", cooldown_seconds: float | None = None,
    collect: bool = True) -> bool:
    """Collect cycles and ask glibc to release free heap pages.

    Returns ``True`` only when ``malloc_trim(0)`` ran and reported success. Unsupported allocators,
    the config kill switch, cooldown suppression, and all runtime errors return ``False`` without
    affecting the caller.

    ``collect=False`` drops the forced full ``gc.collect()`` and only asks the allocator to return
    already-free pages. Every call site on a busy path of a long-lived process passes it (gateway
    housekeeping tick, agent close, TUI turn completion, post-compression): a full collection walks
    the whole shared heap with the GIL held, 250-750 ms on a multi-million-object gateway, freezing
    every thread (adapters, streams, API requests) while it runs. Most of what those paths free goes
    by reference counting; cycles wait for ``trim_memory_when_idle``, the timer lanes' one full
    collection per quiet period. The forced collection otherwise stays only where memory is the
    emergency (agent-cache pressure eviction) or the process is single-session (slash worker).
    """
    # Never re-enter trim_memory from a __del__ finalizer running inside our own gc.collect();
    # avoids both single-thread _trim_lock self-deadlock and _gc_lock -> _trim_lock inversion.
    if collecting_on_this_thread():
        return False
    enabled, configured_cooldown, log_every_n, info_log_min_delta_mb = _config_settings()
    if not enabled:
        return False

    global _last_trim_monotonic, _last_alloc_trim_monotonic, _trim_call_count
    with _trim_lock:
        trim = _probe_glibc_malloc_trim()
        now = time.monotonic()
        cooldown = configured_cooldown if cooldown_seconds is None else _cooldown_seconds(cooldown_seconds)
        last = _last_trim_monotonic if collect else max(_last_trim_monotonic, _last_alloc_trim_monotonic)
        if last and now - last < (_FORCE_FLOOR_SECONDS if force else cooldown):
            return False
        # Record the attempt before calling into libc so repeated failures do not
        # turn every turn boundary into an expensive full collection.
        _last_alloc_trim_monotonic = now
        if collect:
            _last_trim_monotonic = now
        try:
            before = collect_memory_snapshot()
            started = time.perf_counter()
            if collect:
                _collect_garbage()
            # Cycle collection is allocator-independent; only the page release needs glibc.
            trim_result = trim(0) if trim is not None else 0
            released = bool(trim_result)
            after = collect_memory_snapshot()
            duration_ms = (time.perf_counter() - started) * 1000
            _trim_call_count += 1
            if released and _should_log_trim(
                force=force, log_every_n=log_every_n, call_count=_trim_call_count,
                before=before, after=after, info_log_min_delta_mb=info_log_min_delta_mb):
                logger.info(
                    "memory trim: reason=%s malloc_trim=%s collected=%s rss_kib=%s->%s "
                    "rss_anon_kib=%s->%s threads=%s duration_ms=%.1f",
                    reason or "cleanup", trim_result, collect,
                    before.get("rss_kib"), after.get("rss_kib"),
                    before.get("rss_anon_kib"), after.get("rss_anon_kib"),
                    after.get("thread_count"), duration_ms)
            return released
        except Exception as exc:
            logger.warning(
                "memory trim failed after %s: %s: %s", reason or "cleanup", type(exc).__name__, exc)
            return False


# A gateway that has been turn-free this long has nobody waiting on it, so the full collection the busy-path
# trims skip can run here without freezing anyone. Python 3.14's incremental collector advances only on new
# allocations, so a quiet process otherwise keeps closed agents' reference cycles (and their pages) forever.
IDLE_COLLECT_AFTER_SECONDS = 300.0
# A gateway with chats and crons may not see that for hours. Once a thawing collection is due, every full collection
# until then is a stall in the middle of somebody's turn, so a short gap between turns has to do.
THAW_IDLE_COLLECT_AFTER_SECONDS = 20.0
_thaw_lock = threading.Lock()  # taken before _trim_lock and _gc_lock, and never waited for
_idle_collect_lock = threading.Lock()
_idle_collected_for: float | None = None  # quiet-period stamp the last idle collection covered
_agent_closed_since_idle_collect = False


def freeze_boot_heap(*, reason: str) -> int:
    """Once a long-lived process finished booting: one full collection, then ``gc.freeze()`` the heap that is
    left (modules, config, adapters, pools) so every later full collection scans only what was allocated after
    boot (#153727). A gateway's idle full collection otherwise walks the whole multi-profile heap with the GIL
    held: 4-12 s on a 9-15 profile macOS host, long enough for the liveness watchdog to exit it while platform
    adapters still poll. Objects frozen here are still freed by reference counting; only a reference cycle
    among them that becomes garbage later stays (boot-time objects are the process's own, kept for its life).
    Off with ``context.memory_trim.enabled: false``, like the idle collection itself. Returns objects frozen."""
    if not _config_settings()[0]:
        return 0
    started = time.perf_counter()
    frozen = freeze_heap()
    logger.info("boot heap frozen: reason=%s objects=%d duration_ms=%.1f", reason, frozen,
                (time.perf_counter() - started) * 1000)
    return frozen


def note_agent_closed() -> None:
    """A closed agent may leave reference cycles: re-arm the idle collection even within one quiet period."""
    global _agent_closed_since_idle_collect
    _agent_closed_since_idle_collect = True


def _thaw_when_quiet(quiet_for: float, quiet_since: float | None, reason: str) -> bool | None:
    """Run the thawing collection if it is due and this quiet period allows it: None when it did not run, else
    whether the allocator gave pages back after it. Never overlaps another thaw or waits for an in-flight collection."""
    global _full_thaw_rss_kib, _idle_collected_for, _agent_closed_since_idle_collect, _last_pre_thaw_trim_monotonic
    # Cheapest first: a watchdog asks this all day long.
    if quiet_since is None or quiet_for < THAW_IDLE_COLLECT_AFTER_SECONDS or not _full_thaw_cooled_down():
        return None
    if not _full_thaw_due() or not _config_settings()[0] or not _thaw_lock.acquire(blocking=False):
        return None
    try:
        if _refreeze_count < MAX_REFREEZES_BEFORE_THAW:
            # Only RSS asks for it, and much of that may be free pages the allocator still holds. Returning those
            # is far cheaper than walking the heap. Rate-limited separately so RSS hovering at the boundary does not
            # loop malloc_trim once a second on the watchdog thread (or bypass the trim into a premature thaw).
            now = time.monotonic()
            if (_last_pre_thaw_trim_monotonic != 0.0
                    and now - _last_pre_thaw_trim_monotonic < _PRE_THAW_TRIM_FLOOR_SECONDS):
                return None
            _last_pre_thaw_trim_monotonic = now
            trim_memory(reason=f"{reason} before thaw", cooldown_seconds=0.0, collect=False)
            if not _full_thaw_due():
                return None
        # Nothing walked the frozen heap for hours, so much of it may be out of RAM. Fetch it while other threads
        # can run: the collection would wait for the same pages with all of them stopped.
        started = time.perf_counter()
        read_mb = read_resident_pages(_turn_running) >> 20
        read_ms = (time.perf_counter() - started) * 1000
        if _turn_running() or not _gc_lock.acquire(blocking=False):
            return None
        try:
            if not _heap_frozen or not _full_thaw_cooled_down():  # another thread thawed it meanwhile
                return None
            refreezes, started = _refreeze_count, time.perf_counter()
            freed = _collect_garbage_locked()
        finally:
            _gc_lock.release()
        with _idle_collect_lock:  # it covered everything this quiet period's ordinary idle collection would
            _idle_collected_for, _agent_closed_since_idle_collect = quiet_since, False
        logger.info(
            "idle full collection: reason=%s quiet_s=%d unreachable=%d duration_ms=%.1f thaw=%s refreezes=%d "
            "read_mb=%d read_ms=%.1f",
            reason, quiet_for, freed, (time.perf_counter() - started) * 1000, True, refreezes, read_mb, read_ms)
        # Not ``force``: its floor would skip this one when the trim above ran less than five seconds ago.
        released = trim_memory(reason=f"{reason} after idle collection", cooldown_seconds=0.0, collect=False)
        with _gc_lock:
            if _heap_frozen:  # growth counts from the settled size, not from one that still held those pages
                _full_thaw_rss_kib = collect_memory_snapshot()["rss_kib"]
        return released
    finally:
        _thaw_lock.release()


def _unfrozen_heap_grew() -> bool:
    """Whether enough was allocated since the last freeze or full collection to have caused a middle collection, or an
    earlier ``_settle`` could not freeze. A short automatic full collection in between resets the first sign."""
    return _settle_unfinished or gc.get_count()[2] > 0


def _settle(reason: str, quiet_for: float) -> bool:
    """Collect what is not frozen, then freeze the survivors if there may be many; True when it froze them."""
    global _settle_unfinished
    grew, started = _unfrozen_heap_grew(), time.perf_counter()
    freed = _collect_garbage(thaw=False)
    duration_ms = (time.perf_counter() - started) * 1000
    froze = grew and refreeze_unfrozen_heap()
    _settle_unfinished = grew and not froze  # a turn began or another thread collects: the next quiet moment then
    logger.info("idle full collection: reason=%s quiet_s=%d unreachable=%d duration_ms=%.1f thaw=%s refreezes=%d froze=%s",
                reason, quiet_for, freed, duration_ms, False, _refreeze_count, froze)
    return froze


def _settle_when_quiet(quiet_for: float, quiet_since: float | None) -> bool:
    """``_settle`` a quiet process while what it gained is still in RAM; True when it froze that.

    Refreezing otherwise waits for a slow automatic collection. In a process that then idles for hours the first
    one comes with the next turn, over memory that has gone cold by then: seconds, with every thread stopped.
    A process that has not finished a turn (``quiet_since`` is None) never thaws, so it does this only once, for
    what its start left behind."""
    global _settled_monotonic
    if (time.monotonic() - _settled_monotonic < IDLE_COLLECT_AFTER_SECONDS or not _heap_frozen
            or not _unfrozen_heap_grew() or _turn_running()
            or (_refreeze_count > 0 if quiet_since is None else quiet_for < IDLE_COLLECT_AFTER_SECONDS)
            or _full_thaw_due() or not _config_settings()[0]):
        return False
    _settled_monotonic = time.monotonic()
    return _settle("gc settle", quiet_for)


def maybe_thaw_when_quiet(*, reason: str = "gc refreeze saturation") -> bool:
    """Run a due thawing collection if no turn has run for ``THAW_IDLE_COLLECT_AFTER_SECONDS``, or else settle a
    process that has been quiet for ``IDLE_COLLECT_AFTER_SECONDS``; True when either left the whole heap frozen.

    For a caller that looks often enough to catch a gap the timer lanes would miss."""
    from agent.review_idle_queue import QUEUE
    quiet_for, quiet_since = QUEUE.quiet_period()
    return _thaw_when_quiet(quiet_for, quiet_since, reason) is not None or _settle_when_quiet(quiet_for, quiet_since)


def trim_memory_when_idle(*, reason: str) -> bool:
    """Timer-lane trim: allocator release only, plus ONE full collection per quiet period once no turn has run
    in this process for ``IDLE_COLLECT_AFTER_SECONDS`` (again only after a later agent close).

    That collection leaves a frozen heap frozen, and adds its survivors to it: walking a gateway's costs a second or
    more with every thread stopped. Once ``_full_thaw_due``, a thawing one runs instead, after ``THAW_IDLE_COLLECT_AFTER_SECONDS`` and at
    most every ``FULL_THAW_MIN_INTERVAL_SECONDS``."""
    global _idle_collected_for, _agent_closed_since_idle_collect
    from agent.review_idle_queue import QUEUE

    quiet_for, quiet_since = QUEUE.quiet_period()
    released = _thaw_when_quiet(quiet_for, quiet_since, reason)
    if released is not None:
        return released
    with _idle_collect_lock:
        due = quiet_since is not None and quiet_for >= IDLE_COLLECT_AFTER_SECONDS and (
            quiet_since != _idle_collected_for or _agent_closed_since_idle_collect)
        if due:
            _idle_collected_for, _agent_closed_since_idle_collect = quiet_since, False
    if not due or not _config_settings()[0]:
        return trim_memory(reason=reason, collect=False)
    _settle(reason, quiet_for)
    return trim_memory(force=True, reason=f"{reason} after idle collection", collect=False)
