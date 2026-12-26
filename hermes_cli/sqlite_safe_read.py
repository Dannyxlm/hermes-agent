"""Lock-safe inspection of SQLite database files.

POSIX advisory locks are cancelled **process-wide** by ``close()`` on *any* fd for that file, so a
bare ``open(db_path, "rb") ... close()`` on a live database drops every lock SQLite holds from this
process (a VACUUM's EXCLUSIVE lock, an in-flight BEGIN IMMEDIATE's RESERVED lock). This module
tracks live connections so raw reads happen only when none exist.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import sqlite3
import sys
import struct
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Guards BOTH the registry and the lifecycle syscalls it describes. Reentrant
# because connect_tracked -> _canonical_db_path -> ... stays on one thread.
_live_lock = threading.RLock()
# canonical path -> number of live connections opened by this process
_live_connections: dict[str, int] = {}
# Keys whose connection SQLite has closed, queued from wherever that happened (possibly inside a
# garbage collection) and applied under _live_lock by the next registry read. Lock-free on purpose:
# a collection can run while any lock is held, so it must never wait for _live_lock.
_released: deque[str] = deque()
# Private, randomised name so no caller overloads it by accident (that would free the release
# object early, while the connection is still open).
_RELEASE_FUNCTION = f"_hermes_release_{secrets.token_hex(8)}"


class UntrackableConnectionError(RuntimeError):
    """A connection to a probe-able database could not be tracked. Raised rather than returning an
    untracked connection: on these paths tracking is part of the correctness contract."""


class LiveConnectionError(RuntimeError):
    """A raw file operation was attempted on a database with live connections."""


def _key(path: Path | str) -> str:
    """Canonicalise a *filesystem* path for use as a registry key."""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _canonical_db_path(conn: sqlite3.Connection) -> Optional[str]:
    """The on-disk path of ``main`` as SQLite reports it (immune to ``file:`` URIs, relative paths,
    symlinks). ``None`` for in-memory/unnamed databases, which cannot be byte-probed."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    if not row or len(row) < 3 or not row[2]:
        return None
    return _key(row[2])


def track_connection(path: Path | str) -> None:
    """Record that this process holds a connection to *path* (prefer :func:`connect_tracked`; this
    is for callers managing their own connection objects, and for tests)."""
    with _live_lock:
        _track_key(_key(path))


def _track_key(key: str, delta: int = 1) -> None:
    """Adjust the live count for an already-canonical key (caller holds ``_live_lock``)."""
    remaining = _live_connections.get(key, 0) + delta
    if remaining > 0:
        _live_connections[key] = remaining
    else:
        _live_connections.pop(key, None)


def untrack_connection(path: Path | str) -> None:
    """Record that one connection to *path* has been closed."""
    with _live_lock:
        _track_key(_key(path), -1)


def _apply_releases() -> None:
    """Untrack every connection SQLite has finished closing (caller holds ``_live_lock``)."""
    while _released:
        _track_key(_released.popleft(), -1)


class _ReleaseOnClose:
    """Registered as a SQL function on each tracked connection, so SQLite holds the only reference.
    SQLite frees a connection's functions after it has closed the database files (btrees first,
    then the function table, in ``sqlite3LeaveMutexAndCloseZombie``; not an API promise, which
    the tests pin), so this object is released only once the descriptors are gone: after ``close()``, or when pysqlite closes a
    connection collected without it, on any thread (#149291). It only queues its key."""

    __slots__ = ("armed", "key")

    def __init__(self, key: str) -> None:
        self.key = key
        self.armed = False

    def __call__(self) -> None:
        return None

    def __del__(self) -> None:
        if self.armed and _released is not None:  # None only during interpreter teardown
            _released.append(self.key)


def _live_main_key(key: str) -> Optional[str]:
    """The tracked main-database key that makes *key* live, or ``None`` (caller holds ``_live_lock``).

    SQLite locks the main file and its WAL sidecars; a raw ``close()`` of any of those
    inodes cancels this process's POSIX locks, but the registry is keyed by the main path."""
    _apply_releases()
    if key in _live_connections:
        return key
    for suffix in ("-wal", "-shm"):
        if key.endswith(suffix) and key[:-len(suffix)] in _live_connections:
            return key[:-len(suffix)]
    return None


