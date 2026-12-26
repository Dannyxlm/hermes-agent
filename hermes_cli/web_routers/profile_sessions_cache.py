"""Revision- and SWR-backed wire-response reuse for profile session listings."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import closing
import contextvars
from dataclasses import dataclass, field
import functools
import inspect
import json
import os
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Literal, ParamSpec

from starlette.responses import Response

from hermes_cli.read_plane_mode import is_read_plane_only
from hermes_cli.session_listing import subagent_listing_scope
from hermes_cli.sqlite_safe_read import UntrackableConnectionError, connect_tracked, sqlite_data_version_token, sqlite_state_meta_int
from hermes_cli.web_routers._common import session_json_response
from hermes_constants import get_hermes_home_override
from persistence_assembly import profile_scope, storage_health, store_location
from sqlite_support import read_only_db_uri

_MAX_ENTRIES = 32
_MAX_BODY_BYTES = 16 * 1024 * 1024
_FRESH_TTL_SECONDS = 5.0
_STALE_TTL_SECONDS = 30.0
_READ_PLANE_STALE_TTL_SECONDS = 600.0
_REVALIDATE_MIN_INTERVAL_S = 5.0
MIN_REVISION_HEADER = "X-Hermes-Min-Revision"
CACHE_STALE_HEADER = "X-Hermes-Cache-Stale"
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
class _StoreRevisionState:
    """Atomic read-only snapshot of a profile store's durable revisions and schema cookie."""

    list_revision: int | None
    structure_revision: int | None
    schema_cookie: int | None


@dataclass(frozen=True)
class _MinRevisionFloor:
    """Parsed ``X-Hermes-Min-Revision`` floor request."""

    global_floor: tuple[int, int | None] | None = None
    per_profile: tuple[tuple[str, int, int | None], ...] = ()

    def for_profile(self, name: str) -> tuple[int, int | None] | None:
        for prof, rev, cookie in self.per_profile:
            if prof == name:
                return rev, cookie
        return self.global_floor


def _parse_rev_cookie_token(token: str) -> tuple[int, int | None] | None:
    text = token.strip()
    if not text:
        return None
    if "@" in text:
        parts = text.split("@", 1)
        if not parts[0].isdigit() or not parts[1].isdigit():
            return None
        return int(parts[0]), int(parts[1])
    if not text.isdigit():
        return None
    return int(text), None


