"""Profiles dashboard routes.

Two routers because route order matters: ``sessions_router`` (/api/profiles/sessions*,
projects/tree, pull-requests) was registered long before the generic
``/api/profiles/{name}`` routes on ``router``; the original global registration order is
preserved rather than relying on Starlette's literal-before-param matching.

Shared helpers are reached via the late-binding seam in :mod:`hermes_cli.web_deps`
so a test's ``monkeypatch.setattr(<owning module>, "_helper", ...)`` keeps working.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
import contextvars
import copy
import functools
from hermes_cli.web_read_coalescing import coalesced_read
import inspect
import json
import logging
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException, Query, Request

from gateway.session_policy import SURFACE_GROUPS
from hermes_cli.session_listing import subagent_listing_scope
from hermes_cli.web_deps import late
from hermes_cli.config import get_process_hermes_home
from hermes_cli.isolated_scope import scope_to_launch_profile
from hermes_cli.profiles import ProfileIdentitySettlementPending
from hermes_cli.profile_export.server import Download, save_archive
from hermes_cli.web_server_gateway import _strip_session_list_rows, invalidate_roster_host_cache
from hermes_cli.read_plane_mode import is_read_plane_only, is_read_plane_wal_readonly_error
from hermes_cli.web_routers.profile_sessions_cache import (
    CACHE_STALE_HEADER, MIN_REVISION_HEADER, _hard_revision_key, clear_project_subtree_cache,
    db_file_identity, invalidate_profile_cache, invalidate_profiles_list_cache,
    invalidate_projects_tree_cache, listing_db_version, listing_state_revision,
    merge_paged_project_nodes, profile_revision, profiles_list_cache_key,
    profiles_list_cache_lookup, profiles_list_cache_store, project_subtree_cache_get,
    project_subtree_cache_put, projects_tree_revision, read_store_revision_state,
    schedule_profiles_list_revalidate, slice_profile_tree_for_portal, ListingSnapshot,
    profile_sessions_response_cache)
from hermes_constants import get_hermes_home_override
from hermes_cli.web_server_profiles import (
    _fallback_profile_dicts, _hub_action_name,
)
from hermes_cli.web_server_sessions import _open_session_db_at_path, _session_count, _session_rows
from hermes_cli.web_routers.sessions import (
    _format_settled_cursor, _listing_counts, _listing_counts_with_settled, _listing_rows, _parse_settled_cursor,
)
from gateway.session_persistence import owner_rule
from persistence import AuthorityRefusal, DeclarativeDrift, SessionId, StorageState
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence_assembly import profile_scope, storage_health, store_location
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from hermes_cli.web_models import (
    ProfileCreate, ProfileActiveUpdate, ProfileExport, ProfileImport, ProfileRename,
    ProfileSoulUpdate, ProfileDescriptionUpdate, ProfileModelUpdate, ProfileDescribeAuto,
    SessionPrScanBody)
from hermes_cli.web_server_profiles import _hermes_home_scope
from hermes_cli.profile_provision import write_profile_model as _write_profile_model

# Same logger the handlers used before extraction (identical logger object).
_log = logging.getLogger("hermes_cli.web_server")

# A per-profile read failure is not an empty session list. The sidebar slice for
# that profile is a failed load (``failed`` + ``retry``) so Desktop can offer Retry
# instead of "No sessions yet". A successful read of zero rows still returns
# ``sessions: []``. Warn once per (profile, message) per process so a persistent
# failure is loud in errors.log without turning every sidebar poll into spam.
_profile_read_warned: set = set()


def _warn_profile_read_error(profile: str, exc: Exception) -> None:
    key = (profile, str(exc))
    if key in _profile_read_warned:
        return
    _profile_read_warned.add(key)
    _log.warning("profile session read failed for %r (reported only in the response "
                 "errors array): %s", profile, exc)

sessions_router = APIRouter()
router = APIRouter()

# Late-bound web_server helpers (resolved at call time; cycle-safe, monkeypatch-transparent).
_cron_profile_home = late("_cron_profile_home", "hermes_cli.web_server_cron")
_resolve_profile_dir = late("_resolve_profile_dir", "hermes_cli.web_server_profiles")
_spawn_hermes_action = late("_spawn_hermes_action", "hermes_cli.web_server_gateway")

# ---------------------------------------------------------------------------
# Profile management endpoints (minimal — list/create/rename/delete + SOUL.md)
# ---------------------------------------------------------------------------


def _profile_to_dict(info) -> dict[str, Any]:
    attr = functools.partial(getattr, info)
    return {
        "name": attr("name", ""), "path": str(attr("path", "")),
        "is_default": bool(attr("is_default", False)),
        "model": attr("model", None), "provider": attr("provider", None),
        "has_env": bool(attr("has_env", False)),
        "skill_count": int(attr("skill_count", 0) or 0),
        "gateway_running": bool(attr("gateway_running", False)),
        "gateway_shared": bool(attr("gateway_shared", False)),
        "description": attr("description", "") or "",
        "description_auto": bool(attr("description_auto", False)),
        "display_name": attr("display_name", "") or "",
        "bot_title": attr("bot_title", "") or "",
        # The Desktop's roster of a SECONDARY connection takes Bot Mode sections from here.
        "ui_meta": attr("ui_meta", {}) or {},
        "distribution_name": attr("distribution_name", None),
        "distribution_version": attr("distribution_version", None),
        "distribution_source": attr("distribution_source", None),
        "has_alias": attr("alias_path", None) is not None}


def _profile_setup_command(name: str) -> str:
    """Return the shell command used to configure a profile in the CLI."""
    _resolve_profile_dir(name)
    # The name runs in a shell (open-terminal); validated ids pass through shlex.quote unchanged.
    return "hermes setup" if name == "default" else f"{shlex.quote(name)} setup"


# Returned by the offloaded file readers below to mean "the file is not there", which a plain
# ``None`` cannot express: ``desktop.json`` may legitimately hold the document ``null``.
_MISSING = object()


@contextlib.contextmanager
def _profile_errors(log_msg: str, *args, not_found=(FileNotFoundError,),
                    bad_request=(ValueError,)):
    """Map hermes_cli.profiles exceptions to HTTP: ``not_found`` -> 404, ``bad_request`` -> 400
    (in that order), anything else is logged with ``log_msg`` -> 500. HTTPException passes, and so
    does ``ProfileIdentitySettlementPending`` — a typed partial success the calling endpoint (the
    delete route) owns; it must not flatten into the generic 500."""
    try:
        yield
    except HTTPException:
        raise
    except not_found as e:
        raise HTTPException(status_code=404, detail=str(e))
    except bad_request as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ProfileIdentitySettlementPending:
        raise
    except Exception as e:
        _log.exception(log_msg, *args)
        raise HTTPException(status_code=500, detail=str(e))


async def _read_off_loop(read, label: str, errors):
    """``read()`` on a worker thread; ``errors`` become ``500 "Could not read <label>: e"``."""
    try:
        return await run_in_threadpool(read)
    except errors as e:
        raise HTTPException(status_code=500, detail=f"Could not read {label}: {e}")


def _best_effort(log_msg: str, *args, fn, default=None):
    """Run ``fn()``; on failure log ``log_msg`` with traceback and return ``default`` (the
    parent operation already succeeded, so never 500)."""
    try:
        return fn()
    except Exception:
        _log.exception(log_msg, *args)
        return default


def _profile_targets(log_label: str) -> list[tuple[str, Path]]:
    """(name, home) for every profile, falling back to ``default`` alone. Uses
    ``profiles_to_serve`` (pure directory read) instead of ``list_profiles``, which parses
    config/meta and probes gateways per profile — every caller here is a polled sidebar
    fan-out that only needs name/path (#114041)."""
    from hermes_cli import profiles as profiles_mod
    try:
        targets = list(profiles_mod.profiles_to_serve(multiplex=True, include_standalone=True, include_parked=True))
    except Exception:
        _log.exception("%s: profile enumeration failed", log_label)
        targets = []
    if not targets:
        targets.append(("default", profiles_mod.get_profile_dir("default")))
    return scope_to_launch_profile(targets, lambda target: target[0])


def _scoped_profile_targets(log_label: str, profile: Optional[str]) -> list[tuple[str, Path]]:
    """Every profile, or only ``profile``: a native grant may read just the profile it names,
    so the Desktop assembles the all-profiles view from one scoped read per profile."""
    scope = (profile or "all").strip() or "all"
    targets = _profile_targets(log_label)
    return targets if scope == "all" else [(name, home) for name, home in targets if name == scope]


def _tag_rows(rows: list[dict[str, Any]], name: str, now: float) -> list[dict[str, Any]]:
    """Stamp session rows with their owning profile and the 300s active heuristic; SQLite
    stores flags as 0/1 and the sidebar needs booleans."""
    for s in rows:
        s["profile"] = name
        s["is_default_profile"] = name == "default"
        s["is_active"] = (
            s.get("ended_at") is None and (now - s.get("last_active", s.get("started_at", 0))) < 300
        )
        s["archived"] = bool(s.get("archived"))
        s["pinned"] = bool(s.get("pinned"))
        s["settled"] = bool(s.get("settled"))
        s["settle_after_run"] = bool(s.get("settle_after_run"))
    return rows


def _pinned_window(rows: list[dict[str, Any]], offset: int, cap: int,
                   archived: str = "include", settled: str = "include") -> list[dict[str, Any]]:
    """Page the same population as the SQL count before appending backfilled pins.

    An archived or settled pin must not push a live row past the last page, or vice versa.
    ``settled='only'`` disables pin back-fill completely so settled shelves page shift-free.
    Preserve the order within each group. A pin on a previous page stays there.
    """
    if settled == "only":
        eligible = [
            row for row in rows
            if (archived == "include" or bool(row.get("archived")) == (archived == "only"))
            and bool(row.get("settled"))
        ]
        return eligible[offset:offset + cap]
    window, extra, outside = [], [], []
    cursor = 0
    for row in rows:
        if archived != "include" and bool(row.get("archived")) != (archived == "only"):
            if row.get("pinned"):
                outside.append(row)
            continue
        if settled == "exclude" and bool(row.get("settled")):
            continue
        if offset <= cursor < offset + cap:
            window.append(row)
        elif cursor >= offset + cap and row.get("pinned"):
            extra.append(row)
        cursor += 1
    return window + extra + outside


def _recency(s: dict[str, Any]) -> Any:
    return s.get("last_active") or s.get("started_at") or 0


def _row_root(row):
    return row.get("_lineage_root_id") or row["id"]


_PREVIEW_LRU_MAX_ENTRIES = 4096
_PREVIEW_LRU: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_PREVIEW_LRU_LOCK = threading.Lock()


def _preview_store_identity(home) -> Optional[tuple[str, int, int]]:
    db_path = _profile_state_db(home)
    if db_path is None:
        return None
    try:
        stat = db_path.stat()
        resolved = str(db_path.resolve())
    except OSError:
        return None
    return (resolved, stat.st_dev, stat.st_ino)


def _preview_revision_key(row: dict[str, Any]) -> tuple:
    return (
        int(row.get("transcript_revision") or 0),
        int(row.get("message_count") or 0),
        row.get("_branched_from"),
        row.get("_lineage_root_id"),
        row.get("fork_after_row_id"),
    )


def _preview_lru_get(store_id: Optional[tuple[str, int, int]], row: dict[str, Any]) -> Optional[dict[str, Any]]:
    if store_id is None:
        return None
    sid = row.get("id")
    if not sid:
        return None
    key = (store_id, str(sid), _preview_revision_key(row))
    with _PREVIEW_LRU_LOCK:
        hit = _PREVIEW_LRU.get(key)
        if hit is None:
            return None
        _PREVIEW_LRU.move_to_end(key)
        return dict(hit)


def _preview_lru_put(store_id: Optional[tuple[str, int, int]], row: dict[str, Any], payload: dict[str, Any]) -> None:
    if store_id is None:
        return
    sid = row.get("id")
    if not sid:
        return
    key = (store_id, str(sid), _preview_revision_key(row))
    with _PREVIEW_LRU_LOCK:
        _PREVIEW_LRU[key] = dict(payload)
        _PREVIEW_LRU.move_to_end(key)
        while len(_PREVIEW_LRU) > _PREVIEW_LRU_MAX_ENTRIES:
            _PREVIEW_LRU.popitem(last=False)


def _apply_preview_fields(row: dict[str, Any], payload: dict[str, Any]) -> None:
    if "preview" in payload:
        row["preview"] = payload["preview"]
    if "first_branch_message" in payload:
        row["first_branch_message"] = payload["first_branch_message"]
    else:
        row.pop("first_branch_message", None)


def _hydrate_preview_batch(store, rows: list[dict[str, Any]], store_id: Optional[tuple[str, int, int]]) -> None:
    if not rows:
        return
    ordinary = [row for row in rows if not row.get("_branched_from")]
    branches = [row for row in rows if row.get("_branched_from")]
    if ordinary:
        if hasattr(store.sessions, "previews_for"):
            ids = list(dict.fromkeys(SessionId(str(row["id"])) for row in ordinary))
            plain = store.sessions.previews_for(ids)
            for row in ordinary:
                sid = SessionId(str(row["id"]))
                if sid in plain:
                    payload = {"preview": plain[sid]}
                    _apply_preview_fields(row, payload)
                    _preview_lru_put(store_id, row, payload)
        else:
            selected = [{"id": str(r["id"]), "_lineage_root_id": r.get("_lineage_root_id")} for r in ordinary]
            hydrated = store.sessions.hydrate_listing(selected, compact_rows=True)
            by_id = {str(h["id"]): h for h in hydrated}
            for row in ordinary:
                h = by_id.get(str(row["id"]))
                if h is not None:
                    payload = {"preview": h.get("preview", "")}
                    _apply_preview_fields(row, payload)
                    _preview_lru_put(store_id, row, payload)
    if branches:
        unique_branches = list({
            str(r["id"]): {"id": str(r["id"]), "_lineage_root_id": r.get("_lineage_root_id")}
            for r in branches
        }.values())
        projected = store.sessions.hydrate_listing(unique_branches, compact_rows=True)
        by_id = {str(h["id"]): h for h in projected}
        for row in branches:
            h = by_id.get(str(row["id"]))
            if h is not None:
                payload = {"preview": h.get("preview", "")}
                if "first_branch_message" in h:
                    payload["first_branch_message"] = h["first_branch_message"]
                _apply_preview_fields(row, payload)
                _preview_lru_put(store_id, row, payload)


def _hydrate_rows_from_preview_lru(
    rows: list[dict[str, Any]], home, store=None, local_errors: Optional[list[dict[str, str]]] = None,
    name: str = "",
) -> bool:
    if not rows:
        return True
    store_id = _preview_store_identity(home)
    missing: list[dict[str, Any]] = []
    for row in rows:
        hit = _preview_lru_get(store_id, row)
        if hit is not None:
            _apply_preview_fields(row, hit)
        else:
            missing.append(row)
    if not missing:
        return True
    if store is not None:
        _hydrate_preview_batch(store, missing, store_id)
        return True
    loaded = _read_profile_db(name, home, local_errors, lambda s: (_hydrate_preview_batch(s, missing, store_id) or True))
    return bool(loaded)


def _hydrate_profile_windows(windows, reads, now, *, read_previews):
    """Hydrate only the visible roots that the ranking reader did not already fill."""
    previews = {r.name: r.slices.setdefault("previews", {}) for r in reads if r.slices is not None}
    missing = {}
    for window in windows:
        for row in window:
            name, root = row["profile"], _row_root(row)
            if root not in previews[name]:
                missing.setdefault(name, {})[root] = row

    complete = True

    def hydrate(read):
        nonlocal complete
        name = read.name
        loaded = _read_profile_db(
            name, read.home, read.errors,
            lambda store: read_previews(store, read, read.slices, missing[name]))
        if loaded is None:
            if not read.errors:  # The store existed while ranking and vanished before this read.
                _no_store_file(name, read.errors)
            read.slices = None
            complete = False
        else:
            read.slices, ready = loaded
            complete = complete and ready

    # Reopening readers for these small batches in parallel costs more than
    # the lookups themselves. Reserve the shared workers for ranking.
    for read in reads:
        if read.name in missing:
            hydrate(read)
    if not complete:
        return missing.keys(), False
    owned = {}
    for window in windows:
        result = []
        for row in window:
            name = row["profile"]
            hydrated = dict(previews[name][_row_root(row)])
            result.append(hydrated)
            owned.setdefault(name, []).append(hydrated)
        window[:] = result
    for name, rows in owned.items():
        _tag_rows(rows, name, now)
    return missing.keys(), True


@dataclass
class _ListRead:
    name: str
    home: Path
    scope: tuple
    key: tuple | None
    slices: dict | None
    errors: list
    reranked: bool = False


def _read_ranked_windows(targets, errors, now, *, snapshot, scope_for, query, rank, select, compact_rows=True):
    """Merge profile-local rankings, then hydrate only rows in the visible global windows.

    The cold path fans out. For a single miss the final window is known while the
    ranking reader is still open. A previously hidden sibling can enter the
    window too, so fill any missing previews from that sibling before returning.
    """
    scopes = {v.name: v.subagents for v in snapshot.profiles} if snapshot is not None else {}

    def prepare(target):
        name, home = target
        path = _profile_state_db(home)
        read = _ListRead(name, home, (), None, None, [])
        if path is None:
            _no_store_file(name, read.errors)
        if path is None or not path.exists():
            return read
        scope = scopes.get(name)
        if scope is None:
            read.scope = scope_for(home)
        else:
            agents, excluded = scope
            read.scope = (agents, list(excluded) if excluded is not None else None)
        if query is not None and _SIDEBAR_CACHE_TTL_SECONDS > 0:
            agents, excluded = read.scope
            read.key = (str(path), _sidebar_version(path, home), name,
                        get_hermes_home_override(), query, agents,
                        None if excluded is None else tuple(excluded))
            read.slices = _sidebar_profile_cache_get(read.key)
        return read

    reads = [prepare(target) for target in targets]
    pending = [r for r in reads if r.scope and r.slices is None]

    def ranked():
        return {r.name: r.slices for r in reads if r.slices is not None}

    def read_previews(store, read, slices, selected):
        used_no_preview = False
        try:
            rows = store.sessions.hydrate_listing(
                list(selected.values()), compact_rows=compact_rows, include_preview=False)
            used_no_preview = True
        except TypeError:
            rows = store.sessions.hydrate_listing(list(selected.values()), compact_rows=compact_rows)
        previews = {_row_root(row): row for row in rows}
        if selected.keys() <= previews.keys():
            if used_no_preview and rows:
                _hydrate_rows_from_preview_lru(rows, read.home, store=store)
            slices.setdefault("previews", {}).update(previews)
            return slices, True
        # A concurrent delete can remove a ranked root without raising a read error.
        # Re-rank only that owner once, then let a second miss surface as a retryable failure.
        if read.reranked:
            raise RuntimeError("Session list changed while loading previews. Retry the listing.")
        read.reranked = True
        return rank(store, read.scope), False

    windows = None

    def scan(read):
        def load(store):
            nonlocal windows
            slices = rank(store, read.scope)
            if len(pending) == 1:
                visible = select({**ranked(), read.name: slices})
                selected = {_row_root(row): row for window in visible.values() for row in window
                            if row["profile"] == read.name}
                if selected:
                    slices, ready = read_previews(store, read, slices, selected)
                    if not ready:
                        return slices
                windows = visible
            return slices
        read.slices = _read_profile_db(read.name, read.home, read.errors, load)

    _fanout_profile_calls(pending, scan)
    filled = set()
    while True:
        if windows is None:
            windows = select(ranked())
        added, complete = _hydrate_profile_windows(windows.values(), reads, now, read_previews=read_previews)
        filled.update(added)
        if complete:
            break
        # Each pass re-ranked or removed a profile. Reapply offsets and pins,
        # reusing every healthy sibling's previews.
        windows = None
    scanned = {r.name for r in pending}
    for read in reads:
        errors.extend(read.errors)
        if read.slices is None or read.key is None or (read.name not in scanned and read.name not in filled):
            continue
        path, version = read.key[:2]
        if version == _sidebar_version(Path(path), read.home):
            _sidebar_profile_cache_put(read.key, read.slices, extend=read.name not in scanned)
    return ranked(), windows


def _read_profile_db(name: str, home, errors: Optional[list[dict[str, str]]],
                     fn: Callable[[Any], Any]) -> Any:
    """``fn(store)`` against a storage interface reader on the profile's state.db; None when the file is
    missing, the open fails or ``fn`` raises (warned once, recorded in ``errors`` when given).

    Read-only on the healthy path: this runs on every sidebar refresh, so it must not
    routinely DDL/write-lock another profile's live DB. A store that predates a schema addition
    gets the missing declared tables/columns ONCE from the open helper, and only while no gateway
    owns it; an owned store is reported in ``errors`` with the restart remedy (#140315)."""
    db_path = _profile_state_db(home)
    if db_path is None:
        _no_store_file(name, errors)
        return None
    if not db_path.exists():
        return None
    store = None
    try:
        store = _open_session_db_at_path(db_path, read_only=True)
        return fn(store)
    except Exception as exc:
        if is_read_plane_only() and is_read_plane_wal_readonly_error(exc):
            if isinstance(exc, HTTPException) and exc.status_code == 503:
                raise
            raise HTTPException(
                status_code=503,
                detail="Read plane cannot read closed WAL store; delegating to primary gateway",
            ) from exc
        _warn_profile_read_error(name, exc)
        if errors is not None:
            message = "Could not read the session store. Check the server logs for details."
            # The store opener wraps schema drift in a 503. Keep the remedy, not the diagnostic.
            if isinstance(exc.__cause__, DeclarativeDrift):
                message = "Session store is behind this Hermes version. "
                message += ("Restart the owning gateway." if exc.__cause__.owned
                            else "Check the server logs for recovery instructions.")
            errors.append({"profile": name, "error": message})
        return None
    finally:
        if store is not None:
            store.close()

def _corrupt_profile_stores(targets) -> dict[str, str]:
    """``{profile: "corrupt"}`` for every scanned profile whose state.db this process has latched
    as structurally corrupt (the store's health latch). Lets Desktop tell an empty or partial list
    from a damaged store, including when some reads still succeed (#72046)."""
    return {name: StorageState.CORRUPT.value for name, home in targets
            if storage_health(profile_scope(home=Path(home))).storage_state() is StorageState.CORRUPT}


# Sidebar scan cache TTL: short enough that the UI never shows meaningfully stale data, long
# enough to coalesce the desktop's reconnect/focus/change poll bursts into one scan.
_SIDEBAR_CACHE_TTL_SECONDS = 5.0
_PROJECTS_TREE_STALE_SECONDS = 600.0
_SIDEBAR_CACHE_MAX_ENTRIES = 32
_SIDEBAR_PROFILE_CACHE_MAX_ENTRIES = 256
_SIDEBAR_PROFILE_CACHE = OrderedDict()
_SIDEBAR_PROFILE_CACHE_LOCK = threading.Lock()
# Leave a second reader for a slow store. More simultaneous cold SQLite
# opens compete with chat work and increase CPU time across reconnects.
_PROFILE_FANOUT_WORKERS = 2
_PROFILE_FANOUT_POOL = ThreadPoolExecutor(
    max_workers=_PROFILE_FANOUT_WORKERS, thread_name_prefix="profile-fanout")


def _fanout_profile_calls(targets, worker):
    """Run *worker(target)* across *targets* concurrently via a bounded pool, preserving order."""
    items = list(targets)
    if len(items) <= 1:
        return [worker(item) for item in items]
    futures = []
    for item in items:
        ctx = contextvars.copy_context()
        futures.append(_PROFILE_FANOUT_POOL.submit(ctx.run, worker, item))
    return [future.result() for future in futures]


def _sidebar_db_fingerprint(db_path: Path, home: Optional[Path] = None):
    """Track file replacement and journal transitions, not each append.

    The slice key separately requires a committed SQLite version. An empty
    reader-created WAL has the same meaning as no WAL.
    """
    resolved_home = home if home is not None else db_path.parent
    try:
        stat = db_path.stat()
    except OSError:
        return None
    has_wal = False
    with contextlib.suppress(OSError):
        has_wal = Path(f"{db_path}-wal").stat().st_size > 0
    return ((stat.st_dev, stat.st_ino), has_wal, profile_revision(resolved_home))


def _sidebar_version(path, home):
    if storage_health(profile_scope(home=Path(home))).storage_state() != StorageState.OK:
        return object()
    return (_sidebar_db_fingerprint(path, home), listing_db_version(path), str(Path(home).resolve()))


_LISTING_SLICES_MAX_BYTES = 32 * 1024 * 1024


def _sidebar_profile_cache_get(key):
    if _SIDEBAR_CACHE_TTL_SECONDS <= 0:
        return None
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        entry = _SIDEBAR_PROFILE_CACHE.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if time.monotonic() >= expires_at:
            _SIDEBAR_PROFILE_CACHE.pop(key, None)
            return None
        _SIDEBAR_PROFILE_CACHE.move_to_end(key)
    return json.loads(payload)


def _sidebar_profile_cache_put(key, value, *, extend=False):
    # Mutating the merged window must never mutate inputs used for another
    # scope. Store JSON values as immutable bytes. Encode/decode off the lock.
    try:
        payload = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, OverflowError):
        return
    if len(payload) > _LISTING_SLICES_MAX_BYTES:
        return
    db_path, fingerprint = key[:2]
    expires_at = time.monotonic() + _PROJECTS_TREE_STALE_SECONDS
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        cache = _SIDEBAR_PROFILE_CACHE
        if extend:
            current = cache.get(key)
            if current is None or current[0] <= time.monotonic():
                return
            expires_at = current[0]
        for old in [k for k in cache if k[0] == db_path and k[1] != fingerprint]:
            del cache[old]
        cache[key] = (expires_at, payload)
        cache.move_to_end(key)
        size = sum(len(body) for _, body in cache.values())
        while len(cache) > _SIDEBAR_PROFILE_CACHE_MAX_ENTRIES or size > _LISTING_SLICES_MAX_BYTES:
            _, (_, removed) = cache.popitem(last=False)
            size -= len(removed)


