"""Memos for ``profiles.list``'s per-profile fields, each keyed on the file(s) it derives from.

The Bots roster polls ``profiles.list`` every 5s PER CONNECTION, and two groups of fields on every
row are recomputed from disk each time even though nothing has changed:

- the **session fields** (``last_session`` / ``worker_session`` / ``canonical_session``) — a
  read-only ``state.db`` open plus a listing query plus the canonical-title lookup, per profile;
- the **ui_meta fields** (``ui_meta`` / ``ui_meta_revisions``) — a second parse of that profile's
  ``profile.yaml``, which the listing body already parsed once for description/display_name.

Both are pure functions of the files they read, so while those files have not moved there is
nothing to recompute: an idle fleet re-derived identical rows every five seconds for every bot.

Signatures carry each file's ``(mtime_ns, size, inode)`` so atomic DB replacement invalidates
alongside ordinary commits. Recent SQLite files also require a tracked commit token so a
same-tick write cannot join the previous commit's in-flight read.

Only DERIVED values live here. The raw readers keep their uncached contract: ``_read_profile_yaml``
is also used by the ui_meta CAS writer, which reads that document, mutates it and writes it back, and
a stale read there would overwrite a newer file.

This is a module of its own because ``methods_profiles``'s bodies are rebound onto ``server.py``'s
globals (``method_ctx.bind_module``), which COPIES module-level dicts rather than sharing them — a
cache declared there would be written to one copy and read from another.
"""
from __future__ import annotations

import copy
from collections import OrderedDict
import time
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from pathlib import Path
import threading
from typing import Any, Callable, Optional

from utils import mtime_is_racy

# Each keyed by resolved profile path. One entry per profile the roster has painted; a removed
# profile leaves one stale entry, so a memo is dropped whole once it grows past any plausible fleet.
_SESSION_CACHE: dict[str, tuple[tuple, dict]] = {}
_UI_META_CACHE: dict[str, tuple[tuple, dict]] = {}
_MOBILE_BOT_CANONICAL_CACHE: dict[str, tuple[tuple, dict]] = {}
# The canonical gateway's rows also depend on who reads them (its owner filter): keyed by
# (profile path, reader).
_READER_SESSION_CACHE: dict[tuple, tuple[tuple, dict]] = {}
_MAX_ENTRIES = 512
_LOCK = threading.Lock()
_FLIGHTS: dict[tuple, Future] = {}
_GENERATION = 0
_READ_COMPLETE: ContextVar[bool | None] = ContextVar("roster_read_complete", default=None)


_PROJECTIONS = OrderedDict()
_REFRESHING = set()


def cached_projection(key, build, *, fresh=2.0, stale=10.0):
    """Worker-side SWR for derived fields only. Keys include the scope and
    visibility inputs. Cold misses run inline, never wait on their own pool."""
    from agent.prepared_scopes import scope_generation
    from hermes_constants import get_hermes_home
    from tui_gateway.ws_read_lane import _POOL
    scope = (get_hermes_home(), scope_generation())
    with _LOCK:
        generation = _GENERATION
        key = (generation, scope, key)
        hit = _PROJECTIONS.get(key)
        age = time.monotonic() - hit[0] if hit else stale
        refresh = fresh <= age < stale and key not in _REFRESHING and len(_REFRESHING) < 2
        if refresh:
            _REFRESHING.add(key)

    def load():
        value = build()
        snapshot = copy.deepcopy(value)
        with _LOCK:
            if generation == _GENERATION and _PROJECTIONS.get(key) is hit:
                _PROJECTIONS[key] = time.monotonic(), snapshot
                _PROJECTIONS.move_to_end(key)
                while len(_PROJECTIONS) > 64:
                    _PROJECTIONS.popitem(last=False)
        return value

    def finished(done):
        with _LOCK:
            _REFRESHING.discard(key)
        if not done.cancelled():
            done.exception()  # stale value expires even if a refresh failed

    if refresh:
        try:
            _POOL.submit(copy_context().run, load).add_done_callback(finished)
        except RuntimeError:  # pool shutdown
            with _LOCK:
                _REFRESHING.discard(key)
    if age < stale:
        return copy.deepcopy(hit[1])
    return load()


def _file_parts(path: Path) -> Optional[tuple]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (path.name, stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino)


def mark_read_incomplete() -> None:
    """A best-effort field fell back. Share this result only with the current poll's waiters."""
    if _READ_COMPLETE.get():
        _READ_COMPLETE.set(False)


def _read_fields(cache: dict, compute: Callable[[], dict]) -> tuple[dict, bool]:
    # None is a legitimate value for every session field. Track swallowed
    # errors within this one read without putting status flags on wire rows.
    token = _READ_COMPLETE.set(True)
    try:
        fields = compute()
        unavailable = cache is _MOBILE_BOT_CANONICAL_CACHE and "unavailable_reason" in fields
        return fields, _READ_COMPLETE.get() is True and not unavailable
    finally:
        _READ_COMPLETE.reset(token)


