"""Bounded read-only page reuse keyed by DB file identity, explicit invalidation, and TTL."""

from __future__ import annotations

import atexit
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.common import stat_db_file_identity

_HISTORY_CACHE_TTL_S = 15.0


@dataclass
class _DatabasePages:
    identity: tuple[int, int]
    revision: int
    pages: OrderedDict = field(default_factory=OrderedDict)
    size: int = 0

    def invalidate(self, revision: int) -> None:
        self.revision = revision
        self.pages.clear()
        self.size = 0


class HistoryPageCache:
    """Keep at most eight databases and 2 MiB of page data per database.

    Invalidated by file replacement (``stat_db_file_identity``), explicit write/mutation hooks
    (per-DB revision counter), and a bounded TTL. Never opens persistent SQLite connections or
    runs ``PRAGMA data_version`` per read.
    """

    def __init__(self, *, ttl_s: float = _HISTORY_CACHE_TTL_S) -> None:
        self._lock = threading.Lock()
        self._ttl_s = ttl_s
        self._databases: OrderedDict[Path, _DatabasePages] = OrderedDict()
        self._revisions: dict[Path, int] = {}
        self._global_revision = 0

    def _effective_revision(self, path: Path) -> int:
        return self._global_revision + self._revisions.get(path, 0)

    def _resolve_db_path(self, path_or_home: Path | str) -> Path:
        p = Path(path_or_home)
        if p.is_dir():
            p = p / "state.db"
        return p.resolve()

    def invalidate(self, path_or_home: Path | str | None = None) -> None:
        """Invalidate cached history pages for a DB/profile home, or all DBs when None."""
        with self._lock:
            if path_or_home is None:
                self._global_revision += 1
                self._databases.clear()
                return
            path = self._resolve_db_path(path_or_home)
            self._revisions[path] = self._revisions.get(path, 0) + 1
            entry = self._databases.get(path)
            if entry is not None:
                entry.invalidate(self._effective_revision(path))

    def invalidate_all(self) -> None:
        self.invalidate(None)

    def invalidate_replaced(self, path: Path) -> None:
        """Retire cached pages when a replacement DB file appears at *path*."""
        path = Path(path).resolve()
        with self._lock:
            entry = self._databases.get(path)
            if entry is None:
                return
            if stat_db_file_identity(path) != entry.identity:
                del self._databases[path]

    def lookup(self, db: StoreHolder, conn: sqlite3.Connection, key: tuple):
        """Return a publication token and cached rows for the borrowed connection."""
        if conn.in_transaction:
            return None, None
        path = Path(db.db_path).resolve()
        now = time.monotonic()
        with self._lock:
            identity = stat_db_file_identity(path)
            if identity is None or identity != db._db_file_identity:
                return None, None
            revision = self._effective_revision(path)
            entry = self._databases.pop(path, None)
            if entry is not None and entry.identity != identity:
                entry = None
            if entry is None:
                entry = _DatabasePages(identity, revision)
            elif entry.revision != revision:
                entry.invalidate(revision)
            self._databases[path] = entry
            while len(self._databases) > 8:
                self._databases.popitem(last=False)
            cached = entry.pages.pop(key, None)
            if cached is not None:
                rows, size, expires_at = cached
                if self._ttl_s > 0 and now < expires_at:
                    entry.pages[key] = cached
                    return (path, entry, revision), rows
                entry.size -= size
            return (path, entry, revision), None

    def publish(self, token, key: tuple, rows: list[sqlite3.Row]) -> None:
        if token is None or self._ttl_s <= 0:
            return
        path, entry, revision = token
        size = sum(4 * len(value) if isinstance(value, str) else
                   len(value) if isinstance(value, bytes) else 8
                   for row in rows for value in row)
        if size > 2 * 1024 * 1024:
            return
        expires_at = time.monotonic() + self._ttl_s
        with self._lock:
            if self._databases.get(path) is not entry:
                return
            current_revision = self._effective_revision(path)
            if stat_db_file_identity(path) != entry.identity or current_revision != revision:
                entry.invalidate(current_revision)
                return
            prior = entry.pages.pop(key, None)
            entry.size += size - (prior[1] if prior is not None else 0)
            entry.pages[key] = (rows, size, expires_at)
            while len(entry.pages) > 8 or entry.size > 2 * 1024 * 1024:
                entry.size -= entry.pages.popitem(last=False)[1][1]

    def clear(self) -> None:
        with self._lock:
            self._databases.clear()
            self._revisions.clear()
            self._global_revision = 0


history_pages = HistoryPageCache()
atexit.register(history_pages.clear)