# canonical main-db key -> {owner: release()}: closes connections this process keeps only as idle
# background probes (the session change watcher, cache data_version probes). A recovery that must
# raw-copy the file calls :func:`release_evictable` first, so idle probes never turn its "no live
# connection" guard into a refusal.
_evictors: dict[str, dict[str, Callable[[], None]]] = {}


def register_evictor(path: Path | str, release: Callable[[], None], *, owner: str = "default") -> None:
    with _live_lock:
        _evictors.setdefault(_key(path), {})[owner] = release


def release_evictable(path: Path | str) -> None:
    """Close every evictable probe on *path*, if any. Every other connection is untouched and still counts.

    Evictor callbacks run after releasing ``_live_lock`` so per-path probe locks never invert against
    ``_live_lock`` (global lock order: probe stripe lock -> ``_dv_meta_lock`` -> ``_live_lock``).
    """
    key = _key(path)
    _evict_data_version_probe(key)
    with _live_lock:
        releases = list((_evictors.get(key) or {}).values())
    for release in releases:
        release()


def has_live_connection(path: Path | str) -> bool:
    """Whether this process holds a connection to *path* (or to the database it is a sidecar of).

    Point-in-time answer: a raw open/close right after it returns ``False`` can still race a
    new connection. Hold :func:`offline_file_access` across the I/O whenever possible."""
    key = _key(path)
    with _live_lock:
        return _live_main_key(key) is not None


class _TrackingMixin:
    """Untrack-on-close behaviour, mixable into any Connection subclass.

    The real ``close()`` and the unregister happen together under ``_live_lock`` so a concurrent
    probe can never observe "no live connection" while this descriptor is still open. Unregister
    runs only after the files are closed, through :class:`_ReleaseOnClose`: a failing close (e.g.
    cross-thread ProgrammingError) keeps the entry while the FD stays open (#75629).
    """

    _hermes_tracked_path: str | None = None

    def close(self) -> None:  # type: ignore[misc]
        with _live_lock:
            super().close()  # type: ignore[misc]
            self._hermes_tracked_path = None
            _apply_releases()


class TrackedConnection(_TrackingMixin, sqlite3.Connection):
    """A ``sqlite3.Connection`` that untracks its path exactly once on close (callers close in many
    places, some via ``contextlib.closing``, so counting closes by hand is unreliable)."""


_tracked_factory_cache: dict[type, type] = {}


def _tracking_factory(factory: type) -> type:
    """Return *factory* augmented with untrack-on-close. Callers legitimately pass their own
    ``Connection`` subclasses (tests simulate FTS5-less or pragma-failing runtimes); leaving them
    untracked would quietly unguard the database, so the tracking ``close()`` is mixed in."""
    if factory is sqlite3.Connection:
        return TrackedConnection
    if issubclass(factory, _TrackingMixin):
        return factory
    cached = _tracked_factory_cache.get(factory)
    if cached is None:
        cached = type(f"Tracked{factory.__name__}", (_TrackingMixin, factory), {})
        _tracked_factory_cache[factory] = cached
    return cached


def connect_tracked(
    path: Path | str, *, tracking_path: Path | str | None = None, connect_fn=None, **kwargs,
) -> sqlite3.Connection:
    """``sqlite3.connect`` that registers the connection for the lifetime of the fd (released on
    ``close()``). Use for any database that might be byte-probed (``state.db``, ``kanban.db``).
    Open and registration happen together under ``_live_lock`` so a concurrent
    :func:`read_header_bytes_preopen` cannot slip between them and cancel this connection's locks."""
    opener = connect_fn if connect_fn is not None else sqlite3.connect
    kwargs["factory"] = _tracking_factory(kwargs.get("factory", sqlite3.Connection))

    with _live_lock:
        conn = opener(str(path), **kwargs)
        try:
            resolved = _key(tracking_path) if tracking_path is not None else _canonical_db_path(conn)
            if resolved is None:
                return conn  # in-memory / unnamed: nothing on disk to byte-probe
            if not isinstance(conn, _TrackingMixin):
                # The opener substituted its own factory and discarded ours (test doubles
                # simulating FTS5-less runtimes do this). Retag the instance's class so close()
                # still releases the registry entry rather than silently losing probe safety.
                conn = _retrofit_tracking(conn, resolved)
            _track_key(resolved)
            release = _ReleaseOnClose(resolved)
            try:
                # Confirm registration without running SQL (a statement would read the schema and
                # wait on locks): sqlite3 holds a reference to the callable while it is registered.
                before = sys.getrefcount(release)
                conn.create_function(_RELEASE_FUNCTION, 0, release)
                if sys.getrefcount(release) == before:  # dropped: nothing would release the entry
                    raise sqlite3.ProgrammingError("connection factory did not register the release function")
            except Exception:
                _track_key(resolved, -1)  # the release object can never fire: take the count back
                raise
            release.armed = True
            tracked: Any = conn
            tracked._hermes_tracked_path = resolved
            return conn
        except Exception:
            try:
                # Close via sqlite3 directly: the tracking entry was either never made or is
                # being unwound here.
                sqlite3.Connection.close(conn)
            except Exception:
                pass
            raise