def _invalidate_profiles_list_cache() -> None:
    invalidate_profiles_list_cache()


def _sidebar_profile_cache_clear():
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        _SIDEBAR_PROFILE_CACHE.clear()
    clear_project_subtree_cache()
    with _PREVIEW_LRU_LOCK:
        _PREVIEW_LRU.clear()
    invalidate_profiles_list_cache()
    invalidate_profile_cache()

def _profile_state_db(home) -> Optional[Path]:
    return store_location(profile_scope(home=Path(home)))


def _no_store_file(name: str, errors: Optional[list[dict[str, str]]]) -> None:
    if errors is not None:
        errors.append({"profile": name, "error": "the sidebar reads a profile's session store file, and this "
                                                 "profile's store has no file"})


def _slice_has_rows(slices: dict[str, Any]) -> bool:
    return any(slices.get(key) for key in ("recents", "cron", "messaging"))


def _retryable_profile_errors(errors: list[dict[str, str]], scanned) -> list[dict[str, str]]:
    """Scan failures Retry can re-attempt. A latched corrupt store has its own notice."""
    corrupt = set(_corrupt_profile_stores(scanned))
    return [dict(err) for err in errors if err.get("profile") not in corrupt]


def _failed_load_slice(errors: list[dict[str, str]], **extra) -> dict[str, Any]:
    """Failed load: no ``sessions`` key. An empty list would read as data loss."""
    return {"failed": True, "retry": True, "errors": [dict(err) for err in errors], **extra}