def _parse_int_nonneg(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _parse_json_entry(value: Any) -> tuple[int, int | None] | None:
    if isinstance(value, dict):
        rev = _parse_int_nonneg(value.get("list_revision"))
        if rev is None:
            return None
        cookie_raw = value.get("store_schema_cookie")
        cookie = None if cookie_raw is None else _parse_int_nonneg(cookie_raw)
        return None if (cookie_raw is not None and cookie is None) else (rev, cookie)
    rev = _parse_int_nonneg(value)
    return None if rev is None else (rev, None)


def _parse_min_revision_json(text: str) -> _MinRevisionFloor | None:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data:
        return None
    if "list_revision" in data and all(
        k in ("list_revision", "structure_revision", "store_schema_cookie", "profile") for k in data
    ):
        parsed = _parse_json_entry(data)
        if parsed is None:
            return None
        prof = data.get("profile")
        if isinstance(prof, str) and prof.strip():
            return _MinRevisionFloor(per_profile=((prof.strip(), parsed[0], parsed[1]),))
        return _MinRevisionFloor(global_floor=parsed)
    entries: list[tuple[str, int, int | None]] = []
    for k, v in sorted(data.items()):
        if not isinstance(k, str) or not k.strip():
            return None
        parsed = _parse_json_entry(v)
        if parsed is None:
            return None
        entries.append((k.strip(), parsed[0], parsed[1]))
    return _MinRevisionFloor(per_profile=tuple(entries))


def parse_min_revision_header(raw: str | None) -> _MinRevisionFloor | None:
    """Parse ``X-Hermes-Min-Revision`` into a floor spec, or ``None`` when absent/unparseable."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("{"):
        return _parse_min_revision_json(text)
    if "=" not in text and "," not in text:
        parsed = _parse_rev_cookie_token(text)
        return None if parsed is None else _MinRevisionFloor(global_floor=parsed)
    entries: list[tuple[str, int, int | None]] = []
    for part in text.split(","):
        item = part.strip()
        if not item or "=" not in item:
            return None
        prof, rhs = item.split("=", 1)
        prof = prof.strip()
        parsed = _parse_rev_cookie_token(rhs) if prof else None
        if parsed is None:
            return None
        entries.append((prof, parsed[0], parsed[1]))
    return _MinRevisionFloor(per_profile=tuple(entries)) if entries else None


def read_store_revision_state(
    path: Path | None, *, force: bool = False, busy_timeout_s: float = 0.05,
) -> tuple[bool, _StoreRevisionState]:
    """Read ``(list_revision, structure_revision, schema_cookie)`` atomically read-only.

    Returns ``(True, _StoreRevisionState(None, None, None))`` outside read-plane mode when
    ``force`` is False, or when the DB file does not exist. Returns ``(False, ...)`` on transient
    read errors so callers use a fresh sentinel and never serve stale data.
    """
    empty = _StoreRevisionState(None, None, None)
    if not force and not is_read_plane_only():
        return True, empty
    if path is None:
        return False, empty
    if not path.is_file():
        return True, empty
    try:
        from tui_gateway.change_notice_log import read_store_revisions_from_conn
        uri = read_only_db_uri(path)
        with closing(connect_tracked(uri, uri=True, timeout=busy_timeout_s, tracking_path=path)) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute(f"PRAGMA busy_timeout = {max(1, int(busy_timeout_s * 1000))}")
            list_rev, struct_rev, cookie = read_store_revisions_from_conn(conn)
            return True, _StoreRevisionState(list_rev, struct_rev, cookie)
    except (sqlite3.Error, OSError, UntrackableConnectionError):
        return False, empty


def _hard_revision_key(ok: bool, state: _StoreRevisionState) -> object:
    """Hard Identity Key component for a profile store.

    Uses ``sessions_structure_revision`` when all 3 structure triggers are installed (keeping the
    Hard Key stable across routine tool-call / mark-read / activity writes), falling back cleanly
    to ``sessions_list_revision`` on unopened/unmigrated DBs.
    """
    if not ok:
        return object()
    if state.structure_revision is not None:
        return ("struct", state.structure_revision, state.schema_cookie)
    if state.list_revision is not None:
        return ("list", state.list_revision, state.schema_cookie)
    return None


_RevisionVector = tuple[tuple[str, int | None, int | None, int | None], ...]


def _entry_satisfies_floor(
    entry_vector: _RevisionVector,
    current_vector: _RevisionVector,
    floor: _MinRevisionFloor | None,
) -> bool:
    """Return True iff ``entry_vector`` is fresh enough for ``floor`` against ``current_vector``.

    - Absent or unparseable ``floor`` defaults to ``current_db_revision`` (safe for iOS/legacy).
    - ``floor`` is clamped to ``current_db_revision`` so bogus high values never thrash.
    - Cookie mismatch (restored/rebuilt DB) bypasses any stale client floor and requires current.
    """
    if not current_vector:
        return True
    entry_map = {name: (lrev, srev, cookie) for name, lrev, srev, cookie in entry_vector}
    for name, curr_list, _curr_struct, curr_cookie in current_vector:
        if curr_list is None:
            continue
        cached = entry_map.get(name)
        if cached is None:
            return False
        entry_list, _entry_struct, entry_cookie = cached
        if entry_list is None:
            return False
        if curr_cookie is not None and entry_cookie != curr_cookie:
            return False
        if floor is None:
            effective_floor = curr_list
        else:
            req = floor.for_profile(name)
            if req is None:
                effective_floor = curr_list
            else:
                req_rev, req_cookie = req
                if req_cookie is not None and curr_cookie is not None and req_cookie != curr_cookie:
                    effective_floor = curr_list
                else:
                    effective_floor = min(req_rev, curr_list)
        if entry_list < effective_floor:
            return False
    return True


def _revision_vector_is_strictly_older(
    candidate: _RevisionVector, newer: _RevisionVector,
) -> bool:
    """Return True when ``candidate`` and ``newer`` share cookies/profiles and ``candidate`` is older."""
    if not candidate or not newer or len(candidate) != len(newer):
        return False
    strictly_older = False
    for (c_name, c_list, _c_struct, c_cookie), (n_name, n_list, _n_struct, n_cookie) in zip(candidate, newer):
        if c_name != n_name or c_cookie != n_cookie:
            return False
        if c_list is None or n_list is None:
            return False
        if c_list > n_list:
            return False
        if c_list < n_list:
            strictly_older = True
    return strictly_older


def _revision_vector_drifted(
    entry_vector: _RevisionVector, current_vector: _RevisionVector,
) -> bool:
    if not current_vector:
        return False
    return entry_vector != current_vector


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
    """Hard identity key + non-compared soft freshness validator & pre-build revision vector."""

    arguments: _Arguments
    profiles: tuple[_ProfileVersion, ...]
    bound_home: str | None
    targets: tuple[tuple[str, Path], ...]
    projects: tuple[Any, ...] = ()
    exclusions: tuple[tuple[str, tuple[str, ...] | None], ...] = ()
    soft_validator: tuple[Any, ...] = field(default=(), compare=False, repr=False)
    revision_vector: _RevisionVector = field(default=(), compare=False, repr=False)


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
        def _rev_key(p: _ProfileVersion) -> tuple[tuple[int, int], str, int | None, int] | None:
            if p.list_revision is None:
                return (p.revision, "none", None, -1)
            if isinstance(p.list_revision, int) and not isinstance(p.list_revision, bool):
                return (p.revision, "int", None, p.list_revision)
            if (
                isinstance(p.list_revision, tuple)
                and len(p.list_revision) == 3
                and isinstance(p.list_revision[0], str)
                and isinstance(p.list_revision[1], int)
                and not isinstance(p.list_revision[1], bool)
            ):
                return (p.revision, p.list_revision[0], p.list_revision[2], p.list_revision[1])
            return None

        revs_old_raw = [_rev_key(p) for p in candidate.profiles]
        revs_new_raw = [_rev_key(p) for p in newer.profiles]
        revs_old = [r for r in revs_old_raw if r is not None]
        revs_new = [r for r in revs_new_raw if r is not None]
        if len(revs_old) != len(revs_old_raw) or len(revs_new) != len(revs_new_raw):
            return False
        if any(o[1] != n[1] or o[2] != n[2] for o, n in zip(revs_old, revs_new)):
            return False
        return all((o[0], o[3]) <= (n[0], n[3]) for o, n in zip(revs_old, revs_new)) and any(
            (o[0], o[3]) < (n[0], n[3]) for o, n in zip(revs_old, revs_new)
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
    revision_vector: _RevisionVector = ()

    def response(self, *, stale: bool = False) -> Response:
        response = Response(self.body, status_code=self.status)
        response.raw_headers = list(self.headers)
        if stale:
            response.headers[CACHE_STALE_HEADER] = "1"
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

    def get(
        self,
        dependencies: ListingSnapshot,
        *,
        waiting_since: float | None = None,
        floor: _MinRevisionFloor | None = None,
    ) -> tuple[Response | None, bool]:
        with self.lock:
            now = self._clock()
            entry = self.entries.get(dependencies)
            if entry is None:
                return None, False
            if now < entry.built_at or now >= entry.stale_until:
                self.body_bytes -= len(self.entries.pop(dependencies).body)
                return None, False
            if not _entry_satisfies_floor(entry.revision_vector, dependencies.revision_vector, floor):
                return None, False
            self.entries.move_to_end(dependencies)
            # A queued caller may resume after the fresh window. It can still
            # share the response it waited for until the hard deadline (as long
            # as it satisfies the caller's revision floor above).
            joined = waiting_since is not None and waiting_since < entry.finished
            soft_drifted = dependencies.soft_validator != entry.soft_validator
            rev_drifted = _revision_vector_drifted(entry.revision_vector, dependencies.revision_vector)
            ttl_stale = now >= entry.fresh_until
            is_stale = (ttl_stale or soft_drifted or rev_drifted) and not joined
            mark_stale_header = is_stale or rev_drifted
        return entry.response(stale=mark_stale_header), is_stale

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
                if _revision_vector_is_strictly_older(entry.revision_vector, previous.revision_vector):
                    return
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


def _dependencies(
    arguments: Mapping[str, Any], listing: _Listing, *, force_revisions: bool = False,
) -> ListingSnapshot:
    from hermes_cli.web_routers import profiles

    if listing == "projects":
        targets = profiles._scoped_profile_targets("GET /api/profiles/projects/tree", arguments["profile"])
        revision = projects_tree_revision(tuple(home for _, home in targets))
        states = [profiles._project_owner_snapshot(name, home, force_revisions=force_revisions)
                  for name, home in targets]
        owners = tuple(state[0] for state in states)
        exclusions = tuple((name, state[1]) for (name, _), state in zip(targets, states))
        soft_versions = tuple(state[2] for state in states)
        rev_vector = tuple(state[3] for state in states if len(state) > 3)
        return ListingSnapshot(
            tuple(arguments.items()), (), get_hermes_home_override(), tuple(targets),
            (revision, owners), exclusions, soft_validator=soft_versions,
            revision_vector=rev_vector,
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
    rev_vector_list: list[tuple[str, int | None, int | None, int | None]] = []
    for name, home in targets:
        home = Path(home)
        owner = profile_scope(home=home)
        state_db = store_location(owner)
        db_id = db_file_identity(state_db)
        db_ver = listing_db_version(state_db)
        scope = (subagent_listing_scope(home, source=source, sources=sources, exclude_sources=excluded)
                 if db_ver is not None else None)
        rev_ok, rev_state = read_store_revision_state(state_db, force=force_revisions)
        hard_rev = _hard_revision_key(rev_ok, rev_state)
        versions.append(_ProfileVersion(
            name, str(home), _norm_home(home), db_id, profile_revision(home),
            storage_health(owner).storage_state().value,
            (scope[0], tuple(scope[1]) if scope[1] is not None else None) if scope is not None else None,
            list_revision=hard_rev))
        soft_versions.append((name, db_ver))
        rev_vector_list.append((name, rev_state.list_revision, rev_state.structure_revision, rev_state.schema_cookie))
    return ListingSnapshot(
        tuple(arguments.items()), tuple(versions), get_hermes_home_override(), tuple(targets),
        soft_validator=tuple(soft_versions),
        revision_vector=tuple(rev_vector_list),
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
            floor: _MinRevisionFloor | None = None,
            force_revisions: bool = False,
        ) -> Any:
            arrived = time.monotonic()

            def _resolve_deps():
                if force_revisions:
                    return _dependencies(arguments, listing, force_revisions=True)
                return _dependencies(arguments, listing)

            def lookup():
                dependencies = _resolve_deps()
                cached, is_stale = cache.get(dependencies, waiting_since=arrived, floor=floor)
                if not revalidate and cached is not None and is_stale:
                    _schedule_revalidate(
                        arg_key, dependencies, arguments, args, kwargs,
                        force_revisions=force_revisions,
                    )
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
                pre_rev_vector = dependencies.revision_vector
                # A separate read of the roster or policy can fail briefly, then
                # recover before publication and leave partial rows under a healthy key.
                call_kwargs = kwargs.copy()
                call_kwargs["snapshot"] = dependencies
                call_kwargs.pop("min_revision_header", None)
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
                post_deps = _resolve_deps()
                if dependencies == post_deps:
                    active_deadline = _active_deadline(result, listing)
                    fresh_ttl = max(0.0, _FRESH_TTL_SECONDS)
                    base_stale_ttl = _READ_PLANE_STALE_TTL_SECONDS if is_read_plane_only() else _STALE_TTL_SECONDS
                    stale_ttl = max(fresh_ttl, base_stale_ttl) if fresh_ttl > 0 else 0.0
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
                            revision_vector=pre_rev_vector,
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

        def _schedule_revalidate(
            arg_key: _Arguments,
            dependencies: ListingSnapshot,
            arguments: Mapping[str, Any],
            args: tuple,
            kwargs: dict,
            *,
            force_revisions: bool = False,
        ) -> None:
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
                        floor=None,
                        force_revisions=force_revisions,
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
            arguments = dict(bound.arguments)
            # Strictly strip X-Hermes-Min-Revision header BEFORE cache/singleflight key derivation!
            min_revision_raw = arguments.pop("min_revision_header", None)
            arguments.pop("snapshot", None)
            if _FRESH_TTL_SECONDS <= 0:
                return func(*args, **kwargs)
            if listing in ("sidebar", "projects"):
                from hermes_cli.web_routers import profiles
                if getattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0) <= 0:
                    return func(*args, **kwargs)
            if listing == "sessions" and (
                arguments.get("full") or arguments.get("archived", "exclude") not in ("exclude", "only", "include")
                or arguments.get("settled", "include") not in ("include", "exclude", "only")
                or arguments.get("order", "recent") not in ("created", "recent")
                or arguments.get("settled_cursor") is not None
            ):
                return func(*args, **kwargs)
            if listing in ("sidebar", "projects") and (
                arguments.get("settled", "include") not in ("include", "exclude", "only")
            ):
                return func(*args, **kwargs)
            floor = parse_min_revision_header(min_revision_raw)
            force_revisions = min_revision_raw is not None
            arg_key = tuple(arguments.items())
            return _build_and_store(
                arg_key,
                arguments,
                args,
                kwargs,
                floor=floor,
                force_revisions=force_revisions,
            )

        return wrapped

    return decorate


# ── Per-profile project subtree cache, Portal REST paging & /api/profiles SWR ──────────────────

_PROJECT_SUBTREE_CACHE_MAX_ENTRIES = 64
_PROJECT_SUBTREE_MAX_BYTES = 32 * 1024 * 1024
_PROJECT_SUBTREE_STALE_SECONDS = 600.0
_PROJECT_SUBTREE_CACHE: OrderedDict[tuple, tuple[float, bytes]] = OrderedDict()
_PROJECT_SUBTREE_CACHE_LOCK = threading.Lock()

_PROFILES_LIST_FRESH_TTL_S = 5.0
_PROFILES_LIST_STALE_TTL_S = 60.0
_PROFILES_LIST_LOCK = threading.Lock()
_PROFILES_LIST_EPOCH = 0
_PROFILES_LIST_CACHE: dict[tuple, tuple[float, float, bytes]] = {}
_PROFILES_LIST_REVALIDATING: set[tuple] = set()


def project_subtree_cache_get(key: tuple, *, enabled: bool = True) -> dict[str, Any] | None:
    if not enabled:
        return None
    with _PROJECT_SUBTREE_CACHE_LOCK:
        entry = _PROJECT_SUBTREE_CACHE.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if time.monotonic() >= expires_at:
            _PROJECT_SUBTREE_CACHE.pop(key, None)
            return None
        _PROJECT_SUBTREE_CACHE.move_to_end(key)
    return json.loads(payload)


def project_subtree_cache_put(key: tuple, tree: dict[str, Any]) -> None:
    try:
        payload = json.dumps(tree, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, OverflowError):
        return
    if len(payload) > min(_PROJECT_SUBTREE_MAX_BYTES, _MAX_BODY_BYTES):
        return
    expires_at = time.monotonic() + _PROJECT_SUBTREE_STALE_SECONDS
    with _PROJECT_SUBTREE_CACHE_LOCK:
        cache = _PROJECT_SUBTREE_CACHE
        cache[key] = (expires_at, payload)
        cache.move_to_end(key)
        size = sum(len(body) for _, body in cache.values())
        while len(cache) > _PROJECT_SUBTREE_CACHE_MAX_ENTRIES or size > _PROJECT_SUBTREE_MAX_BYTES:
            _, (_, removed) = cache.popitem(last=False)
            size -= len(removed)


def clear_project_subtree_cache() -> None:
    with _PROJECT_SUBTREE_CACHE_LOCK:
        _PROJECT_SUBTREE_CACHE.clear()


def invalidate_profiles_list_cache() -> None:
    global _PROFILES_LIST_EPOCH
    with _PROFILES_LIST_LOCK:
        _PROFILES_LIST_EPOCH += 1
        _PROFILES_LIST_CACHE.clear()
        _PROFILES_LIST_REVALIDATING.clear()


def _stat_token(path: Path) -> object:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return object()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _profile_dir_stamp(name: str, pdir: Path) -> tuple[Any, ...]:
    return (
        name,
        _stat_token(pdir),
        _stat_token(pdir / "config.yaml"),
        _stat_token(pdir / "profile.yaml"),
        _stat_token(pdir / "distribution.yaml"),
        _stat_token(pdir / ".env"),
        _stat_token(pdir / "gateway.pid"),
        _stat_token(pdir / "gateway_state.json"),
    )


def _profiles_disk_generation() -> tuple[Any, ...]:
    """On-disk generation signature for ``GET /api/profiles`` across processes."""
    from hermes_cli import profiles as profiles_mod
    from hermes_constants import _DELETED_PROFILES_DIR

    default_home = profiles_mod._get_default_hermes_home()
    profiles_root = profiles_mod._get_profiles_root()
    tombstones_dir = profiles_root / _DELETED_PROFILES_DIR

    profile_stamps: list[tuple[Any, ...]] = [_profile_dir_stamp("default", default_home)]
    try:
        named_entries = sorted(
            (e.name, Path(e.path))
            for e in os.scandir(profiles_root)
            if e.name != _DELETED_PROFILES_DIR and e.is_dir(follow_symlinks=True)
        )
    except FileNotFoundError:
        named_entries = []
    except OSError:
        return (object(),)

    for name, pdir in named_entries:
        profile_stamps.append(_profile_dir_stamp(name, pdir))

    tombstone_stamps: list[tuple[str, object]] = []
    try:
        for e in sorted(os.scandir(tombstones_dir), key=lambda item: item.name):
            tombstone_stamps.append((e.name, _stat_token(Path(e.path))))
    except FileNotFoundError:
        pass
    except OSError:
        return (object(),)

    return (
        str(default_home),
        str(profiles_root),
        _stat_token(default_home / "profiles.json"),
        _stat_token(default_home / "active_profile"),
        _stat_token(profiles_root),
        _stat_token(tombstones_dir),
        tuple(tombstone_stamps),
        tuple(profile_stamps),
        id(profiles_mod.list_profiles),
    )


def profiles_list_cache_key(process_home: str) -> tuple:
    with _PROFILES_LIST_LOCK:
        epoch = _PROFILES_LIST_EPOCH
    return (get_hermes_home_override(), process_home, epoch, _profiles_disk_generation())


def profiles_list_cache_lookup(cache_key: tuple) -> tuple[bytes | None, bool]:
    now = time.monotonic()
    with _PROFILES_LIST_LOCK:
        entry = _PROFILES_LIST_CACHE.get(cache_key)
        if entry is None:
            return None, False
        fresh_until, stale_until, body = entry
        if now < stale_until:
            return body, now >= fresh_until
        _PROFILES_LIST_CACHE.pop(cache_key, None)
        return None, False


def profiles_list_cache_store(cache_key: tuple, body: bytes) -> None:
    finished = time.monotonic()
    with _PROFILES_LIST_LOCK:
        if _PROFILES_LIST_EPOCH == cache_key[2]:
            _PROFILES_LIST_CACHE[cache_key] = (
                finished + _PROFILES_LIST_FRESH_TTL_S,
                finished + _PROFILES_LIST_STALE_TTL_S,
                body,
            )
            while len(_PROFILES_LIST_CACHE) > _MAX_ENTRIES:
                oldest = next(iter(_PROFILES_LIST_CACHE))
                if oldest == cache_key:
                    break
                _PROFILES_LIST_CACHE.pop(oldest, None)


def schedule_profiles_list_revalidate(cache_key: tuple, read_sync: Callable[[], dict[str, Any]]) -> None:
    from agent.memory_provider import spawn_context_thread

    with _PROFILES_LIST_LOCK:
        if cache_key in _PROFILES_LIST_REVALIDATING:
            return
        _PROFILES_LIST_REVALIDATING.add(cache_key)

    def _bg() -> None:
        try:
            payload = read_sync()
            body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
            profiles_list_cache_store(cache_key, body)
        except Exception:  # health: allow BLE001 -- background SWR refresh must never crash worker thread
            import logging
            logging.getLogger(__name__).debug("GET /api/profiles background SWR refresh failed", exc_info=True)
        finally:
            with _PROFILES_LIST_LOCK:
                _PROFILES_LIST_REVALIDATING.discard(cache_key)

    spawn_context_thread(_bg, name="profiles-list-swr", daemon=True)


def collect_ordered_project_sessions(project: dict[str, Any]) -> list[dict[str, Any]]:
    from tui_gateway.project_tree import session_order_key

    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for repo in project.get("repos") or []:
        for group in repo.get("groups") or []:
            for session in group.get("sessions") or []:
                sid = session.get("id")
                if not isinstance(sid, str) or not sid or sid in seen:
                    continue
                seen.add(sid)
                ordered.append(session)
    ordered.sort(key=session_order_key, reverse=True)
    return ordered


def slice_profile_tree_for_portal(
    raw_tree: dict[str, Any],
    *,
    truncated: bool,
    per_project_limit: int,
    pinned_ids: tuple[str, ...],
    hydrate_fn: Callable[[list[dict[str, Any]]], bool],
    settled: str = "include",
) -> dict[str, Any] | None:
    from tui_gateway.project_tree import session_order_key, settled_order_key
    from tui_gateway.project_tree_paging import (
        _project_snapshot_id,
        clamp_page_size,
        normalize_settled_mode,
        slice_project_page,
    )

    settled_mode = normalize_settled_mode(settled)
    limit = clamp_page_size(per_project_limit)
    pinned_set = set(pinned_ids)
    paged_projects: list[dict[str, Any]] = []
    scoped_ids: list[str] = []
    seen_scoped: set[str] = set()
    visible_rows: list[dict[str, Any]] = []

    for project in raw_tree.get("projects") or []:
        ordered = collect_ordered_project_sessions(project)
        if settled_mode == "only":
            ordered.sort(key=settled_order_key, reverse=True)
        else:
            ordered.sort(key=session_order_key, reverse=True)
        snap_id = _project_snapshot_id(project["id"], project, ordered, settled=settled_mode)
        sliced = slice_project_page(
            project, ordered, limit=limit, cursor=None, snapshot_id=snap_id,
            pinned_ids=pinned_set, running_ids=set(), hydrate_lanes=False,
            settled=settled_mode,
        )
        if truncated and not sliced["hasMore"]:
            sliced["hasMore"] = None
            sliced["nextCursor"] = None
        paged_projects.append(sliced)
        for sid in sliced["sessionIds"]:
            if sid not in seen_scoped:
                seen_scoped.add(sid)
                scoped_ids.append(sid)
        visible_rows.extend(r for r in sliced.get("previewSessions") or [] if isinstance(r, dict) and r.get("id"))
        visible_rows.extend(r for r in sliced.get("shelfSessions") or [] if isinstance(r, dict) and r.get("id"))

    if visible_rows and not hydrate_fn(visible_rows):
        return None
    return {"projects": paged_projects, "scoped_session_ids": scoped_ids}


def merge_paged_project_nodes(
    existing: dict[str, Any], project: dict[str, Any], preview_limit: int,
) -> None:
    from tui_gateway.project_tree import session_order_key

    previews = (existing.get("previewSessions") or []) + (project.get("previewSessions") or [])
    previews.sort(key=session_order_key, reverse=True)
    overflowed = len(previews) > preview_limit
    existing["previewSessions"] = previews[:preview_limit]
    page_keys = {(s.get("profile"), s.get("id")) for s in existing["previewSessions"]}
    merged_shelf: list[dict[str, Any]] = []
    seen_shelf: set[tuple[Any, Any]] = set()
    for row in (*(existing.get("shelfSessions") or []), *(project.get("shelfSessions") or [])):
        rk = (row.get("profile"), row.get("id"))
        if rk in page_keys or rk in seen_shelf:
            continue
        seen_shelf.add(rk)
        merged_shelf.append(row)
    existing["shelfSessions"] = merged_shelf
    old_more, new_more = existing.get("hasMore"), project.get("hasMore")
    if overflowed or old_more is True or new_more is True:
        existing["hasMore"] = True
    elif old_more is None or new_more is None:
        existing["hasMore"] = None
    else:
        existing["hasMore"] = False
    if not existing.get("nextCursor") and project.get("nextCursor"):
        existing["nextCursor"] = project.get("nextCursor")