def _cached(cache: dict, key: str | tuple, version: Callable[[], Optional[tuple]], compute: Callable[[], dict],
            copier: Callable[[dict], dict]) -> dict[str, Any]:
    """Share one read of a known revision. A late result must not evict a newer one."""
    signature = version()
    if signature is None:
        return compute()
    with _LOCK:
        hit = cache.get(key)
        valid_hit = hit is not None and hit[0] == signature
        generation = _GENERATION
        flight_key = (id(cache), key, signature, generation)
        future = _FLIGHTS.get(flight_key)
        leader = future is None and not valid_hit
        if leader:
            future = _FLIGHTS[flight_key] = Future()
    if valid_hit:
        return copier(hit[1])
    assert future is not None  # Every miss either owns a flight or joined one.
    if not leader:
        return copier(future.result())
    try:
        fields, complete = _read_fields(cache, compute)
        snapshot = copier(fields)
        stable = complete and generation == _GENERATION and signature == version()
        with _LOCK:
            if stable and generation == _GENERATION:
                if len(cache) >= _MAX_ENTRIES:
                    cache.clear()
                cache[key] = (signature, snapshot)
        future.set_result(snapshot)
        return fields
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _LOCK:
            _FLIGHTS.pop(flight_key, None)


def _wal_change_token(db_path: Path) -> Optional[tuple]:
    """Lock-safe WAL commit token via SQLite's ``PRAGMA data_version``, or None when unavailable.

    Never raw-opens ``<db>-shm``: closing any raw descriptor on ``-shm`` cancels every POSIX
    advisory lock held by this process on ``-shm`` (WAL read/write/checkpoint locks), which lets
    a sibling process overwrite WAL frames under active pooled readers.
    """
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    return sqlite_data_version_token(db_path)


def store_signature(profile_path: str | Path) -> Optional[tuple]:
    """Only coalesce recent main-file or WAL reads when SQLite identifies the commit."""
    base = Path(profile_path)
    path = base / "state.db"
    try:
        main = _file_parts(path)
        if main is None:
            from hermes_cli.sqlite_safe_read import close_data_version_probes
            close_data_version_probes(path)
            return None
        wal = _file_parts(base / "state.db-wal")
    except OSError:
        # An unreadable WAL cannot be treated as an absent one.
        return None
    # Empty journals created by readers carry no new frames.
    parts = [main, wal] if wal is not None and wal[2] else [main]
    if any(mtime_is_racy(part[1]) for part in parts):
        token = _wal_change_token(path)
        if token is None:
            return None
        parts.append(("data_version", token))
    return tuple(parts)


def profile_yaml_signature(profile_dir: str | Path) -> Optional[tuple]:
    """File identity and modification stamp of the profile's UI metadata."""
    try:
        return _file_parts(Path(profile_dir) / "profile.yaml")
    except OSError:
        return None


def cached_session_fields(profile_path: str | Path, compute: Callable[[], dict]) -> dict[str, Any]:
    """``compute()``'s fields, reused while the profile's session store has not moved."""
    return _cached(_SESSION_CACHE, str(profile_path), lambda: store_signature(profile_path), compute, copy.deepcopy)


def cached_reader_session_fields(profile_path: str | Path, reader: tuple,
                                 compute: Callable[[], dict]) -> dict[str, Any]:
    """``cached_session_fields`` for fields that also depend on *reader*, a hashable principal key."""
    return _cached(_READER_SESSION_CACHE, (str(profile_path), reader), lambda: store_signature(profile_path),
                   compute, copy.deepcopy)


def cached_ui_meta_fields(profile_dir: str | Path, compute: Callable[[], dict]) -> dict[str, Any]:
    """``compute()``'s fields, reused while the profile's ``profile.yaml`` has not changed.

    Copied deeply: ``ui_meta`` is a nested mapping the caller hands to a client.
    """
    return _cached(_UI_META_CACHE, str(profile_dir), lambda: profile_yaml_signature(profile_dir),
                   compute, copy.deepcopy)


def cached_mobile_bot_canonical(profile_path: str | Path, compute: Callable[[], dict]) -> dict[str, Any]:
    """``compute()``'s canonical Bot Chat fields for ``mobile.bots``, reused while state.db has not moved."""
    return _cached(_MOBILE_BOT_CANONICAL_CACHE, str(profile_path), lambda: store_signature(profile_path),
                   compute, copy.deepcopy)


def invalidate(profile_path: str | Path | None = None) -> None:
    """Drop one profile's memos, or all of them. For tests and for a caller that knows better."""
    global _GENERATION
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    with _LOCK:
        _GENERATION += 1
        _PROJECTIONS.clear()
        for cache in (_SESSION_CACHE, _UI_META_CACHE, _MOBILE_BOT_CANONICAL_CACHE):
            if profile_path is None:
                cache.clear()
            else:
                cache.pop(str(profile_path), None)
        for key in [key for key in _READER_SESSION_CACHE if profile_path is None or key[0] == str(profile_path)]:
            _READER_SESSION_CACHE.pop(key, None)
    close_data_version_probes(None if profile_path is None else Path(profile_path) / "state.db")