def _profiles_failed(errors: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
    return {
        err["profile"]: {"failed": True, "retry": True, "error": err.get("error", "")}
        for err in errors if err.get("profile")
    }


def _sidebar_singleflight_cache(
    func: Optional[Callable[..., Any]] = None,
    *,
    fingerprint: Optional[Callable[[dict[str, Any]], Any]] = None,
):
    """Coalesce concurrent sidebar scans and reuse their response while target DBs are unchanged.

    Every uncached refresh opens every profile database; desktop poll bursts overlap identical
    scans in AnyIO worker threads, starving the uvicorn loop for the GIL. The TTL bounds UI
    staleness; ``fingerprint`` invalidates immediately when any target database, config, or
    served profile set changes; the single-flight lock guarantees one expensive scan at a time.
    Cached values are copied on store and hit so serialization or a caller cannot mutate shared
    state.
    """
    if func is None:
        return functools.partial(_sidebar_singleflight_cache, fingerprint=fingerprint)

    signature = inspect.signature(func)
    cache = OrderedDict()
    cache_lock = threading.Lock()
    refresh_lock = threading.Lock()
    miss = object()

    def _lookup(key, current_fp, *, evict_mismatch: bool = False):
        now = time.monotonic()
        with cache_lock:
            item = cache.get(key)
            if item is None:
                return miss
            if now >= item[0]:
                cache.pop(key, None)
                return miss
            if item[2] != current_fp:
                if evict_mismatch:
                    cache.pop(key, None)
                return miss
            cache.move_to_end(key)
            snapshot = item[1]
        return copy.deepcopy(snapshot)

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        ttl = _SIDEBAR_CACHE_TTL_SECONDS
        if ttl <= 0:
            return func(*args, **kwargs)

        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        key = tuple(bound.arguments.items())
        current_fp = fingerprint(bound.arguments) if fingerprint is not None else None
        cached = _lookup(key, current_fp)
        if cached is not miss:
            return cached

        # A plain Lock is intentional: FastAPI executes this sync handler in the AnyIO
        # worker pool, so contenders sleep without holding the GIL.
        with refresh_lock:
            current_fp = fingerprint(bound.arguments) if fingerprint is not None else None
            cached = _lookup(key, current_fp, evict_mismatch=True)
            if cached is not miss:
                return cached
            result = func(*args, **kwargs)
            # A 200 carrying errors[] is a FAILED profile scan, not a successful empty page.
            # Caching it would hold the empty recents in front of a store that has already
            # recovered, for the whole TTL.
            if isinstance(result, dict) and result.get("errors"):
                return result
            try:
                snapshot = copy.deepcopy(result)
            except Exception:
                _log.exception("sidebar response could not be cached")
                return result
            with cache_lock:
                cache[key] = (time.monotonic() + ttl, snapshot, current_fp)
                cache.move_to_end(key)
                while len(cache) > _SIDEBAR_CACHE_MAX_ENTRIES:
                    cache.popitem(last=False)
            return result

    return wrapped


def _rank_key(name, home, session_limit, settled: str = "include"):
    """The REST tree query always includes previews, excludes pins and ignores discovery.
    Capture the owner and committed version before opening the reader.
    """
    if _SIDEBAR_CACHE_TTL_SECONDS <= 0:
        return None
    path = _profile_state_db(home)
    if path is None or not path.exists():
        return None
    return (str(path), _sidebar_version(path, home), name, get_hermes_home_override(),
            ("projects", session_limit, settled))


def _project_owner_snapshot(name, home, *, force_revisions: bool = False):
    from hermes_cli.projects_db import projects_db_path
    from tui_gateway import server as gateway_server

    home = Path(home)
    owner = profile_scope(home=home)
    storage_state = storage_health(owner).storage_state()
    if storage_state != StorageState.OK:
        return object(), None, object(), (name, None, None, None)
    state_db = store_location(owner)
    with _hermes_home_scope(home):
        policy = gateway_server._repo_discovery_policy()
        base_version = (
            name,
            str(home),
            str(home.resolve()),
            db_file_identity(state_db),
            listing_db_version(projects_db_path()),
            gateway_server._repo_discovery_policy_key(policy),
            storage_state.value,
        )
        rev_ok, rev_state = read_store_revision_state(state_db, force=force_revisions)
        hard_rev = _hard_revision_key(rev_ok, rev_state)
        version = (*base_version, hard_rev) if (is_read_plane_only() or force_revisions) else base_version
        soft = (name, listing_db_version(state_db))
        rev_entry = (name, rev_state.list_revision, rev_state.structure_revision, rev_state.schema_cookie)
        return version, tuple(policy["exclude_paths"]), soft, rev_entry


def _project_owner_version(name, home):
    version, exclusions, _soft, _rev = _project_owner_snapshot(name, home)
    return version, exclusions


def _csv_list(value: Optional[str]) -> list[str]:
    return [s.strip() for s in (value or "").split(",") if s.strip()]


def _has_created_source_column(store) -> bool:
    return store.sessions.records_created_surface()


def _expand_surface_sources(
    store, *, source: str | None, sources: list[str] | None,
) -> tuple[str | None, list[str] | None, list[str] | None]:
    """When a caller explicitly asks for ``'local'`` alongside other sources, narrow
    ``source='local'`` rows by ``created_source`` using ``SURFACE_GROUPS`` plus the
    other requested labels so CLI/ACP/unknown local rows stay out while non-group
    labels (like ``'mobile'``) keep their local rows. Requests without ``'local'``
    (shipped Ava 3.21) stay byte-identical."""
    requested = [source] if source else list(sources or ())
    if not requested:
        return source, sources, None
    wanted = set(requested)
    if "local" not in wanted:
        return source, sources, None
    other = wanted - {"local"}
    if not other or not _has_created_source_column(store):
        return source, sources, None
    created: set[str] = set(other)
    live = set(wanted)
    for name, group in SURFACE_GROUPS.items():
        if name in wanted:
            live |= group
            created |= group
    return None, sorted(live), sorted(created)


from hermes_cli.web_routers.profile_listing_filters import (
    _ListRowFilter,
    _PinnedReach,
    _fold_case,
)


def _conditional_listing(request: Optional[Request], listing: Any) -> Response:
    """The ``/api/sessions`` conditional treatment (#165247) for a listing that is either a payload
    dict or the wire response ``profile_sessions_response_cache`` reuses. That cache encodes the
    same bytes ``_conditional_list_response`` would, so the ETag is identical on a hit and a miss."""
    # Function-level import: the same sibling-router pattern files.py uses for sessions.py.
    from hermes_cli.web_routers.sessions import _conditional_body_response, _conditional_list_response

    if isinstance(listing, Response):
        stale = listing.headers.get(CACHE_STALE_HEADER)
        resp = _conditional_body_response(request, bytes(listing.body))
        if stale:
            resp.headers[CACHE_STALE_HEADER] = stale
        return resp
    return _conditional_list_response(request, listing)


def _min_revision_from_request(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    return request.headers.get(MIN_REVISION_HEADER)


@sessions_router.get("/api/profiles/sessions")
def get_profiles_sessions(
    request: Request,
    # ``le=500`` caps the page size — this endpoint fans out across EVERY profile's state.db.
    # 500 (not 100) because desktop callers use limit=200 and the electron remote-merge
    # over-fetches ``limit + offset``.
    limit: int = Query(20, ge=0, le=500), offset: int = Query(0, ge=0), min_messages: int = 0,
    archived: str = "exclude", settled: str = "include", order: str = "recent",
    settled_cursor: str | None = None, profile: str = "all",
    source: str | None = None, sources: str | None = None, exclude_sources: str | None = None, full: bool = False,
    search: str | None = None, active_before: float | None = None, max_messages: int | None = Query(None, ge=0),
    exclude_pinned: bool = False, titles_only: bool = False):
    """Unified, read-only session list aggregated across ALL profiles (:func:`_profile_sessions_payload`).

    Clients revalidate this aggregate with If-None-Match, so it gets the same conditional
    treatment as ``/api/sessions`` (#165247): content ETag + no-cache, and a matching
    validator answered 304 with zero bytes, also off a reused response.
    A single-profile title audit can request ``titles_only`` to omit previews and usage data."""
    if titles_only and (full or profile.strip() in ("", "all")):
        raise HTTPException(status_code=400, detail="titles_only requires one profile and full=false")
    return _conditional_listing(request, _profile_sessions_payload(
        limit=limit, offset=offset, min_messages=min_messages, archived=archived, settled=settled,
        order=order, settled_cursor=settled_cursor,
        profile=profile, source=source, sources=sources, exclude_sources=exclude_sources, full=full,
        search=search, active_before=active_before, max_messages=max_messages,
        exclude_pinned=exclude_pinned, titles_only=titles_only,
        min_revision_header=_min_revision_from_request(request)))


@profile_sessions_response_cache("sessions")
def _profile_sessions_payload(
    limit: int = 20, offset: int = 0, min_messages: int = 0,
    archived: str = "exclude", settled: str = "include", order: str = "recent",
    settled_cursor: str | None = None, profile: str = "all",
    source: str | None = None, sources: str | None = None, exclude_sources: str | None = None, full: bool = False,
    search: str | None = None, active_before: float | None = None, max_messages: int | None = None,
    exclude_pinned: bool = False, *, titles_only: bool = False, snapshot: ListingSnapshot | None = None,
    min_revision_header: str | None = None):
    """Opens each profile's ``state.db`` directly (no dashboard backend per profile) and tags rows
    with their owning ``profile``. Rows omit ``system_prompt`` / ``model_config`` unless ``full=1``
    — same projection as ``/api/sessions``. ``search`` / ``active_before`` / ``max_messages`` /
    ``exclude_pinned`` filter rows server-side (:class:`_ListRowFilter`); the answer echoes the applied ``search``."""
    if archived not in ("exclude", "only", "include"):
        raise HTTPException(status_code=400, detail="archived must be one of: exclude, only, include")
    if settled not in ("include", "exclude", "only"):
        raise HTTPException(status_code=400, detail="settled must be one of: include, exclude, only")
    if order not in ("created", "recent", "settled"):
        raise HTTPException(status_code=400, detail="order must be one of: created, recent, settled")
    parsed_settled_cursor = _parse_settled_cursor(settled_cursor)

    targets = (list(snapshot.targets) if snapshot is not None else
               [_cron_profile_home(profile)] if profile and profile != "all"
               else _profile_targets("GET /api/profiles/sessions"))

    # Source scoping (see /api/sessions): recents pass exclude_sources=cron, the cron-jobs
    # section source=cron — two independent lists so cron sessions can't starve recents.
    source_name = source or None
    included, excluded = _csv_list(sources) or None, _csv_list(exclude_sources) or None
    filters = dict(
        source=source_name, sources=included,
        exclude_sources=excluded, min_message_count=max(0, min_messages),
        include_archived=archived == "include", archived_only=archived == "only",
        settled=settled)
    # Over-fetch per profile so the merged+sorted window is correct for the requested page.
    # ``limit`` is already bounded to 500 by FastAPI; the offset is caller-controlled
    # pagination state, so include it instead of capping the source window at 500.
    # Otherwise page 3 of a 577-row profile is permanently empty even though ``total``
    # reports the remaining rows.
    use_keyset = order == "settled" and limit > 0
    per_profile = (limit + 1) if (use_keyset and parsed_settled_cursor is not None) else (
        (limit + offset + 1) if use_keyset else (limit + offset)
    )
    row_filter = _ListRowFilter(archived=archived, settled=settled, search=_fold_case((search or "").strip()),
                                active_before=active_before, max_messages=max_messages,
                                exclude_pinned=exclude_pinned, owner=owner_rule() if exclude_pinned else None)

    errors: list[dict[str, str]] = []

    def scope_for(home):
        return subagent_listing_scope(home, source=source_name, sources=included, exclude_sources=excluded)

    def rank(store, scope):
        include_subagents, exclude = scope
        exp_source, exp_sources, local_created = _expand_surface_sources(
            store, source=source_name, sources=included)
        scoped = {**filters, "source": exp_source, "sources": exp_sources,
                  "exclude_sources": exclude, "include_subagents": include_subagents,
                  "exclude_threads": True}
        if local_created:
            scoped["local_created_sources"] = local_created
        if row_filter.active:
            # The predicates need full previews and counts. Keep this unbounded result out of the cache.
            rows = _listing_rows(store, limit=-1, offset=0, order_by_last_active=order == "recent", order=order,
                                 settled_cursor=parsed_settled_cursor,
                                 compact_rows=not full, include_pinned=settled != "only", **scoped)
            pinned = _PinnedReach(store, row_filter.owner) if row_filter.exclude_pinned else None
            rows = [row for row in rows if row_filter.matches(row, pinned)]
            return {"sessions": rows, "count": len(rows), "settled_count": 0, "settled_by_ws": {}}
        rows = _listing_rows(store, limit=per_profile, offset=0, order_by_last_active=order == "recent", order=order,
                             settled_cursor=parsed_settled_cursor,
                             compact_rows=not full, include_pinned=settled != "only", selection_only=True, **scoped)
        total_count, _arch, settled_count, settled_by_ws = _listing_counts_with_settled(store, **scoped)
        return {
            "sessions": rows, "count": total_count,
            "settled_count": settled_count, "settled_by_ws": settled_by_ws,
        }

    keyset_has_more = [False]

    def select(groups):
        merged = [dict(row, profile=name) for name, _ in targets if name in groups
                  for row in groups[name]["sessions"]]
        if order == "settled":
            merged.sort(key=lambda s: (float(s.get("settled_at") or 0), str(s.get("id") or "")), reverse=True)
            if parsed_settled_cursor is not None:
                selected = merged[:limit]
                keyset_has_more[0] = len(merged) > limit
                return {"sessions": selected}
            selected = _pinned_window(merged, offset, limit, archived, settled)
            keyset_has_more[0] = len(merged) > offset + limit
            return {"sessions": selected}
        sort_key = "last_active" if order == "recent" else "started_at"
        merged.sort(key=lambda s: s.get(sort_key) or s.get("started_at") or 0, reverse=True)
        return {"sessions": _pinned_window(merged, offset, limit, archived, settled)}

    query = None
    if not full and not row_filter.active and per_profile <= 500 and parsed_settled_cursor is None:
        query = ("sessions", per_profile, min_messages, archived, settled, order, source, sources, exclude_sources)
    groups, windows = _read_ranked_windows(
        targets, errors, time.time(), scope_for=scope_for, query=query, rank=rank, select=select,
        compact_rows=not full, snapshot=snapshot)
    totals = {name: group["count"] for name, group in groups.items()}
    settled_by_profile = {name: int(group.get("settled_count") or 0) for name, group in groups.items()}
    settled_total = sum(settled_by_profile.values())
    settled_by_ws: dict[str, int] = {}
    for group in groups.values():
        for ws, cnt in (group.get("settled_by_ws") or {}).items():
            settled_by_ws[ws] = settled_by_ws.get(ws, 0) + int(cnt)
    window = windows["sessions"]

    if titles_only:
        # Project after hydration so compressed tips keep inherited titles and the root's start time.
        fields = (
            "id", "profile", "title", "started_at", "pinned", "archived",
            "settled", "settled_at", "settle_after_run", "_lineage_root_id", "_lineage_ids",
        )
        window = [{key: row[key] for key in fields if key in row} for row in window]
    elif not full:
        _strip_session_list_rows(window)
    extra_cursor = (
        {"next_settled_cursor": _format_settled_cursor(window[-1]) if (keyset_has_more[0] and window) else None}
        if use_keyset else {}
    )
    return {"sessions": window, "total": sum(totals.values()), "profile_totals": totals,
            "settled_count": settled_total, "settled_counts_by_profile": settled_by_profile,
            "settled_counts_by_workspace": settled_by_ws,
            "limit": limit, "offset": offset, "errors": errors,
            "storage": _corrupt_profile_stores(targets),
            **extra_cursor,
            **({"search": row_filter.search} if row_filter.search else {})}


@profile_sessions_response_cache("sidebar")
def _sidebar_sessions_payload(
    recents_profile: str = "all", recents_limit: int = 20, recents_exclude: str | None = None,
    cron_limit: int = 50, messaging_limit: int = 100, messaging_exclude: str | None = None,
    settled: str = "include",
    *, snapshot: ListingSnapshot | None = None, min_revision_header: str | None = None):
    """Batched sidebar session slices (recents / cron / messaging) — one profile-DB open per
    refresh instead of three ``/api/profiles/sessions`` calls. Same row projection and 300s
    active heuristic as the per-slice endpoint; all slices use ``min_messages=1`` /
    ``archived=exclude`` / recency order.

    ``recents_profile`` scopes the WHOLE payload, not just recents — the sidebar has one
    scope, so a concrete profile must never show another profile's Telegram threads or
    cronjobs; ``all`` asks for everything.

    See #42651, #65710, #70629.
    """
    if settled not in ("include", "exclude", "only"):
        raise HTTPException(status_code=400, detail="settled must be one of: include, exclude, only")
    recents_scope = (recents_profile or "all").strip() or "all"
    recents_exclude_list = [s for s in (recents_exclude or "").split(",") if s.strip()]
    messaging_exclude_list = [s for s in (messaging_exclude or "").split(",") if s.strip()]
    # (source, exclude) per slice; ``source=cron`` is the implicit cron taxonomy.
    slice_scope = {"recents": (None, recents_exclude_list), "cron": ("cron", None),
                   "messaging": (None, messaging_exclude_list)}
    cap = {"recents": min(max(recents_limit, 1), 500), "cron": min(max(cron_limit, 1), 500),
           "messaging": min(max(messaging_limit, 1), 500)}
    recents_truncated: dict[str, bool] = {}
    profile_totals: dict[str, dict[str, float]] = {}
    errors: list[dict[str, str]] = []
    now = time.time()

    def _slice(store, key, recents_subagents=(False, None)):
        source, exclude = slice_scope[key]
        # Only recents takes subagent runs (sessions.show_subagents); cron/messaging keep shape.
        include_subagents, exclude = recents_subagents if key == "recents" else (False, exclude)
        # include_pinned: a pinned conversation must reach the sidebar even when it has aged
        # past the window, or its Pinned row renders empty.
        return _listing_rows(
            store, source=source, exclude_sources=exclude or None, limit=cap[key], offset=0,
            min_message_count=1, include_archived=False, archived_only=False, settled=settled,
            order_by_last_active=True, compact_rows=True, include_pinned=settled != "only",
            include_subagents=include_subagents, exclude_threads=True, selection_only=True)

    def _build_slices(store, recents_subagents):
        # ``usage`` is aggregated in SQL rather than over the recents window: the window is a
        # page, and a total that shrank when you scrolled would be worse than no total at all.
        recents = _slice(store, "recents", recents_subagents)
        usage = store.usage.usage_totals()
        # How many rows the recents slice would hold unpaged, so a header can state the profile's
        # real size. Counted here, inside the per-store cache, so it costs one COUNT per change
        # of the store and nothing per refresh.
        include_subagents, exclude = recents_subagents
        sessions, _arch, settled_count, settled_by_ws = _listing_counts_with_settled(
            store, exclude_sources=exclude, min_message_count=1, include_subagents=include_subagents,
            settled=settled, exclude_threads=True)
        slices = {"recents": recents,
                  "usage": {"tokens": usage.tokens, "cost_usd": usage.cost_usd, "sessions": sessions,
                            "settled_count": settled_count},
                  "settled_by_ws": settled_by_ws,
                  "cron": _slice(store, "cron"), "messaging": _slice(store, "messaging")}
        return slices

    scanned = (list(snapshot.targets) if snapshot is not None else
               _scoped_profile_targets("GET /api/profiles/sessions/sidebar", recents_scope))
    contributed: set = set()

    def select(groups):
        windows = {}
        for key in slice_scope:
            rows = [dict(row, profile=name) for name, _ in scanned if name in groups
                    for row in groups[name][key]]
            rows.sort(key=_recency, reverse=True)
            windows[key] = _pinned_window(rows, 0, cap[key], "exclude", settled)
        return windows

    def scope_for(home):
        return subagent_listing_scope(home, exclude_sources=recents_exclude_list or None)

    query = ("sidebar", cap["recents"], tuple(recents_exclude_list), cap["cron"], cap["messaging"],
             tuple(messaging_exclude_list), settled)
    groups, windows = _read_ranked_windows(
        scanned, errors, now, snapshot=snapshot, scope_for=scope_for, query=query, rank=_build_slices, select=select)
    # Only the merged window tells which profiles lost rows to the global cutoff.
    # Backfilled archived pins are outside the matching count.
    delivered = Counter(row["profile"] for row in windows["recents"] if not row.get("archived"))
    settled_total = 0
    settled_by_profile: dict[str, int] = {}
    settled_by_ws: dict[str, int] = {}
    for name, slices in groups.items():
        if _slice_has_rows(slices):
            contributed.add(name)
        recents_truncated[name] = slices["usage"]["sessions"] > delivered[name]
        profile_totals[name] = slices["usage"]
        prof_settled = int(slices["usage"].get("settled_count") or 0)
        settled_by_profile[name] = prof_settled
        settled_total += prof_settled
        for ws, cnt in (slices.get("settled_by_ws") or {}).items():
            settled_by_ws[ws] = settled_by_ws.get(ws, 0) + int(cnt)

    for window in windows.values():
        _strip_session_list_rows(window)
    storage = _corrupt_profile_stores(scanned)
    retryable = _retryable_profile_errors(errors, scanned)
    failed_names = {err["profile"] for err in retryable if err.get("profile")}
    corrupt = set(storage)
    live = [name for name, _home in scanned if name not in corrupt]
    scoped_failed = (
        recents_scope != "all"
        and recents_scope in failed_names
        and recents_scope not in contributed
    )
    all_failed = (
        recents_scope == "all"
        and bool(live)
        and not contributed
        and all(name in failed_names for name in live)
    )
    if scoped_failed or all_failed:
        # The whole answer is this profile's (or every profile's) failed scan.
        # Do not include ``sessions``: an empty list is a successful read.
        return {
            "recents": _failed_load_slice(
                retryable, profiles_truncated={}, profiles_usage={}),
            "cron": _failed_load_slice(retryable),
            "messaging": _failed_load_slice(retryable, total=0),
            "errors": errors, "storage": storage}

    body: dict[str, Any] = {
        "recents": {"sessions": windows["recents"], "profiles_truncated": recents_truncated,
                    "profiles_usage": profile_totals, "settled_count": settled_total,
                    "settled_counts_by_profile": settled_by_profile,
                    "settled_counts_by_workspace": settled_by_ws},
        "cron": {"sessions": windows["cron"]},
        "messaging": {"sessions": windows["messaging"],
                      "total": sum(len(group["messaging"]) for group in groups.values())},
        "settled_count": settled_total, "settled_counts_by_profile": settled_by_profile,
        "settled_counts_by_workspace": settled_by_ws,
        "errors": errors, "storage": storage}
    # A sibling profile still listed does not make the failed profile's absence
    # a successful empty slice. Stamp that profile as a failed load with Retry.
    failed = _profiles_failed(retryable)
    if failed:
        body["profiles_failed"] = failed
        for key in ("recents", "cron", "messaging"):
            body[key]["profiles_failed"] = failed
            body[key]["errors"] = [dict(err) for err in retryable]
    return body


@sessions_router.get("/api/profiles/sessions/sidebar")
def get_profiles_sessions_sidebar(
    request: Request = None,
    recents_profile: str = "all", recents_limit: int = 20, recents_exclude: str | None = None,
    cron_limit: int = 50, messaging_limit: int = 100, messaging_exclude: str | None = None,
    settled: str = "include"):
    """The batched sidebar read with the conditional treatment ``/api/sessions`` gets (#165247).

    The payload comes from ``profile_sessions_response_cache`` (query parameters plus each
    profile's store identity and mutation revision); the ETag / If-None-Match handling is
    stamped per request on top of it, so a revalidation that changed nothing answers 304 off
    the reused response: zero bytes, no profile re-scan.
    An in-process call without a request keeps the plain dict contract.
    """
    body = _sidebar_sessions_payload(
        recents_profile=recents_profile, recents_limit=recents_limit,
        recents_exclude=recents_exclude, cron_limit=cron_limit,
        messaging_limit=messaging_limit, messaging_exclude=messaging_exclude,
        settled=settled,
        min_revision_header=_min_revision_from_request(request))
    if request is None:
        return json.loads(body.body) if isinstance(body, Response) else body
    return _conditional_listing(request, body)


def _merge_by_id(into: dict[str, dict[str, Any]], entries: list[dict[str, Any]], child_key: str) -> None:
    """Fold ``entries`` into ``into`` by id, recursing through one child list (repos merge
    their lanes, lanes merge their sessions). Counts add up; everything else is
    first-writer, since the entries describe the same path either way."""
    for entry in entries:
        existing = into.get(entry["id"])
        if existing is None:
            into[entry["id"]] = entry
            continue
        if child_key == "sessions":
            existing["sessions"].extend(entry.get("sessions") or [])
        else:
            children: dict[str, dict[str, Any]] = {c["id"]: c for c in existing.get(child_key) or []}
            _merge_by_id(children, entry.get(child_key) or [], "sessions")
            existing[child_key] = list(children.values())
        if "sessionCount" in existing:
            existing["sessionCount"] = (existing.get("sessionCount") or 0) + (entry.get("sessionCount") or 0)


def _merge_profile_tree(
    merged: dict[str, dict[str, Any]], projects: list[dict[str, Any]], profile: str,
    preview_limit: int, *, paged_mode: bool = False) -> None:
    """Fold one profile's projects into the shared tree, keyed by folder: the same checkout
    in two profiles is one group, as is ``__no_project__`` (else one "Home" per profile), and
    a declared project (``p_<hash>``) folds with another profile's auto entry for the same
    folder. Sessions carry the owning profile; a group header never claims a single owner."""
    from tui_gateway.project_tree import _path_key, session_order_key

    for project in projects:
        lane_sessions = (s for r in project.get("repos") or []
                         for lane in r.get("groups") or []
                         for s in lane.get("sessions") or [])
        for session in [
            *lane_sessions,
            *(project.get("previewSessions") or []),
            *(project.get("shelfSessions") or []),
        ]:
            session["profile"] = profile
            session["is_default_profile"] = profile == "default"

        # Same folder-identity notion the per-profile tree builder uses (``_path_key``):
        # shape-derived — Windows paths case-fold on any host, separators unify, NFC —
        # so the cross-profile merge agrees by construction with the trees it merges.
        key = _path_key(project.get("path") or project["id"])
        # A per-profile read is merged again by its caller, which cannot compute this key.
        project["mergeKey"] = key
        # Session ids are local to a profile. Keep each owner's contiguous slice
        # even when the preview window contains only rows from another profile.
        project["sessionIdGroups"] = [
            {"profile": profile, "projectId": project["id"], "count": len(project.get("sessionIds") or [])}]
        existing = merged.get(key)
        if existing is None:
            merged[key] = project
            continue

        # A declared project carries the label, color and icon the user chose, so it wins
        # the identity when it meets another profile's auto entry.
        if existing.get("isAuto") and not project.get("isAuto"):
            existing, project = project, existing
            merged[key] = existing

        repos: dict[str, dict[str, Any]] = {r["id"]: r for r in existing.get("repos") or []}
        _merge_by_id(repos, project.get("repos") or [], "groups")
        existing["repos"] = list(repos.values())
        existing.setdefault("sessionIds", []).extend(project.get("sessionIds") or [])
        existing["sessionIdGroups"].extend(project["sessionIdGroups"])
        for total_key in ("sessionCount", "settledCount", "totalTokens", "totalCostUsd"):
            existing[total_key] = (existing.get(total_key) or 0) + (project.get(total_key) or 0)
        existing["lastActive"] = max(existing.get("lastActive") or 0, project.get("lastActive") or 0)
        if paged_mode:
            merge_paged_project_nodes(existing, project, preview_limit)
        else:
            previews = (existing.get("previewSessions") or []) + (project.get("previewSessions") or [])
            previews.sort(key=_recency, reverse=True)
            existing["previewSessions"] = previews[:preview_limit]


_SUBTREE_POLICY_UNSET = object()


def _subtree_cache_key(
    name: str,
    home: Path,
    limits: tuple[Any, ...],
    *,
    home_override: Optional[str] = None,
    owner_snapshot: tuple[Any, Any] | None = None,
    policy_key: Any = _SUBTREE_POLICY_UNSET,
) -> tuple[Any, ...] | None:
    if _SIDEBAR_CACHE_TTL_SECONDS <= 0:
        return None
    rev = projects_tree_revision((home,))
    if owner_snapshot is not None:
        owner_ver, soft_entry = owner_snapshot
        if (
            not isinstance(owner_ver, tuple)
            or len(owner_ver) < 7
            or not isinstance(soft_entry, tuple)
            or len(soft_entry) != 2
        ):
            return None
        resolved_home = owner_ver[2]
        db_id = owner_ver[3]
        projects_ver = owner_ver[4]
        resolved_policy_key = owner_ver[5]
        storage_val = owner_ver[6]
        tracked_ver = soft_entry[1]
    else:
        from hermes_cli.projects_db import projects_db_path
        from tui_gateway import server as gateway_server

        owner = profile_scope(home=home)
        storage_state = storage_health(owner).storage_state()
        if storage_state != StorageState.OK:
            return None
        storage_val = storage_state.value
        resolved_home = str(home.resolve())
        state_db = store_location(owner)
        db_id = db_file_identity(state_db)
        tracked_ver = listing_db_version(state_db)
        with _hermes_home_scope(home):
            projects_ver = listing_db_version(projects_db_path())
            resolved_policy_key = (
                gateway_server._repo_discovery_policy_key(gateway_server._repo_discovery_policy())
                if policy_key is _SUBTREE_POLICY_UNSET
                else policy_key
            )
    if (
        (db_id is not None and not isinstance(db_id, tuple))
        or (tracked_ver is not None and not isinstance(tracked_ver, tuple))
        or (projects_ver is not None and not isinstance(projects_ver, tuple))
    ):
        return None
    return (
        name, resolved_home, home_override, storage_val, rev,
        db_id, tracked_ver, projects_ver, resolved_policy_key, limits,
    )


@sessions_router.get("/api/profiles/projects/tree")
def get_profiles_projects_tree(
    preview_limit: int = 3, session_limit: int = 2000, profile: Optional[str] = None,
    per_project_limit: Annotated[Optional[int], Query(ge=1, le=200)] = None,
    pinned_ids: Optional[str] = None,
    settled: str = "include",
    *, request: Request = None,
):
    """As in the sidebar, reuse the encoded tree on HTTP and return owned dicts in-process."""
    norm_pinned = tuple(sorted(set(_csv_list(pinned_ids)))) if pinned_ids else ()
    body = _projects_tree_payload(
        preview_limit, session_limit, profile,
        per_project_limit=per_project_limit, pinned_ids=norm_pinned,
        settled=settled,
        min_revision_header=_min_revision_from_request(request),
    )
    if request is None:
        return json.loads(body.body) if isinstance(body, Response) else body
    return _conditional_listing(request, body)


@profile_sessions_response_cache("projects")
def _projects_tree_payload(
    preview_limit: int, session_limit: int, profile: Optional[str],
    *, per_project_limit: Optional[int] = None, pinned_ids: tuple[str, ...] = (),
    settled: str = "include",
    snapshot: ListingSnapshot | None = None, min_revision_header: str | None = None,
):
    """Project tree for every profile at once, for the all-profiles sidebar.

    ``projects.tree`` over JSON-RPC answers for the backend's own profile only; this runs the
    same builder once per profile against its ``state.db``, scoping the other inputs
    (projects.db, repo-scan policy, junk filters) through the home override. Discovery is
    off: a repo with zero sessions is the same repo in every profile (the disk scan would
    multiply empty lanes by the profile count), and discovery is the one part of the builder
    that writes (policy reconciliation), which a read-only fan-out must not do.

    ``profile`` limits the scan to that one profile: a native grant may read only its own, so
    the Desktop merges one such read per profile by each project's ``mergeKey``.
    """
    if settled not in ("include", "exclude", "only"):
        raise HTTPException(status_code=400, detail="settled must be one of: include, exclude, only")
    from tui_gateway import server as gateway_server
    from tui_gateway.project_tree_paging import clamp_page_size

    paged_mode = per_project_limit is not None
    effective_limit = clamp_page_size(per_project_limit) if paged_mode else preview_limit
    merged: dict[str, dict[str, Any]] = {}
    scoped_session_ids: list[str] = []
    errors: list[dict[str, str]] = []
    targets = (list(snapshot.targets) if snapshot is not None else
               _scoped_profile_targets("GET /api/profiles/projects/tree", profile))
    exclusions = dict(snapshot.exclusions) if snapshot is not None else {}
    snapshot_owners: dict[tuple[str, str], tuple[Any, Any]] = {}
    if snapshot is not None and isinstance(snapshot.projects, tuple) and len(snapshot.projects) == 2:
        _rev, owners = snapshot.projects
        softs = snapshot.soft_validator
        if isinstance(owners, tuple) and len(owners) == len(snapshot.targets) and len(softs) == len(snapshot.targets):
            for (t_name, t_home), owner_ver, soft_entry in zip(snapshot.targets, owners, softs):
                snapshot_owners[(t_name, str(Path(t_home)))] = (owner_ver, soft_entry)

    def _scan_one_project_tree(target):
        name, home = target
        home = Path(home)
        local_errors: list[dict[str, str]] = []
        subtree_limits = (
            ("paged", session_limit, settled) if paged_mode else ("preview", preview_limit, session_limit, settled)
        )
        outer_home_override = get_hermes_home_override()
        subtree_key = _subtree_cache_key(
            name, home, subtree_limits,
            home_override=outer_home_override,
            owner_snapshot=snapshot_owners.get((name, str(home))),
        )
        cached_subtree = (
            project_subtree_cache_get(subtree_key, enabled=_SIDEBAR_CACHE_TTL_SECONDS > 0)
            if subtree_key is not None else None
        )
        if cached_subtree is not None:
            if paged_mode:
                sliced = slice_profile_tree_for_portal(
                    cached_subtree.get("tree"),
                    truncated=bool(cached_subtree.get("truncated", False)),
                    per_project_limit=effective_limit,
                    pinned_ids=pinned_ids,
                    hydrate_fn=lambda rows: _hydrate_rows_from_preview_lru(
                        rows, home, store=None, local_errors=local_errors, name=name
                    ),
                    settled=settled,
                )
                return name, sliced, local_errors
            return name, cached_subtree, local_errors

        key = _rank_key(name, home, session_limit, settled)
        cached = _sidebar_profile_cache_get(key) if key else None

        def _fetch_project_tree_rows(store):
            try:
                return gateway_server._project_tree_rows(
                    store, session_limit, include_preview=False, settled=settled,
                )
            except TypeError:
                return gateway_server._project_tree_rows(store, session_limit)

        def build(store):
            with _hermes_home_scope(home):
                settled_rows = None
                if isinstance(cached, dict) and "rows" in cached:
                    rows = cached["rows"]
                    settled_rows = cached.get("settled_rows")
                elif cached is not None:
                    rows = cached
                else:
                    rows = _fetch_project_tree_rows(store)
                    if settled == "exclude" and store is not None and hasattr(gateway_server, "_project_tree_settled_rows"):
                        settled_rows = gateway_server._project_tree_settled_rows(store)
                    if key is not None and key[1] == _sidebar_version(Path(key[0]), home):
                        cache_val = {"rows": rows, "settled_rows": settled_rows} if settled == "exclude" else rows
                        _sidebar_profile_cache_put(key, cache_val)
                truncated = bool(session_limit and len(rows) >= session_limit)
                tree, _active_id = gateway_server._build_project_tree(
                    None, preview_limit=preview_limit, hydrate=paged_mode, session_limit=session_limit,
                    include_discovered=False, persistence=store, ranked_sessions=rows,
                    excluded_paths=exclusions.get(name), include_preview=False,
                    settled=settled, settled_sessions=settled_rows)
                if paged_mode:
                    if subtree_key is not None and subtree_key == _subtree_cache_key(
                        name, home, subtree_limits,
                        home_override=outer_home_override,
                        policy_key=subtree_key[8],
                    ):
                        project_subtree_cache_put(subtree_key, {"tree": tree, "truncated": truncated})
                    return slice_profile_tree_for_portal(
                        tree,
                        truncated=truncated,
                        per_project_limit=effective_limit,
                        pinned_ids=pinned_ids,
                        hydrate_fn=lambda rows: _hydrate_rows_from_preview_lru(
                            rows, home, store=store, local_errors=local_errors, name=name
                        ),
                        settled=settled,
                    )
                visible_rows = [
                    row
                    for project in tree.get("projects") or []
                    for row in project.get("previewSessions") or []
                    if isinstance(row, dict) and row.get("id")
                ]
                if visible_rows and not _hydrate_rows_from_preview_lru(
                    visible_rows, home, store=store, local_errors=local_errors, name=name
                ):
                    return None
                if subtree_key is not None and subtree_key == _subtree_cache_key(
                    name, home, subtree_limits,
                    home_override=outer_home_override,
                    policy_key=subtree_key[8],
                ):
                    project_subtree_cache_put(subtree_key, tree)
                return tree

        if cached is None:
            tree = _read_profile_db(name, home, local_errors, build)
        else:
            # The store is unchanged. Resolve folders, project metadata and Git
            # again without opening a second reader on the user's session DB.
            try:
                tree = build(None)
            except Exception as exc:  # health: allow BLE001 -- surface per-owner errors and log once via the shared reader
                if is_read_plane_only() and is_read_plane_wal_readonly_error(exc):
                    if isinstance(exc, HTTPException) and exc.status_code == 503:
                        raise
                    raise HTTPException(
                        status_code=503,
                        detail="Read plane cannot read closed WAL store; delegating to primary gateway",
                    ) from exc
                _warn_profile_read_error(name, exc)
                local_errors.append({"profile": name, "error": str(exc)})
                tree = None
        return name, tree, local_errors

    for name, tree, local_errors in _fanout_profile_calls(targets, _scan_one_project_tree):
        errors.extend(local_errors)
        if tree is not None:
            _merge_profile_tree(merged, tree["projects"], name, effective_limit, paged_mode=paged_mode)
            scoped_session_ids.extend(tree["scoped_session_ids"])

    # active_id is None: ownership is per profile, so no project is "the active one" here.
    projects = sorted(merged.values(), key=lambda p: p.get("lastActive") or 0, reverse=True)
    return {"projects": projects, "active_id": None, "scoped_session_ids": scoped_session_ids,
            "errors": errors}



# `gh pr create` prints the PR url and nothing else, so a tool result whose whole output IS a
# PR url means this session opened that PR; a url inside prose is a session TALKING about one.
_PR_URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/(\d+)/?$")


def _pr_url_from_tool_output(content: str) -> Optional[tuple[int, str]]:
    """The (number, url) a tool result announces, or None."""
    try:
        output = (json.loads(content) or {}).get("output")
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    if not isinstance(output, str):
        return None
    match = _PR_URL_RE.match(output.strip())
    return (int(match.group(1)), match.group(0)) if match else None


@sessions_router.post("/api/profiles/sessions/pull-requests")
def post_profiles_sessions_pull_requests(body: SessionPrScanBody, profile: Optional[str] = None):
    """The PR each of these sessions opened, recovered from its own transcript: a session
    that starts in the main checkout and works in a worktree has no branch of its own, so
    its PR is invisible to the branch join — but ``gh pr create`` ran in the conversation
    (see ``_pr_url_from_tool_output``). Read-only across every profile."""
    wanted = list(dict.fromkeys(s for s in (body.ids or []) if s))[:2000]
    if not wanted:
        return {"pull_requests": {}, "scanned": []}

    found: dict[str, dict[str, Any]] = {}

    def _read(store):
        for pr in store.messages.find_pr_url_hits(wanted):
            parsed = _pr_url_from_tool_output(pr.content)
            if parsed:
                # Oldest-first, so a later `gh pr create` (the replacement PR) wins.
                found[pr.session_id] = {"number": parsed[0], "url": parsed[1]}

    for name, home in _scoped_profile_targets("POST /api/profiles/sessions/pull-requests", profile):
        _read_profile_db(name, home, None, _read)

    # ``scanned``: every id looked at, so the caller can remember "nothing there".
    return {"pull_requests": found, "scanned": wanted}


def _read_profiles_sync() -> dict[str, Any]:
    from hermes_cli import profiles as profiles_mod
    try:
        # Polled by the Desktop on every focus/roster tick: never walk skill trees in-request.
        profiles = [_profile_to_dict(p) for p in profiles_mod.list_profiles(lazy_skill_count=True)]
        from hermes_cli.gateway_connections import local_machine_display_name
        machine_name = local_machine_display_name()
        if machine_name:
            for row in profiles:
                if (row.get("name") == "default" and not (row.get("display_name") or "").strip()
                        and not (row.get("bot_title") or "").strip()):
                    row["display_name"] = machine_name
                    row["display_name_from_machine"] = True
    except Exception:  # health: allow BLE001 -- logs full traceback via _log.exception and falls back to dir scan
        _log.exception("GET /api/profiles failed; falling back to profile directory scan")
        profiles = _fallback_profile_dicts(profiles_mod)
    return {"profiles": scope_to_launch_profile(profiles, lambda row: row.get("name")),
            "unfinished_deletes": scope_to_launch_profile(_unfinished_delete_rows(), lambda row: row["name"])}


@functools.partial(coalesced_read, thread_runner=lambda func: run_in_threadpool(func))
def _read_profiles():
    return _read_profiles_sync()


def _unfinished_delete_rows() -> list[dict[str, str]]:
    """What ``hermes profile list`` shows as delete incomplete, with its finish-or-keep remedy."""
    from hermes_cli.profiles_remove import delete_incomplete_message, unfinished_deletes
    rows = []
    try:
        for name, path in unfinished_deletes():
            if message := delete_incomplete_message(name, path):  # None once a racing delete finished
                rows.append({"name": name, "path": str(path), "message": message})
    except OSError:  # never 500 the profile list over the notice beside it
        _log.exception("GET /api/profiles could not list unfinished profile deletes")
        return []
    return rows


@router.get("/api/profiles")
async def list_profiles_endpoint(request: Request = None):
    from hermes_cli.web_routers.sessions import _conditional_body_response

    cache_key = profiles_list_cache_key(str(get_process_hermes_home()))
    hit_body, is_stale = profiles_list_cache_lookup(cache_key)
    if hit_body is not None:
        if is_stale:
            schedule_profiles_list_revalidate(cache_key, _read_profiles_sync)
        if request is None:
            return json.loads(hit_body)
        resp = _conditional_body_response(request, hit_body)
        if is_stale:
            resp.headers[CACHE_STALE_HEADER] = "1"
        return resp

    data = await _read_profiles()
    body = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
    profiles_list_cache_store(cache_key, body)
    if request is None:
        return data
    return _conditional_body_response(request, body)


@router.post("/api/profiles")
async def create_profile_endpoint(body: ProfileCreate):
    explicit_source = (body.clone_from or "").strip()
    if explicit_source:
        # Clone config/skills/SOUL (or full state when clone_all) from the named source.
        clone_from, clone_config = explicit_source, not body.clone_all
    elif body.clone_all:
        # Historical dashboard behavior: clone-all with no explicit source copies default.
        clone_from, clone_config = "default", False
    else:
        clone_from = "default" if body.clone_from_default else None
        clone_config = body.clone_from_default
    from hermes_cli.profile_provision import CREATE_REFUSALS, ProfileCreateRequest, provision_profile
    provider = (body.provider or "").strip()
    model = (body.model or "").strip()
    request = ProfileCreateRequest(
        name=body.name, clone_from=clone_from, clone_all=body.clone_all, clone_config=clone_config,
        no_skills=body.no_skills, description=body.description, clone_channels=body.clone_channels,
        soul=body.soul,
        model=model, provider=provider, model_validate_in=get_process_hermes_home(),
        mcp_servers=tuple(body.mcp_servers), keep_skills=tuple(body.keep_skills),
        mirror_credentials=body.mirror_credentials, share_auth=body.share_auth)
    with _profile_errors("POST /api/profiles failed", not_found=(),
                         bad_request=CREATE_REFUSALS):
        # Off the loop: creation asks a live multiplexer to serve the profile now over its control
        # socket, and on the gateway's own listener (the Webapp) that socket answers on this loop.
        result = await asyncio.to_thread(provision_profile, request)
    path = result.path

    # Hub installs spawn async, scoped via `-p <name>` (a fresh subprocess re-binds
    # skills_hub.SKILLS_DIR at import). PIDs go back for the UI to poll.
    def _spawn_install(ident: str):
        return _spawn_hermes_action(["-p", body.name, "skills", "install", ident, "--yes"],
                                    _hub_action_name("install", ident, body.name)).pid

    hub_installs: list[dict[str, Any]] = [
        {"identifier": ident, "pid": _best_effort(
            "Spawning hub-skill install %s for new profile %s failed", ident, body.name,
            fn=lambda: _spawn_install(ident))}
        for ident in ((i or "").strip() for i in body.hub_skills) if ident]

    invalidate_roster_host_cache()
    _invalidate_profiles_list_cache()
    invalidate_profile_cache()
    return {"ok": True, "name": body.name, "path": str(path), "model_set": result.model_set,
            "model_error": result.model_error, "mcp_written": result.mcp_written,
            "skills_disabled": result.skills_disabled, "hub_installs": hub_installs,
            "soul_set": body.soul is not None, "warnings": result.warnings}


@router.get("/api/profiles/active")
async def get_active_profile_endpoint():
    """``active`` is the sticky default written by ``hermes profile use`` (what new CLI
    invocations pick up); ``current`` is the profile this running dashboard is scoped to."""
    from hermes_cli import profiles as profiles_mod

    def _run():
        # Both reads touch the filesystem; one hop so sidebar polling costs one round-trip.
        def _or_default(fn, on_error="default"):
            try:
                return fn() or "default"
            except Exception:
                return on_error
        # A dashboard that cannot name its own home must not read as the machine
        # dashboard: "default" is exactly what lets the SPA adopt the sticky profile.
        return {"active": _or_default(profiles_mod.get_active_profile),
                "current": _or_default(profiles_mod.get_active_profile_name, on_error="custom")}

    return await run_in_threadpool(_run)


@router.post("/api/profiles/active")
async def set_active_profile_endpoint(body: ProfileActiveUpdate):
    """Set the sticky active profile (mirrors ``hermes profile use``); does not retarget the
    running dashboard, only subsequent CLI commands and gateways."""
    from hermes_cli import profiles as profiles_mod
    with _profile_errors("POST /api/profiles/active failed"):
        # Stats the target, creates the state directory, writes via temp file + replace.
        await run_in_threadpool(profiles_mod.set_active_profile, body.name)
    invalidate_roster_host_cache()
    _invalidate_profiles_list_cache()
    invalidate_profile_cache()
    return {"ok": True, "active": profiles_mod.normalize_profile_name(body.name)}


@router.get("/api/profiles/{name}/setup-command")
async def get_profile_setup_command(name: str):
    return {"command": _profile_setup_command(name)}


# (executable, flag): None = takes one quoted `sh -lc '…'` string after -e; "" = argv follows
# the executable directly (kitty).
_LINUX_TERMINALS = (
    ("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"),
    ("xfce4-terminal", None), ("mate-terminal", None), ("lxterminal", None),
    ("tilix", "-e"), ("alacritty", "-e"), ("kitty", ""), ("xterm", "-e"))


def _linux_terminal_commands(command: str) -> list:
    sh = ["sh", "-lc", command]
    quoted = f"sh -lc '{command}'"
    return [
        (exe, [exe, "-e", quoted] if flag is None else [exe, *([flag] if flag else []), *sh])
        for exe, flag in _LINUX_TERMINALS]


@router.post("/api/profiles/{name}/open-terminal")
async def open_profile_terminal_endpoint(name: str):
    with _profile_errors("POST /api/profiles/%s/open-terminal failed", name):
        command = _profile_setup_command(name)

        if sys.platform.startswith("win"):
            subprocess.Popen(["cmd.exe", "/c", "start", "", command])  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
        elif sys.platform == "darwin":
            escaped = command.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e",  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
                              f'tell application "Terminal"\nactivate\ndo script "{escaped}"\nend tell'])
        else:
            for executable, popen_args in _linux_terminal_commands(command):
                if await asyncio.to_thread(subprocess.call, ["which", executable], stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL) == 0:
                    subprocess.Popen(popen_args)  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
                    break
            else:
                raise HTTPException(status_code=400, detail="No supported terminal emulator found")
    return {"ok": True, "command": command}


