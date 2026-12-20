"""Background warmer that lets the Files index converge without a Files open (round 9 U29, R24).

The deliverables index only refreshed after ``GET /deliverables`` (≤ 0.75 s of work per
open), so a ``scan_version`` bump or a grant change took hundreds of Files opens to reach
every session. One bounded worker, started and stopped with the dashboard, calls the same
checkpointed ``refresh`` while the index reports ``warm_pending``. It never chases ordinary
``state.db`` churn: a completed pass stays current until the next Files open, a grant
change or a version bump.
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from typing import Any, Callable, Iterable, Optional

LOG = logging.getLogger(__name__)

IDLE = "idle"
WORKING = "working"
BACKOFF = "backoff"


class DeliverablesWarmer:
    """Single daemon thread; ``stop()`` cancels the in-flight refresh and joins."""

    def __init__(self, indexes: Callable[[], Iterable], *, initial_delay: float = 5.0,
                 interval: float = 10.0, idle_interval: float = 120.0, max_backoff: float = 300.0,
                 max_sessions: int = 100, recent_max_sessions: int = 25,
                 thumb_budget: int = 20, thumb_width: int = 480,
                 wait: Optional[Callable[[float], bool]] = None,
                 targets: Optional[Callable[[], Iterable]] = None,
                 post_warm: Optional[Callable[..., object]] = None):
        self._indexes = indexes
        self._targets = targets
        self._post_warm = post_warm
        self._initial_delay = initial_delay
        self._interval = interval
        self._idle_interval = idle_interval
        self._max_backoff = max_backoff
        self._max_sessions = max_sessions
        self._recent_max_sessions = recent_max_sessions
        self._thumb_budget = thumb_budget
        self._thumb_width = thumb_width
        self._stop = threading.Event()
        # ``wait(seconds) -> stop requested``; injectable so the schedule is testable.
        self._wait = wait or self._stop.wait
        self._homes = set()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if os.environ.get("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "").strip().lower() in {"1", "true", "yes", "on"}:  # health: allow HX002 -- per-unit systemd flag (:9119 shares config.yaml with gateway :9120)
            return
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=contextvars.copy_context().run, args=(self._run,),
                                        name="cloudseed-deliverables-warmer", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)

    def _collect_targets(self) -> list[tuple[Optional[str], Any, Any]]:
        if self._targets is not None:
            raw = [(name, home, index) for name, home, index in self._targets() if index is not None]
        else:
            raw = [(getattr(index, "profile", None), getattr(index, "home", None), index)
                   for index in self._indexes() if index is not None]
        # Ava-first: ``default`` files_index=True always precedes legacy and secondary profiles.
        raw.sort(key=lambda item: (0 if item[0] == "default" else 1, 0 if getattr(item[2], "files_index", False) else 1))
        return raw

    def _run_post_warm(self, home, index) -> None:
        if self._post_warm is None or not getattr(index, "files_index", False) or self._stop.is_set():
            return
        if index.lock.locked():
            return
        try:
            self._post_warm(
                index,
                profile_home=home,
                thumb_budget=self._thumb_budget,
                thumb_width=self._thumb_width,
                cancel=self._stop,
            )
        except Exception as exc:  # health: allow BLE001 -- thumbnail/totals warming never blocks indexing
            LOG.debug("deliverables post-warm failed for %s: %s", getattr(index, "profile", "?"), type(exc).__name__)

    def run_once(self) -> str:
        """Advance every index that still needs warming by one bounded refresh.

        Ava (``default``) is always warmed before secondary profiles. Returns
        ``WORKING`` while any index is still pending, ``BACKOFF`` when one is busy
        (a Files-open refresh holds its lock) or failed, otherwise ``IDLE``.
        """
        state = IDLE
        targets = self._collect_targets()
        self._homes = {index.home for _name, _home, index in targets if hasattr(index, "home")}
        for name, home, index in targets:
            if self._stop.is_set():
                break
            if not index.snapshot().get("warm_pending"):
                continue
            if index.lock.locked():
                state = BACKOFF
                continue
            index.refresh(max_sessions=self._max_sessions, cancel=self._stop)
            after = index.snapshot()
            if after.get("refresh_status") == "source_unavailable":
                state = BACKOFF
            elif after.get("warm_pending"):
                if state == IDLE:
                    state = WORKING
                if name == "default":
                    # Let Ava converge first before spending startup ticks on teammates.
                    break
            else:
                self._run_post_warm(home, index)
        return state

    def run_recent_once(self) -> bool:
        """Run bounded dirty-session catch-up (Ava first) plus totals/thumbnail warming."""
        any_more = False
        targets = self._collect_targets()
        self._homes = {index.home for _name, _home, index in targets if hasattr(index, "home")}
        for _name, home, index in targets:
            if self._stop.is_set():
                break
            if not getattr(index, "files_index", False):
                continue
            if index.lock.locked():
                continue
            refresh_recent = getattr(index, "refresh_recent", None)
            if callable(refresh_recent):
                try:
                    res = refresh_recent(max_sessions=self._recent_max_sessions, cancel=self._stop)
                    if isinstance(res, dict) and res.get("needs_full_seed"):
                        if not index.lock.locked():
                            index.refresh(max_sessions=self._max_sessions, cancel=self._stop)
                        if index.snapshot().get("warm_pending"):
                            any_more = True
                    elif (
                        isinstance(res, dict)
                        and res.get("more")
                        and res.get("status") != "error"
                        and (res.get("scanned", 0) > 0 or index.snapshot().get("warm_pending"))
                    ):
                        any_more = True
                except Exception as exc:  # health: allow BLE001 -- one failed profile must not block remaining profiles
                    LOG.debug("deliverables recent pass failed for %s: %s", getattr(index, "profile", "?"), type(exc).__name__)
            self._run_post_warm(home, index)
        return any_more

    def _wait_for_grants(self) -> bool:
        """Watch grant sources only. A slow timeout covers missed events and new profiles."""
        if not self._homes or self._wait != self._stop.wait:
            return self._wait(self._idle_interval)
        try:
            from watchfiles import watch
            deadline = time.monotonic() + self._idle_interval
            sources = {str(home / name) for home in self._homes
                       for name in ("projects.db", "projects.db-wal", "config.yaml", "artifacts", "attachments")}
            parents = set(self._homes)
            for home in self._homes:
                for path in (home / "cache", home / "cache/generated", home / "cache/generated/images"):
                    sources.add(str(path))
                    if not path.is_dir() or path.is_symlink():
                        break
                    parents.add(path)
            # Filter at the watcher boundary, never recursively watch transcripts or the index itself.
            for _ in watch(*parents, recursive=False, stop_event=self._stop,
                           watch_filter=lambda change, path: path in sources or time.monotonic() >= deadline,
                           rust_timeout=max(1, int(self._idle_interval * 1000)), yield_on_timeout=True):
                break
            return self._stop.is_set()
        except (ImportError, OSError, RuntimeError):
            return self._wait(self._idle_interval)

    def _run(self) -> None:
        if self._wait(self._initial_delay):
            return
        backoff = self._interval
        while not self._stop.is_set():
            try:
                state = self.run_once()
            except Exception as exc:  # a failed scan resumes from its checkpoint next time
                LOG.debug("deliverables warmer pass failed: %s", type(exc).__name__)
                state = BACKOFF
            if state == BACKOFF:
                delay = backoff
                backoff = min(backoff * 2, self._max_backoff)
            else:
                backoff = self._interval
                delay = self._interval
            recent_more = False
            if state == IDLE:
                try:
                    recent_more = bool(self.run_recent_once())
                except Exception as exc:  # health: allow BLE001 -- background delta pass retries on next idle tick
                    LOG.debug("deliverables recent warmer pass failed: %s", type(exc).__name__)
            if (self._wait_for_grants() if (state == IDLE and not recent_more) else self._wait(delay)):
                return