def _retrofit_tracking(conn: sqlite3.Connection, resolved: str) -> sqlite3.Connection:
    """Give an already-open connection untrack-on-close semantics by swapping ``__class__`` for
    one mixing in the tracking ``close()`` (used when an opener ignored the factory we asked for)."""
    cls = type(conn)
    try:
        conn.__class__ = _tracking_factory(cls)  # type: ignore[assignment]
        return conn
    except TypeError as exc:
        raise UntrackableConnectionError(
            f"connection to {resolved} uses factory {cls.__name__}, which "
            "cannot release its tracking entry on close; byte-probe safety "
            "for this database would be silently lost"
        ) from exc


def page_count_bytes(conn: sqlite3.Connection) -> Optional[int]:
    """Logical database size in bytes (``page_count * page_size``, the header field at offset 28)
    read via PRAGMA over *conn* so no new fd is opened. ``None`` when the pragmas cannot be read."""
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        return int(page_count) * int(page_size)
    except (sqlite3.Error, TypeError, IndexError, ValueError) as exc:
        logger.debug("page_count/page_size unavailable: %s", exc)
        return None


def file_length_matches_header(conn: sqlite3.Connection) -> Optional[bool]:
    """Whether the file on disk is at least as long as the header claims ("torn extend" check),
    without opening the file (PRAGMA over *conn* + ``stat()``). Advisory in WAL mode: a freshly
    committed page may still live in ``-wal`` so the main file legitimately lags."""
    path_str = _canonical_db_path(conn)
    if path_str is None:
        return None
    logical = page_count_bytes(conn)
    if not logical:
        return None
    try:
        return os.path.getsize(path_str) >= logical
    except OSError:
        return None


def read_header_bytes_preopen(path: Path | str, *, length: int = 100, force: bool = False) -> Optional[bytes]:
    """Read the first *length* bytes of *path* -- only when no connection is live. The ONLY
    sanctioned byte-level read of a database file, for first-open validation (real SQLite? zeroed?
    overwritten?). Check and open/read/close run together under ``_live_lock`` so a connection
    cannot be opened between deciding "nothing is live" and closing this descriptor."""
    with _live_lock:
        if not force and _live_main_key(_key(path)) is not None:
            logger.debug(
                "refusing byte-level read of %s: a live connection exists in "
                "this process and close() would cancel its POSIX locks",
                path)
            return None
        try:
            with open(path, "rb") as handle:
                return handle.read(length)
        except OSError:
            return None


@contextlib.contextmanager
def offline_file_access(path: Path | str, *, what: str = "read"):
    """Hold the connection-lifecycle lock across a raw read of a database file: checking
    :func:`has_live_connection` and *then* doing raw I/O is a check/use race (a connection opened
    in between loses its POSIX locks to the raw ``close()``). Held only for the raw I/O."""
    with _live_lock:
        main = _live_main_key(_key(path))
        if main is not None:
            subject = "it" if main == _key(path) else f"its main database {main}"
            raise LiveConnectionError(
                f"Refusing to {what} {path}: a connection to {subject} is still open "
                "in this process, and raw file access would cancel that "
                "connection's POSIX advisory locks. Close all database "
                "handles (stop the gateway/dashboard) and retry.")
        yield


# ── Lock-safe WAL/DB change-version probe (PRAGMA data_version) ──
# Replaces raw ``open(f"{db_path}-shm", "rb")`` reads: closing ANY raw fd on ``-shm``
# cancels every POSIX fcntl lock this process holds on ``-shm`` (WAL_WRITE_LOCK,
# WAL_CKPT_LOCK, WAL_READ_LOCK(0..4), DMS), letting a concurrent process wrap/overwrite
# WAL frames under active readers (SQLITE_CORRUPT) or race concurrent writers.
# Going through a tracked read-only SQLite connection preserves SQLite's internal
# ``unixShmNode`` refcount and never cancels sibling locks.
_DV_PROBE_MAX = 32
_DV_PROBE_HOLDOFF_S = 60.0
_DV_LOCK_STRIPE_COUNT = 64
_dv_meta_lock = threading.Lock()
_dv_lock_stripes: tuple[threading.Lock, ...] = tuple(
    threading.Lock() for _ in range(_DV_LOCK_STRIPE_COUNT)
)
_dv_probes: OrderedDict[str, tuple[sqlite3.Connection, tuple[int, int], int]] = OrderedDict()
_dv_holdoff_until: dict[str, float] = {}
_dv_generation = 0