@router.patch("/api/profiles/{name}")
async def rename_profile_endpoint(name: str, body: ProfileRename):
    from hermes_cli import profiles as profiles_mod
    with _profile_errors("PATCH /api/profiles/%s failed", name,
                         bad_request=(ValueError, FileExistsError)):
        # Stops a running gateway (10 s poll), renames the directory, lets the profile's memory
        # provider re-key its state and regenerates the wrapper script.
        path = await run_in_threadpool(profiles_mod.rename_profile, name, body.new_name)
    # For the default profile the rename lands as a presentation-only display_name; the
    # canonical id ("default") is always returned so callers keying on `name` stay correct.
    try:
        is_default = profiles_mod.normalize_profile_name(name) == "default"
    except ValueError:
        is_default = False
    invalidate_roster_host_cache()
    _invalidate_profiles_list_cache()
    invalidate_profile_cache()
    if is_default:
        return {"ok": True, "name": "default", "display_name": body.new_name.strip(), "path": str(path)}
    return {"ok": True, "name": profiles_mod.normalize_profile_name(body.new_name), "path": str(path)}


@router.delete("/api/profiles/{name}")
async def delete_profile_endpoint(name: str):
    """The dashboard collects the user's confirmation in its own dialog, so ``yes=True``
    always skips the CLI's interactive prompt.

    A delete whose identity settlement stays pending answers ``ok`` with ``settlement_pending``
    and the retry command: the profile directory is already gone, and folding that state into
    the generic 500 made a dashboard client read a completed delete as a failure (its retry
    then 404'd)."""
    from hermes_cli import profiles as profiles_mod
    try:
        with _profile_errors("DELETE /api/profiles/%s failed", name):
            # Polls a running gateway's PID for up to 10 s, then rmtree()s the directory; on the
            # loop that parks every request past the desktop's 10 s WebSocket ready-probe.
            path = await run_in_threadpool(profiles_mod.delete_profile, name, yes=True)
    except ProfileIdentitySettlementPending as exc:
        return {"ok": True, "path": str(exc.path), "identity_settled": False,
                "settlement_pending": True, "retry_command": exc.retry_command}
    invalidate_roster_host_cache()
    _invalidate_profiles_list_cache()
    invalidate_profile_cache()
    return {"ok": True, "path": str(path)}


