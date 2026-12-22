"""Bounded read-only page reuse keyed by DB file identity, SQLite data_version, explicit invalidation, and TTL."""

from __future__ import annotations

import atexit
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from hermes_cli.sqlite_safe_read import close_data_version_probes, sqlite_data_version_token
from sqlite_support import stat_db_file_identity

_HISTORY_CACHE_TTL_S = 15.0


@dataclass
class _DatabasePages:
    identity: tuple[int, int]
    revision: int
    data_version: tuple[tuple[int, int], int, int]
    pages: OrderedDict = field(default_factory=OrderedDict)
    size: int = 0

    def invalidate(
        self,
        revision: int,
        data_version: tuple[tuple[int, int], int, int] | None = None,
    ) -> None:
        self.revision = revision
        if data_version is not None:
            self.data_version = data_version
        self.pages.clear()
        self.size = 0


class HistoryPageCache:
    """Keep at most eight databases and 2 MiB of page data per database.

    Validated on both lookup and publication by the full ``sqlite_data_version_token``
    (``(file_identity, probe_generation, PRAGMA data_version)``), file replacement
    (``stat_db_file_identity``), explicit write/mutation hooks (per-DB revision counter),
    and a bounded TTL. Bypasses caching completely whenever ``sqlite_data_version_token``
    returns ``None``. Never retains persistent ``StoreHolder`` handles.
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
        replaced = False
        with self._lock:
            entry = self._databases.get(path)
            if entry is None:
                return
            if stat_db_file_identity(path) != entry.identity:
                del self._databases[path]
                replaced = True
        if replaced:
            close_data_version_probes(path)

    def lookup(self, path: Path, identity: tuple[int, int] | None, key: tuple):
        """Return a publication token and cached rows for the borrowed connection."""
        path = Path(path).resolve()
        if identity is None:
            return None, None
        dv_token = sqlite_data_version_token(path)
        if dv_token is None or dv_token[0] != identity:
            return None, None
        now = time.monotonic()
        with self._lock:
            if identity != stat_db_file_identity(path):
                return None, None
            revision = self._effective_revision(path)
            entry = self._databases.pop(path, None)
            if entry is not None and entry.identity != identity:
                entry = None
            if entry is None:
                entry = _DatabasePages(identity, revision, dv_token)
            elif entry.revision != revision or entry.data_version != dv_token:
                entry.invalidate(revision, dv_token)
            self._databases[path] = entry
            while len(self._databases) > 8:
                self._databases.popitem(last=False)
            cached = entry.pages.pop(key, None)
            if cached is not None:
                rows, size, expires_at = cached
                if self._ttl_s > 0 and now < expires_at:
                    entry.pages[key] = cached
                    return (path, entry, revision, dv_token), rows
                entry.size -= size
            return (path, entry, revision, dv_token), None

    def publish(self, token, key: tuple, rows: Sequence[Sequence[Any]]) -> None:
        if token is None or self._ttl_s <= 0:
            return
        path, entry, revision, dv_token = token
        size = sum(4 * len(value) if isinstance(value, str) else
                   len(value) if isinstance(value, bytes) else 8
                   for row in rows for value in row)
        if size > 2 * 1024 * 1024:
            return
        current_dv = sqlite_data_version_token(path)
        if current_dv is None or current_dv != dv_token:
            with self._lock:
                if self._databases.get(path) is entry:
                    if current_dv is None:
                        self._databases.pop(path, None)
                    else:
                        entry.invalidate(self._effective_revision(path), current_dv)
            return
        expires_at = time.monotonic() + self._ttl_s
        with self._lock:
            if self._databases.get(path) is not entry:
                return
            current_revision = self._effective_revision(path)
            if (
                stat_db_file_identity(path) != entry.identity
                or current_revision != revision
                or entry.data_version != dv_token
            ):
                entry.invalidate(current_revision, current_dv)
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