def _stat_file_identity(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _dv_path_lock(key: str) -> threading.Lock:
    return _dv_lock_stripes[hash(key) % _DV_LOCK_STRIPE_COUNT]


def _prune_expired_holdoffs(now: float) -> None:
    """Drop expired holdoff timestamps (caller holds ``_dv_meta_lock``)."""
    expired = [k for k, until in _dv_holdoff_until.items() if until <= now]
    for k in expired:
        _dv_holdoff_until.pop(k, None)


def _close_probe_quietly(conn: Optional[sqlite3.Connection]) -> None:
    if conn is None:
        return
    with contextlib.suppress(Exception):
        conn.close()


def _evict_data_version_probe(key: str) -> None:
    """Close the cached data_version probe for *key* and hold off reopens during offline recovery."""
    now = time.monotonic()
    with _dv_meta_lock:
        _prune_expired_holdoffs(now)
        _dv_holdoff_until[key] = now + _DV_PROBE_HOLDOFF_S
    lock = _dv_path_lock(key)
    if not lock.acquire(timeout=0.5):
        return
    try:
        with _dv_meta_lock:
            entry = _dv_probes.pop(key, None)
        if entry is not None:
            _close_probe_quietly(entry[0])
    finally:
        lock.release()


def _evict_oldest_idle_dv_probe(exclude_key: str) -> None:
    """Best-effort LRU eviction when the probe table reaches ``_DV_PROBE_MAX``."""
    with _dv_meta_lock:
        candidates = [k for k in _dv_probes.keys() if k != exclude_key]
    for victim in candidates:
        vlock = _dv_path_lock(victim)
        if not vlock.acquire(blocking=False):
            continue
        try:
            with _dv_meta_lock:
                entry = _dv_probes.pop(victim, None)
            if entry is not None:
                _close_probe_quietly(entry[0])
                return
        finally:
            vlock.release()


def close_data_version_probes(
    db_path: Path | str | None = None,
    *,
    clear_holdoff: Optional[bool] = None,
) -> None:
    """Close cached data_version probe connection(s) cleanly (deletion, cache invalidation, teardown).

    ``clear_holdoff`` defaults to ``True`` only for global teardown (``db_path is None``) so
    closing a probe on a transiently missing file during offline recovery does not prematurely
    clear its recovery holdoff.
    """
    should_clear = (db_path is None) if clear_holdoff is None else clear_holdoff
    if db_path is None:
        with _dv_meta_lock:
            keys = list(set(_dv_probes.keys()) | set(_dv_holdoff_until.keys()))
    else:
        keys = [_key(db_path)]
    for key in keys:
        if should_clear:
            with _dv_meta_lock:
                _dv_holdoff_until.pop(key, None)
        lock = _dv_path_lock(key)
        if not lock.acquire(timeout=1.0):
            continue
        try:
            with _dv_meta_lock:
                entry = _dv_probes.pop(key, None)
            if entry is not None:
                _close_probe_quietly(entry[0])
        finally:
            lock.release()


def close_data_version_probes_under(directory: Path | str) -> int:
    """Close every cached data_version probe at or under *directory* (e.g., profile teardown/delete).

    Preserves any active offline-recovery holdoffs. Returns the number of probes closed.
    """
    try:
        resolved_root = Path(directory).expanduser().resolve()
    except OSError:
        resolved_root = Path(directory).expanduser()
    with _dv_meta_lock:
        keys = list(_dv_probes.keys())
    closed = 0
    for key in keys:
        candidate = Path(key)
        if candidate != resolved_root and resolved_root not in candidate.parents:
            continue
        lock = _dv_path_lock(key)
        if not lock.acquire(timeout=1.0):
            continue
        try:
            with _dv_meta_lock:
                entry = _dv_probes.pop(key, None)
            if entry is not None:
                _close_probe_quietly(entry[0])
                closed += 1
        finally:
            lock.release()
    return closed


def sqlite_data_version_token(
    db_path: Path | str, *, timeout: float = 0.05,
) -> Optional[tuple[tuple[int, int], int, int]]:
    """Lock-safe ``(file_identity, probe_generation, PRAGMA data_version)`` for *db_path*, or ``None``.

    Moves on every committed write (including same-tick, same-size WAL commits and WAL resets)
    from any other connection in this process or another process, without ever raw-opening
    ``state.db`` or its ``-wal``/``-shm`` sidecars. Detects replaced inodes before querying and
    fails open to ``None`` (caller treats store as uncacheable) when the file is missing, held
    off for offline recovery, or busy/unreadable.
    """
    try:
        resolved = Path(db_path).resolve()
    except OSError:
        return None
    key = str(resolved)
    identity = _stat_file_identity(resolved)
    if identity is None:
        close_data_version_probes(resolved)
        return None

    lock = _dv_path_lock(key)
    with lock:
        entry = _acquire_dv_probe_locked(resolved, key, identity, timeout=timeout)
        if entry is None:
            return None
        try:
            with contextlib.closing(entry[0].execute("PRAGMA data_version")) as cursor:
                row = cursor.fetchone()
            if not row or row[0] is None:
                raise sqlite3.OperationalError("empty PRAGMA data_version result")
            return (entry[1], entry[2], int(row[0]))
        except (sqlite3.Error, OSError, TypeError, ValueError):
            _drop_dv_probe_locked(key, entry)
            return None


def _drop_dv_probe_locked(
    key: str, entry: tuple[sqlite3.Connection, tuple[int, int], int],
) -> None:
    """Evict and close *entry* if it is still current for *key* (caller holds ``_dv_path_lock``)."""
    with _dv_meta_lock:
        current = _dv_probes.get(key)
        if current is entry:
            _dv_probes.pop(key, None)
    _close_probe_quietly(entry[0])


def _acquire_dv_probe_locked(
    resolved: Path, key: str, identity: tuple[int, int], *, timeout: float = 0.05,
) -> Optional[tuple[sqlite3.Connection, tuple[int, int], int]]:
    """Return the live tracked RO probe entry for *resolved* (caller holds ``_dv_path_lock``)."""
    global _dv_generation
    with _dv_meta_lock:
        if _dv_holdoff_until.get(key, 0.0) > time.monotonic():
            return None
        entry = _dv_probes.get(key)
        if entry is not None and entry[1] != identity:
            _dv_probes.pop(key, None)
            stale_conn = entry[0]
            entry = None
        else:
            stale_conn = None
    if stale_conn is not None:
        _close_probe_quietly(stale_conn)

    if entry is None:
        with _dv_meta_lock:
            need_evict = len(_dv_probes) >= _DV_PROBE_MAX
        if need_evict:
            _evict_oldest_idle_dv_probe(key)
        conn: Optional[sqlite3.Connection] = None
        try:
            uri = resolved.as_uri() + "?mode=ro"
            conn = connect_tracked(
                uri,
                tracking_path=resolved,
                uri=True,
                timeout=timeout,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.execute("PRAGMA query_only=1")
            with _dv_meta_lock:
                if _dv_holdoff_until.get(key, 0.0) > time.monotonic():
                    raise sqlite3.OperationalError("probe held off for offline recovery")
                _dv_generation += 1
                gen = _dv_generation
                entry = (conn, identity, gen)
                _dv_probes[key] = entry
        except (sqlite3.Error, OSError, ValueError):
            _close_probe_quietly(conn)
            return None
    else:
        with _dv_meta_lock:
            if key in _dv_probes:
                _dv_probes.move_to_end(key)
    return entry


IN_Q_OVERFLOW = 0x4000
_IN_INVALID = 0x400 | 0x800 | 0x2000 | 0x8000  # delete/move self, unmount, ignored
_IN_WRITES = 0x02 | 0x04 | 0x08 | 0x40 | 0x80 | 0x100 | 0x200
_IN_EVENT = struct.Struct("=iIII")


class DataVersionHub:
    """Single-consumer change hints for a set of SQLite stores.

    Drain on the existing watcher tick. Each reader consumes its own dirty set,
    so a room pass cannot swallow a session change. Direct token reads always
    use the generation-aware, tracked probe pool, even between watcher ticks.
    """

    def __init__(self) -> None:
        self._fd = -1
        self._parents: dict[int, Path] = {}
        self._paths: dict[str, set[Path]] = {}
        self._dirty: dict[str, set[Path]] = {}
        self._next_poll = 0.0

    token = staticmethod(sqlite_data_version_token)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        self._parents.clear()
        self._next_poll = 0.0

    def _watch(self) -> None:
        from hermes_platform.host.facts import os_family
        if os_family() != "linux":
            return
        import ctypes
        parents = {path.parent for paths in self._paths.values() for path in paths}
        if self._fd >= 0 and parents == set(self._parents.values()):
            return
        self.close()
        if not parents:
            return
        try:
            libc = ctypes.CDLL(None)
            self._fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if self._fd < 0:
                return
            for parent in parents:
                wd = libc.inotify_add_watch(self._fd, os.fsencode(parent), _IN_WRITES | 0xC00)
                if wd >= 0:
                    self._parents[wd] = parent
        except (AttributeError, OSError):
            self.close()

    def _rescan(self) -> None:
        for group, paths in self._paths.items():
            self._dirty[group].update(paths)

    def _events(self, data: bytes) -> None:
        offset = 0
        changed = set()
        while offset < len(data):
            wd, mask, _, size = _IN_EVENT.unpack_from(data, offset)
            offset += _IN_EVENT.size
            if mask & (IN_Q_OVERFLOW | _IN_INVALID):
                # A lost event can itself be IN_IGNORED. Rebuild on the next tick.
                self.close()
                self._rescan()
                return
            parent = self._parents.get(wd)
            if parent is not None:
                name = os.fsdecode(data[offset:offset + size].rstrip(b"\0"))
                changed.add(parent / name)
            offset += size
        for path in tuple(changed):
            for suffix in ("-wal", "-journal", "-shm"):
                if path.name.endswith(suffix) and len(path.name) > len(suffix):
                    changed.add(path.with_name(path.name[:-len(suffix)]))
        for group, paths in self._paths.items():
            self._dirty[group].update(changed & paths)

    def _drain(self) -> None:
        # Bound the work even under continuous writes. A backlog is equivalent
        # to overflow for invalidation purposes.
        try:
            for _ in range(8):
                if self._fd < 0:
                    return
                self._events(os.read(self._fd, 65536))
            self._rescan()
        except BlockingIOError:
            return
        except (OSError, struct.error):
            self.close()
            self._rescan()

    def poll(self, group: str, paths: set[Path]) -> set[Path]:
        """Return stores needing observation, including all on fallback or every 15s."""
        now = time.monotonic()
        if paths != self._paths.get(group) or now >= self._next_poll:
            self._paths[group] = paths.copy()
            self._dirty[group] = set()
            self._watch()
            self._rescan()
            self._next_poll = now + 15.0
        self._drain()
        dirty, self._dirty[group] = self._dirty[group], set()
        watched = set(self._parents.values())
        dirty.update(path for path in paths if path.parent not in watched)
        return dirty


def sqlite_state_meta_int(
    db_path: Path | str, meta_key: str, *, timeout: float = 0.05,
) -> tuple[bool, Optional[int]]:
    """Lock-safe RO lookup of an integer ``state_meta`` value on *db_path*.

    Reuses the tracked read-only probe connection so cross-process readers (:9121) can read
    durable revision counters (e.g. ``sessions_list_revision``) with no per-request open/close.
    Returns ``(True, int_value)`` when found, ``(True, None)`` when the file, table, or row is
    absent, and ``(False, None)`` on transient/unreadable errors so callers never serve stale.
    """
    try:
        resolved = Path(db_path).resolve()
    except OSError:
        return False, None
    key = str(resolved)
    try:
        st = os.stat(resolved)
    except FileNotFoundError:
        close_data_version_probes(resolved)
        return True, None
    except OSError:
        return False, None
    identity = (st.st_dev, st.st_ino)

    lock = _dv_path_lock(key)
    with lock:
        entry = _acquire_dv_probe_locked(resolved, key, identity, timeout=timeout)
        if entry is None:
            return False, None
        try:
            row = entry[0].execute(
                "SELECT value FROM state_meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return True, None
            _drop_dv_probe_locked(key, entry)
            return False, None
        except (sqlite3.Error, OSError):
            _drop_dv_probe_locked(key, entry)
            return False, None
        if not row or row[0] is None:
            return True, None
        try:
            return True, int(row[0])
        except (TypeError, ValueError):
            return False, None