@router.get("/api/profiles/{name}/soul")
async def get_profile_soul(name: str):
    soul_path = _resolve_profile_dir(name) / "SOUL.md"
    def _run():
        # Probe and read in one hop (two round-trips would widen the check/read window).
        if not soul_path.exists():
            return _MISSING
        return soul_path.read_text(encoding="utf-8-sig")

    content = await _read_off_loop(_run, "SOUL.md", OSError)
    if content is _MISSING:
        return {"content": "", "exists": False}
    return {"content": content, "exists": True}


@router.put("/api/profiles/{name}/soul")
async def update_profile_soul(name: str, body: ProfileSoulUpdate):
    soul_path = _resolve_profile_dir(name) / "SOUL.md"

    def _run():
        from utils import atomic_write_text
        # Atomic: a bare write_text() truncates SOUL.md before the new body lands, and the
        # paired GET reports an unreadable file as "never set" — so an interrupted save would
        # make the editor's next Save persist an empty document. preserve_mode keeps an
        # existing file's mode/owner; create_mode=0o644 covers the first save (profiles
        # chmods only .env to 0600 and SOUL.md is not a secret).
        atomic_write_text(soul_path, body.content, preserve_mode=True, create_mode=0o644)

    try:
        # Temp file + fsync + replace blocks for as long as the filesystem takes to commit.
        await run_in_threadpool(_run)
    except OSError as e:
        _log.exception("PUT /api/profiles/%s/soul failed", name)
        raise HTTPException(status_code=500, detail=f"Could not write SOUL.md: {e}")
    return {"ok": True}


