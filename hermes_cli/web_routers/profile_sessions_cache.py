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

from starlette.responses import Response

from hermes_cli.session_listing import subagent_listing_scope
from hermes_cli.sqlite_safe_read import sqlite_data_version_token
from hermes_cli.web_routers._common import session_json_response
from hermes_constants import get_hermes_home_override
from persistence_assembly import profile_scope, storage_health, store_location

_MAX_ENTRIES = 32
_MAX_BODY_BYTES = 16 * 1024 * 1024
_FRESH_TTL_SECONDS = 5.0
_STALE_TTL_SECONDS = 30.0
_P = ParamSpec("_P")
_Arguments = tuple[tuple[str, Any], ...]
_Listing = Literal["sessions", "sidebar", "projects"]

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
    key = _norm_home(profile_home) if profile_home is not None else None
    with _REVISION_LOCK:
        if key is None:
            _GLOBAL_REVISION += 1
            _GLOBAL_PROJECTS_TREE_REVISION += 1
        else:
            _PROFILE_REVISIONS[key] = _PROFILE_REVISIONS.get(key, 0) + 1
            _PROJECTS_TREE_REVISIONS[key] = _PROJECTS_TREE_REVISIONS.get(key, 0) + 1


def invalidate_projects_tree_cache(profile_home: str | Path | None = None) -> None:
    """Invalidate cached project tree responses for one profile or all."""
    global _GLOBAL_PROJECTS_TREE_REVISION
    key = _norm_home(profile_home) if profile_home is not None else None
    with _REVISION_LOCK:
        if key is None:
            _GLOBAL_PROJECTS_TREE_REVISION += 1
        else:
            _PROJECTS_TREE_REVISIONS[key] = _PROJECTS_TREE_REVISIONS.get(key, 0) + 1


def profile_revision(profile_home: str | Path) -> tuple[int, int]:
    key = _norm_home(profile_home)
    with _REVISION_LOCK:
        return (_GLOBAL_REVISION, _PROFILE_REVISIONS.get(key, 0))


def projects_tree_revision(profile_homes: tuple[str | Path, ...]) -> tuple[int, tuple[int, ...]]:
    keys = tuple(_norm_home(h) for h in profile_homes)
    with _REVISION_LOCK:
        return (_GLOBAL_PROJECTS_TREE_REVISION, tuple(_PROJECTS_TREE_REVISIONS.get(k, 0) for k in keys))


def listing_db_version(path: Path | None) -> object:
    """A missing file is a stable empty input. A failed probe is never a hit.

    A watcher notice can be throttled or absent. The tracked reader detects
    commits from other connections, even when a WAL frame is reused in place.
    """
    if path is None:
        return object()
    try:
        path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return object()
    return sqlite_data_version_token(path) or object()


@dataclass(frozen=True)
class _ProfileVersion:
    name: str
    home: str
    resolved_home: str
    db_version: object
    revision: tuple[int, int]
    storage: str
    subagents: tuple[bool, tuple[str, ...] | None] | None


@dataclass(frozen=True)
class ListingSnapshot:
    """The exact owners, visibility and store revisions behind a wire response."""

    arguments: _Arguments
    profiles: tuple[_ProfileVersion, ...]
    bound_home: str | None
    targets: tuple[tuple[str, Path], ...]
    projects: tuple = ()
    exclusions: tuple[tuple[str, tuple[str, ...] | None], ...] = ()


@dataclass(frozen=True)
class _WireResponse:
    body: bytes
    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    built_at: float
    fresh_until: float
    stale_until: float
    finished: float

    def response(self) -> Response:
        response = Response(self.body, status_code=self.status)
        response.raw_headers = list(self.headers)
        return response


class _ResponseBytesCache:
    def __init__(self) -> None:
        self.entries: OrderedDict[ListingSnapshot, _WireResponse] = OrderedDict()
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

    def _clock(self) -> float:
        # Sample under the lock. Two workers can acquire it in the opposite
        # order to their arrival, which must not look like clock rollback.
        now = time.time()
        if now < self.latest_wall:
            self.entries.clear()
            self.body_bytes = 0
        self.latest_wall = now
        return now

    def get(self, dependencies: ListingSnapshot, *, waiting_since: float | None = None
            ) -> tuple[Response | None, bool]:
        with self.lock:
            now = self._clock()
            entry = self.entries.get(dependencies)
            if entry is None:
                return None, False
            if now < entry.built_at or now >= entry.stale_until:
                self.body_bytes -= len(self.entries.pop(dependencies).body)
                return None, False
            self.entries.move_to_end(dependencies)
            # A queued caller may resume after the fresh window. It can still
            # share the response it waited for until the hard deadline.
            joined = waiting_since is not None and waiting_since < entry.finished
            is_stale = now >= entry.fresh_until and not joined
        return entry.response(), is_stale

    def put(self, dependencies: ListingSnapshot, entry: _WireResponse) -> None:
        with self.lock:
            now = self._clock()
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


