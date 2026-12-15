"""Revision- and SWR-backed wire-response reuse for profile session listings."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextvars
from dataclasses import dataclass, field
import functools
import inspect
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Literal, ParamSpec

from starlette.responses import Response

from hermes_cli.read_plane_mode import is_read_plane_only
from hermes_cli.session_listing import subagent_listing_scope
from hermes_cli.sqlite_safe_read import sqlite_data_version_token, sqlite_state_meta_int
from hermes_cli.web_routers._common import session_json_response
from hermes_constants import get_hermes_home_override
from persistence_assembly import profile_scope, storage_health, store_location

_MAX_ENTRIES = 32
_MAX_BODY_BYTES = 16 * 1024 * 1024
_FRESH_TTL_SECONDS = 5.0
_STALE_TTL_SECONDS = 30.0
_REVALIDATE_MIN_INTERVAL_S = 5.0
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


def db_file_identity(path: Path | None) -> object:
    """Hard store identity based on existence and (st_dev, st_ino).

    Missing files share ``None``; transient stat failures return a fresh sentinel so
    they never match an existing cache entry.
    """
    if path is None:
        return object()
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return object()
    return (st.st_dev, st.st_ino)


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


def listing_state_revision(path: Path | None) -> object:
    """Durable cross-process ``sessions_list_revision`` for read-plane Hard Identity Keys.

    Returns ``None`` on the primary gateway (:9120) so there is zero extra query overhead.
    In read-plane mode (:9121), reads ``state_meta['sessions_list_revision']`` read-only;
    returns ``None`` when the DB/row does not exist and a fresh ``object()`` sentinel on
    transient errors so errors never match a stale entry.
    """
    if not is_read_plane_only():
        return None
    if path is None:
        return object()
    ok, revision = sqlite_state_meta_int(path, "sessions_list_revision")
    return revision if ok else object()


@dataclass(frozen=True)
class _ProfileVersion:
    name: str
    home: str
    resolved_home: str
    db_identity: object
    revision: tuple[int, int]
    storage: str
    subagents: tuple[bool, tuple[str, ...] | None] | None
    list_revision: Any = None


@dataclass(frozen=True)
class ListingSnapshot:
    """Hard identity key + non-compared soft freshness validator for a wire response."""

    arguments: _Arguments
    profiles: tuple[_ProfileVersion, ...]
    bound_home: str | None
    targets: tuple[tuple[str, Path], ...]
    projects: tuple[Any, ...] = ()
    exclusions: tuple[tuple[str, tuple[str, ...] | None], ...] = ()
    soft_validator: tuple[Any, ...] = field(default=(), compare=False, repr=False)


def _snapshot_is_strictly_older(candidate: ListingSnapshot, newer: ListingSnapshot) -> bool:
    """Return True when ``candidate`` and ``newer`` share target scope but ``candidate`` has
    strictly older explicit-mutation revisions (used to prevent stale builds overwriting newer
    explicit invalidations)."""
    if candidate.arguments != newer.arguments or candidate.bound_home != newer.bound_home:
        return False
    if candidate.profiles or newer.profiles:
        if len(candidate.profiles) != len(newer.profiles):
            return False
        if any(
            a.resolved_home != b.resolved_home or a.db_identity != b.db_identity
            for a, b in zip(candidate.profiles, newer.profiles)
        ):
            return False
        def _rev_key(p: _ProfileVersion) -> tuple[tuple[int, int], int] | None:
            if p.list_revision is None:
                return (p.revision, -1)
            if isinstance(p.list_revision, int) and not isinstance(p.list_revision, bool):
                return (p.revision, p.list_revision)
            return None

        revs_old_raw = [_rev_key(p) for p in candidate.profiles]
        revs_new_raw = [_rev_key(p) for p in newer.profiles]
        revs_old = [r for r in revs_old_raw if r is not None]
        revs_new = [r for r in revs_new_raw if r is not None]
        if len(revs_old) != len(revs_old_raw) or len(revs_new) != len(revs_new_raw):
            return False
        return all(o <= n for o, n in zip(revs_old, revs_new)) and any(
            o < n for o, n in zip(revs_old, revs_new)
        )
    if candidate.projects and newer.projects:
        if len(candidate.projects) >= 2 and len(newer.projects) >= 2:
            old_owners, new_owners = candidate.projects[1], newer.projects[1]
            if (
                not isinstance(old_owners, tuple)
                or not isinstance(new_owners, tuple)
                or len(old_owners) != len(new_owners)
            ):
                return False
            for old_o, new_o in zip(old_owners, new_owners):
                if (
                    not isinstance(old_o, tuple)
                    or not isinstance(new_o, tuple)
                    or len(old_o) < 4
                    or len(new_o) < 4
                    or old_o[2] != new_o[2]
                    or old_o[3] != new_o[3]
                ):
                    return False
        old_rev = candidate.projects[0]
        new_rev = newer.projects[0]
        if (isinstance(old_rev, tuple) and isinstance(new_rev, tuple)
                and len(old_rev) == 2 and len(new_rev) == 2):
            old_g, old_p = old_rev
            new_g, new_p = new_rev
            if isinstance(old_p, tuple) and isinstance(new_p, tuple) and len(old_p) == len(new_p):
                return (
                    new_g >= old_g
                    and all(o <= n for o, n in zip(old_p, new_p))
                    and (new_g > old_g or any(o < n for o, n in zip(old_p, new_p)))
                )
    return False


@dataclass(frozen=True)
class _WireResponse:
    body: bytes
    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    built_at: float
    fresh_until: float
    stale_until: float
    finished: float
    soft_validator: tuple[Any, ...] = ()
    build_seq: int = 0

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
        self.last_revalidate_wall: dict[_Arguments, float] = {}
        self._next_seq = 0

    def next_build_seq(self) -> int:
        with self.lock:
            self._next_seq += 1
            return self._next_seq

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
            self.last_revalidate_wall.clear()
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
            soft_drifted = dependencies.soft_validator != entry.soft_validator
            ttl_stale = now >= entry.fresh_until
            is_stale = (ttl_stale or soft_drifted) and not joined
        return entry.response(), is_stale

    def evict(self, dependencies: ListingSnapshot) -> None:
        with self.lock:
            previous = self.entries.pop(dependencies, None)
            if previous is not None:
                self.body_bytes -= len(previous.body)

    def put(
        self,
        dependencies: ListingSnapshot,
        entry: _WireResponse,
        *,
        current_soft: tuple[Any, ...] | None = None,
        clear_revalidate_throttle: bool = False,
        arg_key: _Arguments | None = None,
    ) -> None:
        with self.lock:
            now = self._clock()
            if now < entry.built_at or now >= entry.stale_until or len(entry.body) > _MAX_BODY_BYTES:
                return
            expired_keys = [
                existing_key
                for existing_key, existing_entry in self.entries.items()
                if now < existing_entry.built_at or now >= existing_entry.stale_until
            ]
            for expired_key in expired_keys:
                self.body_bytes -= len(self.entries.pop(expired_key).body)
            for existing_key in self.entries:
                if _snapshot_is_strictly_older(dependencies, existing_key):
                    return
            previous = self.entries.get(dependencies)
            if previous is not None:
                if previous.build_seq > entry.build_seq or previous.built_at > entry.built_at:
                    return
                if (
                    current_soft is not None
                    and previous.soft_validator == current_soft
                    and entry.soft_validator != current_soft
                ):
                    return
            obsolete_keys = [
                existing_key
                for existing_key in self.entries
                if existing_key != dependencies and _snapshot_is_strictly_older(existing_key, dependencies)
            ]
            for obsolete_key in obsolete_keys:
                self.body_bytes -= len(self.entries.pop(obsolete_key).body)
            previous = self.entries.pop(dependencies, None)
            if previous is not None:
                self.body_bytes -= len(previous.body)
            self.entries[dependencies] = entry
            self.body_bytes += len(entry.body)
            if clear_revalidate_throttle and arg_key is not None:
                self.last_revalidate_wall.pop(arg_key, None)
            while len(self.entries) > _MAX_ENTRIES or self.body_bytes > _MAX_BODY_BYTES:
                self.body_bytes -= len(self.entries.popitem(last=False)[1].body)

    def try_begin_revalidate(self, key: tuple) -> bool:
        with self.lock:
            if key in self.revalidating:
                return False
            arg_key = key[0] if isinstance(key, tuple) and len(key) >= 1 else key
            now = self._clock()
            min_interval = (
                min(_REVALIDATE_MIN_INTERVAL_S, max(0.0, _FRESH_TTL_SECONDS))
                if _FRESH_TTL_SECONDS > 0
                else _REVALIDATE_MIN_INTERVAL_S
            )
            last_wall = self.last_revalidate_wall.get(arg_key)
            if last_wall is not None and 0 <= (now - last_wall) < min_interval:
                return False
            self.revalidating.add(key)
            self.last_revalidate_wall[arg_key] = now
            return True

    def finish_revalidate(self, key: tuple) -> None:
        with self.lock:
            self.revalidating.discard(key)


def _dependencies(arguments: Mapping[str, Any], listing: _Listing) -> ListingSnapshot:
    from hermes_cli.web_routers import profiles

    if listing == "projects":
        targets = profiles._scoped_profile_targets("GET /api/profiles/projects/tree", arguments["profile"])
        revision = projects_tree_revision(tuple(home for _, home in targets))
        states = [profiles._project_owner_snapshot(name, home) for name, home in targets]
        owners = tuple(version for version, _, _ in states)
        exclusions = tuple((name, paths) for (name, _), (_, paths, _) in zip(targets, states))
        soft_versions = tuple(soft for _, _, soft in states)
        return ListingSnapshot(
            tuple(arguments.items()), (), get_hermes_home_override(), tuple(targets),
            (revision, owners), exclusions, soft_validator=soft_versions,
        )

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
        source = arguments.get("source") or None
        sources = profiles._csv_list(arguments.get("sources")) or None
        excluded = profiles._csv_list(arguments.get("exclude_sources")) or None
    versions = []
    soft_versions = []
    for name, home in targets:
        home = Path(home)
        owner = profile_scope(home=home)
        state_db = store_location(owner)
        db_id = db_file_identity(state_db)
        db_ver = listing_db_version(state_db)
        scope = (subagent_listing_scope(home, source=source, sources=sources, exclude_sources=excluded)
                 if db_ver is not None else None)
        versions.append(_ProfileVersion(
            name, str(home), _norm_home(home), db_id, profile_revision(home),
            storage_health(owner).storage_state().value,
            (scope[0], tuple(scope[1]) if scope[1] is not None else None) if scope is not None else None,
            list_revision=listing_state_revision(state_db)))
        soft_versions.append((name, db_ver))
    return ListingSnapshot(
        tuple(arguments.items()), tuple(versions), get_hermes_home_override(), tuple(targets),
        soft_validator=tuple(soft_versions),
    )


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

        def _build_and_store(
            arg_key: _Arguments,
            arguments: Mapping[str, Any],
            args: tuple,
            kwargs: dict,
            *,
            revalidate: bool = False,
            expected_hard_key: ListingSnapshot | None = None,
        ) -> Any:
            arrived = time.monotonic()

            def lookup():
                dependencies = _dependencies(arguments, listing)
                cached, is_stale = cache.get(dependencies, waiting_since=arrived)
                if not revalidate and cached is not None and is_stale:
                    _schedule_revalidate(arg_key, dependencies, arguments, args, kwargs)
                return dependencies, cached, is_stale

            # Resolve owners once before a build and once when publishing.
            # Readers may still use a hit while a background refresh holds the gate.
            gate = cache.refresh_lock(arg_key)
            if not gate.acquire(blocking=False):
                if not revalidate:
                    _, cached, _ = lookup()
                    if cached is not None:
                        return cached
                gate.acquire()
            try:
                dependencies, cached, is_stale = lookup()
                if revalidate:
                    if expected_hard_key is not None and dependencies != expected_hard_key:
                        cache.evict(expected_hard_key)
                        return None
                    if cached is not None and not is_stale:
                        return cached
                elif cached is not None:
                    return cached

                build_seq = cache.next_build_seq()
                started = time.time()
                pre_soft = dependencies.soft_validator
                # A separate read of the roster or policy can fail briefly, then
                # recover before publication and leave partial rows under a healthy key.
                call_kwargs = kwargs.copy()
                call_kwargs["snapshot"] = dependencies
                try:
                    result = func(*args, **call_kwargs)
                except Exception:
                    if expected_hard_key is not None:
                        cache.evict(expected_hard_key)
                    cache.evict(dependencies)
                    raise
                if not isinstance(result, dict):
                    if expected_hard_key is not None:
                        cache.evict(expected_hard_key)
                    return result
                response = session_json_response(result)
                if result.get("errors") or result.get("storage") or result.get("profiles_failed"):
                    if expected_hard_key is not None:
                        cache.evict(expected_hard_key)
                    cache.evict(dependencies)
                    return response
                post_deps = _dependencies(arguments, listing)
                if dependencies == post_deps:
                    active_deadline = _active_deadline(result, listing)
                    fresh_ttl = max(0.0, _FRESH_TTL_SECONDS)
                    stale_ttl = max(fresh_ttl, _STALE_TTL_SECONDS) if fresh_ttl > 0 else 0.0
                    # Give a validated result a quiet interval even when the scan
                    # took longer than that interval. Git and filesystem changes
                    # can escape the revision key, so never move the hard deadline.
                    stale_until = min(started + stale_ttl, active_deadline)
                    fresh_until = min(time.time() + fresh_ttl, stale_until)
                    cache.put(
                        dependencies,
                        _WireResponse(
                            bytes(response.body),
                            response.status_code,
                            tuple(response.raw_headers),
                            started,
                            fresh_until,
                            stale_until,
                            time.monotonic(),
                            soft_validator=pre_soft,
                            build_seq=build_seq,
                        ),
                        current_soft=post_deps.soft_validator,
                        clear_revalidate_throttle=not revalidate,
                        arg_key=arg_key,
                    )
                else:
                    if expected_hard_key is not None:
                        cache.evict(expected_hard_key)
                    cache.evict(dependencies)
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
                    _build_and_store(
                        arg_key,
                        arguments,
                        args,
                        kwargs,
                        revalidate=True,
                        expected_hard_key=dependencies,
                    )
                except Exception:
                    cache.evict(dependencies)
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
                arguments.get("full") or arguments.get("archived", "exclude") not in ("exclude", "only", "include")
                or arguments.get("order", "recent") not in ("created", "recent")
            ):
                return func(*args, **kwargs)
            arg_key = tuple(arguments.items())
            return _build_and_store(arg_key, arguments, args, kwargs)

        return wrapped

    return decorate