@router.put("/api/profiles/{name}/description")
async def update_profile_description_endpoint(name: str, body: ProfileDescriptionUpdate):
    """Set or clear a profile's role description (kanban routing signal), stored as
    user-authored (``description_auto: false``) so the auto-describer won't overwrite it."""
    from hermes_cli import profiles as profiles_mod
    profile_dir = _resolve_profile_dir(name)
    text = (body.description or "").strip()
    with _profile_errors("PUT /api/profiles/%s/description failed", name,
                         not_found=(), bad_request=()):
        await run_in_threadpool(
            profiles_mod.write_profile_meta, profile_dir, description=text, description_auto=False)
    _invalidate_profiles_list_cache()
    return {"ok": True, "description": text, "description_auto": False}


@router.put("/api/profiles/{name}/model")
async def update_profile_model_endpoint(name: str, body: ProfileModelUpdate):
    """Set the main model for a specific profile's config.yaml without touching the dashboard's
    own profile — ``POST /api/model/set`` (main scope) via the HERMES_HOME override."""
    profile_dir = _resolve_profile_dir(name)
    provider = (body.provider or "").strip()
    model = (body.model or "").strip()
    if not provider or not model:
        raise HTTPException(status_code=400, detail="provider and model are required")
    from hermes_cli.model_assignment import ModelAssignmentRejected
    with _profile_errors("PUT /api/profiles/%s/model failed", name,
                         not_found=(), bad_request=(ModelAssignmentRejected,)):
        await run_in_threadpool(_write_profile_model, profile_dir, provider, model)
    _invalidate_profiles_list_cache()
    return {"ok": True, "provider": provider, "model": model}


