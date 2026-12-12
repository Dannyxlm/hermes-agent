"""Revision- and SWR-backed wire-response reuse for profile session listings."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextvars
from dataclasses import dataclass
import functools
import inspect
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Literal, ParamSpec

from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse, Response

from hermes_cli.session_listing import subagent_listing_scope
from persistence_assembly import profile_scope, storage_health

_MAX_ENTRIES = 32
_MAX_BODY_BYTES = 16 * 1024 * 1024
_FRESH_TTL_SECONDS = 5.0
_STALE_TTL_SECONDS = 30.0
_P = ParamSpec("_P")
_Arguments = tuple[tuple[str, Any], ...]
_Listing = Literal["sessions", "sidebar"]

_REVISION_LOCK = threading.Lock()
_PROFILE_REVISIONS: dict[str, int] = {}
_GLOBAL_REVISION = 0
_PROJECTS_TREE_REVISIONS: dict[str, int] = {}
_GLOBAL_PROJECTS_TREE_REVISION = 0


def _norm_home(profile_home: str | Path) -> str:
    try:
        return str(Path(profile_home).resolve())
    except OSError:
        return str(profile_home)


def invalidate_profile_cache(profile_home: str | Path | None = None) -> None:
    """Invalidate cached session/sidebar listings (and project tree) for one profile or all."""
    global _GLOBAL_REVISION, _GLOBAL_PROJECTS_TREE_REVISION
    with _REVISION_LOCK:
        if profile_home is None:
            _GLOBAL_REVISION += 1
            _GLOBAL_PROJECTS_TREE_REVISION += 1
        else:
            key = _norm_home(profile_home)
            _PROFILE_REVISIONS[key] = _PROFILE_REVISIONS.get(key, 0) + 1
            _PROJECTS_TREE_REVISIONS[key] = _PROJECTS_TREE_REVISIONS.get(key, 0) + 1


def invalidate_projects_tree_cache(profile_home: str | Path | None = None) -> None:
    """Invalidate cached project tree responses for one profile or all."""
    global _GLOBAL_PROJECTS_TREE_REVISION
    with _REVISION_LOCK:
        if profile_home is None:
            _GLOBAL_PROJECTS_TREE_REVISION += 1
        else:
            key = _norm_home(profile_home)
            _PROJECTS_TREE_REVISIONS[key] = _PROJECTS_TREE_REVISIONS.get(key, 0) + 1


def profile_revision(profile_home: str | Path) -> tuple[int, int]:
    key = _norm_home(profile_home)
    with _REVISION_LOCK:
        return (_GLOBAL_REVISION, _PROFILE_REVISIONS.get(key, 0))


def projects_tree_revision(profile_homes: tuple[str | Path, ...]) -> tuple[int, tuple[int, ...]]:
    keys = tuple(_norm_home(h) for h in profile_homes)
    with _REVISION_LOCK:
        return (_GLOBAL_PROJECTS_TREE_REVISION, tuple(_PROJECTS_TREE_REVISIONS.get(k, 0) for k in keys))


def _db_identity(path: Path) -> tuple[int, int] | None:
    """(st_dev, st_ino) of state.db only; ignores WAL writes so unrelated commits never bust cache."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


@dataclass(frozen=True)
class _ProfileVersion:
    name: str
    home: str
    resolved_home: str
    db_identity: tuple[int, int] | None
    revision: tuple[int, int]
    storage: str
    subagents: tuple[bool, tuple[str, ...] | None] | None


@dataclass(frozen=True)
class _Dependencies:
    arguments: _Arguments
    profiles: tuple[_ProfileVersion, ...]


@dataclass(frozen=True)
class _WireResponse:
    body: bytes
    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    built_at: float
    fresh_until: float
    stale_until: float

    def response(self) -> Response:
        response = Response(self.body, status_code=self.status)
        response.raw_headers = list(self.headers)
        return response


class _ResponseBytesCache:
    def __init__(self) -> None:
        self.entries: OrderedDict[_Dependencies, _WireResponse] = OrderedDict()
        self.body_bytes = 0
        self.latest_wall = float("-inf")
        self.lock = threading.Lock()
        self.refresh_locks = weakref.WeakValueDictionary()
        self.revalidating: set[tuple] = set()

    def refresh_lock(self, arguments: _Arguments):
        # Waiters retain the lock; idle keys disappear instead of accumulating with revisions.
        with self.lock:
            lock = self.refresh_locks.get(arguments)
            if lock is None:
                lock = self.refresh_locks[arguments] = threading.Lock()
            return lock

    def _clock(self, now: float) -> None:
        if now < self.latest_wall:
            self.entries.clear()
            self.body_bytes = 0
        self.latest_wall = now

    def get(self, dependencies: _Dependencies, now: float) -> tuple[Response | None, bool]:
        with self.lock:
            self._clock(now)
            entry = self.entries.get(dependencies)
            if entry is None:
                return None, False
            if now < entry.built_at or now >= entry.stale_until:
                self.body_bytes -= len(self.entries.pop(dependencies).body)
                return None, False
            self.entries.move_to_end(dependencies)
            is_stale = now >= entry.fresh_until
            return entry.response(), is_stale

    def put(self, dependencies: _Dependencies, entry: _WireResponse, now: float) -> None:
        with self.lock:
            self._clock(now)
            if now < entry.built_at or now >= entry.stale_until or len(entry.body) > _MAX_BODY_BYTES:
                return
            previous = self.entries.pop(dependencies, None)
            if previous is not None:
                self.body_bytes -= len(previous.body)
            self.entries[dependencies] = entry
            self.body_bytes += len(entry.body)
            while len(self.entries) > _MAX_ENTRIES or self.body_bytes > _MAX_BODY_BYTES:
                self.body_bytes -= len(self.entries.popitem(last=False)[1].body)

    def try_begin_revalidate(self, key: tuple) -> bool:
        with self.lock:
            if key in self.revalidating:
                return False
            self.revalidating.add(key)
            return True

    def finish_revalidate(self, key: tuple) -> None:
        with self.lock:
            self.revalidating.discard(key)


