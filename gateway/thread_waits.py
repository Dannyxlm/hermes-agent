"""Keeps the waits of threads true: what a brief is still owed, checked once a minute against what can be proven.

Whatever ends a wait releases it there and then (``persistence`` ``launch_waits``). But some of those writes are best
effort, a crash can fall before one, and a process can end while no gateway was there to see it. Left alone, such a
thread would read as waiting for good. So this looks at every open wait: is its process alive here, and what does its
saved result say? It only ever ends a wait. Delivering a result stays with delivery.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from persistence_assembly import open_persistence, profile_scope
from session_rules.launches import WAIT_LIMIT_S
from terminal_backends import process_registry as processes
from terminal_backends.process_registry_finish import being_filed
from tools.process_launches import end_wait
from tools.process_registry_delivery import (
    UNSETTLED, parked_cross_home_notification, result_path, uncertain_legacy_notification)

logger = logging.getLogger(__name__)

#: An ending counts once two looks this far apart agree on it. A process that just ended has finished its launch but
#: not yet saved its result, and for that moment looks lost.
LOOKS_APART_S = 30.0


def ending(notification: dict | None, *, live: bool, recovered: bool, expired: bool) -> tuple[str, str | None] | None:
    """Why a wait should be over, and the admission that got its result, if one did. None keeps it.

    *notification* is what the saved result says about its delivery, None without a saved result. *live*: the process
    runs here, or its recovery was put off. *recovered*: this gateway looked for what the last one left in that home."""
    if live or (notification is None and not recovered):
        return ('ceiling', None) if expired else None
    if notification is None:
        return 'lost', None
    status, why = notification.get('status'), notification.get('reason')
    if status == 'admitted':
        return 'admitted', notification.get('admission_id')
    if status == 'terminal' and why == 'consumed':
        return 'consumed', None
    nobody_will_offer_it = uncertain_legacy_notification(notification) or parked_cross_home_notification(notification)
    if status in UNSETTLED and not nobody_will_offer_it and not expired:
        return None  # delivery owns it
    return 'undeliverable', None


class WaitReconciler:
    """One gateway's pass over the profiles it serves. ``homes`` lists their homes."""

    def __init__(self, homes: Callable[[], Iterable[Path]]):
        self._homes = homes
        self._looks: dict[tuple[Path, str], tuple[str, float]] = {}  # -> (ending, when first seen)

    def look(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        before, self._looks = self._looks, {}
        homes = list(dict.fromkeys(Path(home).resolve() for home in self._homes()))
        for home in homes:
            if not (home / 'state.db').exists():
                continue
            try:
                self._look_at(home, homes, before, now)
            except Exception:  # health: allow BLE001 -- one profile's store must not leave the others' threads waiting
                logger.warning('Could not check the waits of %s', home, exc_info=True)

    def _look_at(self, home, homes, before, now) -> None:
        registry, wall = processes.process_registry, time.time()
        with open_persistence(profile_scope(home=home)) as store:
            for wait in store.sessions.open_waits():
                found = ending(_notification(wait.process_id, home, homes), live=_live(registry, wait.process_id),
                               recovered=home in registry.recovered_homes,
                               expired=wall - wait.awaited_at >= WAIT_LIMIT_S)
                if found is None or not self._seen_twice((home, wait.launch_id), found[0], before, now):
                    continue
                reason, consumer = found
                logger.info('Thread %s no longer waits for process %s: %s', wait.session_id, wait.process_id, reason)
                if reason == 'lost':
                    store.sessions.finish_launch(wait.launch_id, 'unknown')
                end_wait(home, wait.launch_id, reason, consumer)
                if reason == 'ceiling':
                    registry.stop_waiting(wait.process_id)
            # Another Hermes process, which this registry cannot see, may own one of these. So they get a day, and an
            # outcome that a real exit still replaces.
            for launch_id in store.sessions.stale_process_launches(before=wall - WAIT_LIMIT_S):
                process_id = launch_id.removeprefix('process:')
                notification = _notification(process_id, home, [home]) or {}
                if (not _live(registry, process_id) and notification.get('status') not in UNSETTLED
                        and self._seen_twice((home, launch_id), 'unknown', before, now)):
                    store.sessions.finish_launch(launch_id, 'unknown')

    def _seen_twice(self, key, verdict, before, now) -> bool:
        first = before.get(key, (None, 0.0))
        since = first[1] if first[0] == verdict else now
        self._looks[key] = verdict, since
        return now - since >= LOOKS_APART_S


def _live(registry, process_id: str) -> bool:
    if process_id in registry.deferred_ids():
        return True
    process = registry.get(process_id)
    # A result that could not be saved is still delivered from memory, or by the next boot from the checkpoint.
    return process is not None and (not process.exited or bool(process._result_persistence_error) or being_filed(process))


def _notification(process_id: str, home: Path, homes: Iterable[Path]) -> dict | None:
    """What the saved result of a process says about its delivery: its owner's copy, else one that an older gateway
    filed with another profile."""
    for place in (home, *homes):
        try:
            return json.loads(result_path(process_id, place).read_text(encoding='utf-8-sig')).get('notification') or {}
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return {'status': 'unknown', 'reason': 'unreadable'}  # there is one: not lost, and given a day
    return None