@router.post("/api/profiles/{name}/describe-auto")
async def describe_profile_auto_endpoint(name: str, body: ProfileDescribeAuto):
    """Auto-generate a profile's description via the auxiliary LLM (mirrors ``hermes profile
    describe <name> --auto``). A failed generation is ``ok: false`` with a reason rather than
    an HTTP error so the UI can surface it inline and let the operator retry."""
    # Resolution stays on the loop: it owns the 400/404 mapping the 500 fallback would flatten.
    _resolve_profile_dir(name)

    def _run():
        from hermes_cli import profile_describer
        from hermes_cli.web_server_profiles import _config_profile_scope

        # describe_profile reads this profile's API key through the auxiliary
        # client. Under multiplexing an unscoped secret read is fail-closed, so
        # without a bound scope the generation always dies as
        # "LLM error: UnscopedSecretError" regardless of configuration.
        # named=True: a profile named "current" is that profile here, not the
        # dashboard's own. Not _profile_scope: this call can sit on the network
        # for 60 s and must not hold the config mutation lock.
        with _config_profile_scope(name, named=True):
            return profile_describer.describe_profile(name, overwrite=bool(body.overwrite))

    with _profile_errors("POST /api/profiles/%s/describe-auto failed", name,
                         not_found=(), bad_request=()):
        # A synchronous LLM round-trip with a 60 s ceiling; on the loop it stalls everything.
        outcome = await run_in_threadpool(_run)
    # description_auto mirrors ok: a failed sweep leaves any existing description untouched.
    if outcome.ok:
        _invalidate_profiles_list_cache()
    return {"ok": bool(outcome.ok), "reason": outcome.reason, "description": outcome.description,
            "description_auto": bool(outcome.ok)}