def _dependencies(arguments: Mapping[str, Any], listing: _Listing) -> _Dependencies:
    from hermes_cli.web_routers import profiles

    source: str | None = None
    sources: list[str] | None = None
    if listing == "sidebar":
        targets = profiles._scoped_profile_targets(
            "GET /api/profiles/sessions/sidebar", arguments["recents_profile"])
        excluded = [s for s in (arguments["recents_exclude"] or "").split(",") if s.strip()] or None
    else:
        profile = arguments["profile"]
        targets = ([profiles._cron_profile_home(profile)] if profile and profile != "all"
                   else profiles._profile_targets("GET /api/profiles/sessions"))
        source = arguments["source"] or None
        sources = profiles._csv_list(arguments["sources"]) or None
        excluded = profiles._csv_list(arguments["exclude_sources"]) or None
    versions = []
    for name, home in targets:
        home = Path(home)
        db_path = home / "state.db"
        db_id = _db_identity(db_path)
        scope = (subagent_listing_scope(home, source=source, sources=sources, exclude_sources=excluded)
                 if db_id is not None else None)
        versions.append(_ProfileVersion(
            name, str(home), _norm_home(home), db_id, profile_revision(home),
            storage_health(profile_scope(home=home)).storage_state().value,
            (scope[0], tuple(scope[1]) if scope[1] is not None else None) if scope is not None else None))
    return _Dependencies(tuple(arguments.items()), tuple(versions))


def _active_deadline(result: dict[str, Any], listing: _Listing) -> float:
    groups = ([result.get("sessions", [])] if listing == "sessions" else
              [result.get(key, {}).get("sessions", []) for key in ("recents", "cron", "messaging")])
    return min((row.get("last_active", row.get("started_at", 0)) + 300
                for rows in groups for row in rows if row.get("is_active")), default=float("inf"))


def profile_sessions_response_cache(listing: _Listing) -> Callable[[Callable[_P, Any]], Callable[_P, Any]]:
    """Cache only stable, successful compact responses with SWR + explicit mutation invalidation."""
    def decorate(func: Callable[_P, Any]) -> Callable[_P, Any]:
        signature = inspect.signature(func)
        cache = _ResponseBytesCache()

        def _build_and_store(arg_key: _Arguments, arguments: Mapping[str, Any],
                             args: tuple, kwargs: dict) -> Any:
            with cache.refresh_lock(arg_key):
                dependencies = _dependencies(arguments, listing)
                started = time.time()
                cached, is_stale = cache.get(dependencies, started)
                if cached is not None and not is_stale:
                    return cached
                result = func(*args, **kwargs)
                if not isinstance(result, dict):
                    return result
                response = JSONResponse(jsonable_encoder(result))
                if result.get("errors") or result.get("storage") or result.get("profiles_failed"):
                    return response
                if dependencies == _dependencies(arguments, listing):
                    active_deadline = _active_deadline(result, listing)
                    fresh_ttl = max(0.0, _FRESH_TTL_SECONDS)
                    stale_ttl = max(fresh_ttl, _STALE_TTL_SECONDS) if fresh_ttl > 0 else 0.0
                    fresh_until = min(started + fresh_ttl, active_deadline)
                    stale_until = min(started + stale_ttl, active_deadline)
                    cache.put(dependencies, _WireResponse(
                        bytes(response.body), response.status_code, tuple(response.raw_headers),
                        started, fresh_until, stale_until), time.time())
                return response

        def _schedule_revalidate(arg_key: _Arguments, dependencies: _Dependencies,
                                 arguments: Mapping[str, Any], args: tuple, kwargs: dict) -> None:
            reval_key = (arg_key, dependencies)
            if not cache.try_begin_revalidate(reval_key):
                return
            ctx = contextvars.copy_context()

            def _bg() -> None:
                try:
                    _build_and_store(arg_key, arguments, args, kwargs)
                except Exception:
                    pass
                finally:
                    cache.finish_revalidate(reval_key)

            threading.Thread(target=lambda: ctx.run(_bg),
                             name=f"profile-{listing}-swr", daemon=True).start()

        @functools.wraps(func)
        def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> Any:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            arguments = bound.arguments
            if _FRESH_TTL_SECONDS <= 0:
                return func(*args, **kwargs)
            if listing == "sidebar":
                from hermes_cli.web_routers import profiles
                if getattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0) <= 0:
                    return func(*args, **kwargs)
            if listing == "sessions" and (
                arguments["full"] or arguments["archived"] not in ("exclude", "only", "include")
                or arguments["order"] not in ("created", "recent")
            ):
                return func(*args, **kwargs)
            arg_key = tuple(arguments.items())
            dependencies = _dependencies(arguments, listing)
            cached, is_stale = cache.get(dependencies, time.time())
            if cached is not None:
                if is_stale:
                    _schedule_revalidate(arg_key, dependencies, arguments, args, kwargs)
                return cached
            return _build_and_store(arg_key, arguments, args, kwargs)

        return wrapped

    return decorate