def _dependencies(arguments: Mapping[str, Any], listing: _Listing) -> ListingSnapshot:
    from hermes_cli.web_routers import profiles

    if listing == "projects":
        targets = profiles._scoped_profile_targets("GET /api/profiles/projects/tree", arguments["profile"])
        revision = projects_tree_revision(tuple(home for _, home in targets))
        states = [profiles._project_owner_version(name, home) for name, home in targets]
        owners = tuple(version for version, _ in states)
        exclusions = tuple((name, paths) for (name, _), (_, paths) in zip(targets, states))
        return ListingSnapshot(tuple(arguments.items()), (), get_hermes_home_override(), tuple(targets),
                               (revision, owners), exclusions)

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
        owner = profile_scope(home=home)
        db_id = listing_db_version(store_location(owner))
        scope = (subagent_listing_scope(home, source=source, sources=sources, exclude_sources=excluded)
                 if db_id is not None else None)
        versions.append(_ProfileVersion(
            name, str(home), _norm_home(home), db_id, profile_revision(home),
            storage_health(owner).storage_state().value,
            (scope[0], tuple(scope[1]) if scope[1] is not None else None) if scope is not None else None))
    return ListingSnapshot(tuple(arguments.items()), tuple(versions), get_hermes_home_override(), tuple(targets))


def _active_deadline(result: dict[str, Any], listing: _Listing) -> float:
    if listing == "projects":
        return float("inf")  # no time-relative activity flags in this listing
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
                             args: tuple, kwargs: dict, *, revalidate: bool = False) -> Any:
            arrived = time.monotonic()

            def lookup():
                dependencies = _dependencies(arguments, listing)
                cached, is_stale = cache.get(dependencies, waiting_since=arrived)
                if cached is not None and is_stale:
                    if revalidate:
                        return dependencies, None
                    _schedule_revalidate(arg_key, dependencies, arguments, args, kwargs)
                return dependencies, cached

            # Resolve owners once before a build and once when publishing.
            # Readers may still use a hit while the background refresh runs.
            gate = cache.refresh_lock(arg_key)
            if not gate.acquire(blocking=False):
                if not revalidate:
                    _, cached = lookup()
                    if cached is not None:
                        return cached
                gate.acquire()
            try:
                dependencies, cached = lookup()
                if cached is not None:
                    return cached
                started = time.time()
                # A separate read of the roster or policy can fail briefly, then
                # recover before publication and leave partial rows under a healthy key.
                call_kwargs = kwargs.copy()
                call_kwargs["snapshot"] = dependencies
                result = func(*args, **call_kwargs)
                if not isinstance(result, dict):
                    return result
                response = session_json_response(result)
                if result.get("errors") or result.get("storage") or result.get("profiles_failed"):
                    return response
                if dependencies == _dependencies(arguments, listing):
                    active_deadline = _active_deadline(result, listing)
                    fresh_ttl = max(0.0, _FRESH_TTL_SECONDS)
                    stale_ttl = max(fresh_ttl, _STALE_TTL_SECONDS) if fresh_ttl > 0 else 0.0
                    # Give a validated result a quiet interval even when the scan
                    # took longer than that interval. Git and filesystem changes
                    # can escape the revision key, so never move the hard deadline.
                    stale_until = min(started + stale_ttl, active_deadline)
                    fresh_until = min(time.time() + fresh_ttl, stale_until)
                    cache.put(dependencies, _WireResponse(
                        bytes(response.body), response.status_code, tuple(response.raw_headers),
                        started, fresh_until, stale_until, time.monotonic()))
                return response
            finally:
                gate.release()

        def _schedule_revalidate(arg_key: _Arguments, dependencies: ListingSnapshot,
                                 arguments: Mapping[str, Any], args: tuple, kwargs: dict) -> None:
            reval_key = (arg_key, dependencies)
            if not cache.try_begin_revalidate(reval_key):
                return
            ctx = contextvars.copy_context()

            def _bg() -> None:
                try:
                    _build_and_store(arg_key, arguments, args, kwargs, revalidate=True)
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
            if listing in ("sidebar", "projects"):
                from hermes_cli.web_routers import profiles
                if getattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0) <= 0:
                    return func(*args, **kwargs)
            if listing == "sessions" and (
                arguments["full"] or arguments["archived"] not in ("exclude", "only", "include")
                or arguments["order"] not in ("created", "recent")
            ):
                return func(*args, **kwargs)
            arg_key = tuple(arguments.items())
            return _build_and_store(arg_key, arguments, args, kwargs)

        return wrapped

    return decorate