# ── Export / Import ── wraps hermes_cli.profiles.export_profile / import_profile. Paths are
# exchanged, not bytes — the desktop backends share the filesystem with the native dialogs.


def _read_desktop_overlay(profile_dir: Path) -> Any:
    """The desktop appearance overlay bundled with an imported profile
    (``desktop.json`` at the profile root); raises when unreadable."""
    return json.loads((profile_dir / "desktop.json").read_text(encoding="utf-8-sig"))


@router.post("/api/profiles/{name}/export")
async def export_profile_endpoint(request: Request, name: str, body: ProfileExport):
    result = await save_archive(request, name, (body.output or "").strip(), body.extra_files)
    return {"ok": True, "archive": str(result)}


@router.post("/api/profiles/{name}/export/download")
async def download_profile_export_endpoint(
    request: Request,
    name: str,
    body: ProfileExport = Body(default_factory=ProfileExport),
):
    return Download(request, name, body.extra_files)


@router.post("/api/profiles/import")
async def import_profile_endpoint(body: ProfileImport):
    from hermes_cli import profiles as profiles_mod
    archive = (body.archive or "").strip()
    if not archive:
        raise HTTPException(status_code=400, detail="archive path is required")

    with _profile_errors("POST /api/profiles/import failed",
                         bad_request=(ValueError, FileExistsError)):
        profile_dir = await run_in_threadpool(
            profiles_mod.import_profile, archive, name=(body.name or "").strip() or None)

    imported = profile_dir.name

    # Match the CLI import flow: create the wrapper alias when it's safe.
    _best_effort("Creating wrapper for imported profile %s failed", imported,
                 fn=lambda: (profiles_mod.check_alias_collision(imported)
                             or profiles_mod.create_wrapper_script(imported)))

    # Bundled desktop appearance overlay, so the desktop needn't make another round-trip.
    desktop_overlay = None
    overlay_path = profile_dir / "desktop.json"
    if overlay_path.is_file():
        desktop_overlay = _best_effort(
            "Reading desktop.json from imported profile %s failed", imported,
            fn=lambda: _read_desktop_overlay(profile_dir))
    invalidate_roster_host_cache()
    _invalidate_profiles_list_cache()
    invalidate_profile_cache()
    return {"ok": True, "name": imported, "path": str(profile_dir), "desktop": desktop_overlay}


@router.get("/api/profiles/{name}/desktop-overlay")
async def get_profile_desktop_overlay(name: str):
    """The desktop appearance/interface overlay bundled with an imported profile
    (``desktop.json`` at the profile root), or ``exists: false``."""
    profile_dir = _resolve_profile_dir(name)

    def _run():
        # Probe and read in one hop; _MISSING because desktop.json may hold ``null``.
        if not (profile_dir / "desktop.json").is_file():
            return _MISSING
        return _read_desktop_overlay(profile_dir)

    overlay = await _read_off_loop(_run, "desktop.json", Exception)
    if overlay is _MISSING:
        return {"exists": False, "desktop": None}
    return {"exists": True, "desktop": overlay}
