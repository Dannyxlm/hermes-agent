"""Cursor-paged ``projects.tree`` and ``projects.project_sessions`` (Sidebar Perf S4).

Keeps at most one bounded snapshot slot per ``(profile_home, profile_name)`` so consecutive
``Load older`` requests walk a stable page set without repeating DB reads or git probes. Every
cursor also carries the anchor chat's exact keyset ``(last_active, session_id)``. While a
cursor's order is retained, replies can move chats without skipping them. After eviction,
expiry or a restart, resume from the keyset in the current order.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Literal

from hermes_cli.sqlite_safe_read import sqlite_data_version_token
from hermes_constants import get_hermes_home
from persistence.core.health import StorageState
from persistence.core.identity import SessionId
from persistence_assembly import open_long_read, profile_scope, storage_health, store_home_key, store_location
from tui_gateway.project_tree import session_order_key, settled_order_key, stamp_profile

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 200
MAX_CACHED_PROFILES = 32
SNAPSHOT_TTL_SECONDS = 120.0
# A drill-in immediately following the overview can reuse its ranking. A
# later open must recheck filesystem placement even without a SQLite write.
_FIRST_PAGE_TTL_SECONDS = 5.0
_CURSOR_VERSION = 2
_SETTLED_MODES = frozenset({"include", "exclude", "only"})
SettledMode = Literal["include", "exclude", "only"]


def normalize_settled_mode(value: Any) -> SettledMode:
    """Validate optional ``settled`` mode; omitted defaults to ``'include'`` for R14 backward compatibility."""
    if value is None:
        return "include"
    if isinstance(value, str) and value in _SETTLED_MODES:
        return value  # type: ignore[return-value]
    raise ValueError("settled must be one of: include, exclude, only")


def _order_key_for(settled: SettledMode) -> Callable[[dict[str, Any]], tuple[float, str]]:
    return settled_order_key if settled == "only" else session_order_key


class InvalidCursorError(ValueError):
    """Raised when a paging cursor is malformed, wrong version, or for another project."""


@dataclass(frozen=True)
class ParsedCursor:
    project_id: str
    last_active: float
    session_id: str
    snapshot_id: str
    settled: SettledMode = "include"


@dataclass(frozen=True)
class _CursorOrder:
    created_at: float
    snapshot_id: str
    keys: tuple[tuple[float, str], ...]


@dataclass(frozen=True)
class _ProjectEntry:
    full_node: dict[str, Any]
    ordered_sessions: list[dict[str, Any]]
    snapshot_id: str
    prior_order: _CursorOrder | None = None

    def retained(self, cursor: ParsedCursor, now: float) -> _CursorOrder | None:
        prior = self.prior_order
        if prior and prior.snapshot_id == cursor.snapshot_id and now - prior.created_at < SNAPSHOT_TTL_SECONDS:
            return prior
        return None


@dataclass(frozen=True)
class _Generation:
    epoch: int
    revision: tuple
    sessions: tuple
    projects: tuple
    discovery: str

    def same_stores(self, other: _Generation) -> bool:
        # Only the first part of a data_version token identifies the backing file.
        return (self.epoch, self.sessions[0], self.projects[0]) == (other.epoch, other.sessions[0], other.projects[0])


@dataclass(frozen=True)
class _SnapshotData:
    created_at: float
    generation: _Generation | None
    active_id: str | None
    session_limit: int | None
    truncated: bool
    projects: dict[str, _ProjectEntry]
    settled: SettledMode = "include"


def _project_snapshot_id(
    project_id: str,
    full_node: dict[str, Any],
    ordered_sessions: list[dict[str, Any]],
    *,
    settled: SettledMode = "include",
) -> str:
    """Deterministic per-project ordering hash so unchanged projects keep byte-identical
    ``nextCursor`` across tree refreshes (preserving ``replaceEqualDeep`` identity on Desktop)."""
    order_key = _order_key_for(settled)
    h = hashlib.sha256()
    h.update(project_id.encode("utf-8"))
    h.update(f"\0{settled}\0{int(full_node.get('sessionCount', 0))}".encode())
    for row in ordered_sessions:
        ts, sid = order_key(row)
        h.update(f"\0{sid}:{ts!r}".encode())
    return h.hexdigest()[:12]


@dataclass
class _ModeSlot:
    tree: _SnapshotData | None = None
    active_project: _SnapshotData | None = None


@dataclass
class _ProfileSlot:
    by_settled: dict[str, _ModeSlot] = field(default_factory=dict)

    def mode(self, settled: SettledMode) -> _ModeSlot:
        slot = self.by_settled.get(settled)
        if slot is None:
            slot = _ModeSlot()
            self.by_settled[settled] = slot
        return slot

    @property
    def tree(self) -> _SnapshotData | None:
        default_slot = self.by_settled.get("include")
        if default_slot is not None and default_slot.tree is not None:
            return default_slot.tree
        for slot in self.by_settled.values():
            if slot.tree is not None:
                return slot.tree
        return None

    @property
    def active_project(self) -> _SnapshotData | None:
        default_slot = self.by_settled.get("include")
        if default_slot is not None and default_slot.active_project is not None:
            return default_slot.active_project
        for slot in self.by_settled.values():
            if slot.active_project is not None:
                return slot.active_project
        return None


_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_EPOCH = 0
_SNAPSHOTS: OrderedDict[tuple[str, str], _ProfileSlot] = OrderedDict()


def clear_snapshots() -> None:
    """Drop all cached paging snapshots (tests and explicit cache resets)."""
    global _SNAPSHOT_EPOCH
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_EPOCH += 1
        _SNAPSHOTS.clear()


def clamp_page_size(value: int | None) -> int:
    if value is None:
        return DEFAULT_PAGE_SIZE
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE
    return max(1, min(MAX_PAGE_SIZE, parsed))


def encode_cursor(
    project_id: str, session: dict[str, Any], snapshot_id: str, *, settled: SettledMode = "include",
) -> str:
    ts, session_id = _order_key_for(settled)(session)
    payload = {
        "v": _CURSOR_VERSION,
        "p": project_id,
        "t": ts,
        "id": session_id,
        "s": snapshot_id,
        "m": settled,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(raw: str, expected_project_id: str, *, expected_settled: SettledMode = "include") -> ParsedCursor:
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidCursorError("cursor must be a non-empty string")
    token = raw.strip()
    padding = "=" * (-len(token) % 4)
    try:
        decoded = base64.urlsafe_b64decode((token + padding).encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise InvalidCursorError("invalid cursor encoding") from exc
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        raise InvalidCursorError("unsupported cursor version")
    project_id = data.get("p")
    session_id = data.get("id")
    snapshot_id = data.get("s")
    raw_t = data.get("t")
    cursor_settled = data.get("m", "include")
    if project_id != expected_project_id:
        raise InvalidCursorError("cursor does not belong to this project")
    if cursor_settled not in _SETTLED_MODES or cursor_settled != expected_settled:
        raise InvalidCursorError("cursor settled mode mismatch")
    if not isinstance(session_id, str) or not session_id:
        raise InvalidCursorError("cursor missing session id")
    if not isinstance(snapshot_id, str):
        raise InvalidCursorError("cursor missing snapshot id")
    if not isinstance(raw_t, (int, float)) or isinstance(raw_t, bool) or not math.isfinite(raw_t):
        raise InvalidCursorError("cursor has invalid timestamp")
    return ParsedCursor(
        project_id=project_id,
        last_active=float(raw_t),
        session_id=session_id,
        snapshot_id=snapshot_id,
        settled=cursor_settled,
    )


def _profile_key(profile_home: str, profile_name: str) -> tuple[str, str]:
    resolved = os.path.realpath(profile_home) if profile_home else ""
    return (resolved, profile_name or "default")


def _generation(home: str) -> _Generation | None:
    """The cursor is an ordering anchor, not proof the rows still have the same contents."""
    from tui_gateway import server

    scope = profile_scope(home=Path(home))
    location = store_location(scope)
    if location is None or storage_health(scope).storage_state() != StorageState.OK:
        return None
    # Both tokens include file identity and probe generation. Session projection
    # revisions alone omit costs, ordering timestamps and message-only edits.
    sessions = sqlite_data_version_token(location)
    projects = sqlite_data_version_token(Path(home) / "projects.db")
    if sessions is None or projects is None:
        return None
    # The dashboard is optional. Its process-local counters only change once
    # this module is loaded. Don't import FastAPI on the TUI's hot path.
    cache = sys.modules.get("hermes_cli.web_routers.profile_sessions_cache")
    revision = getattr(cache, "projects_tree_revision", None)
    return _Generation(
        _SNAPSHOT_EPOCH, revision((home,)) if revision else (), sessions, projects,
        server._repo_discovery_policy_key(server._repo_discovery_policy()),
    )


def _store_snapshot(
    key: tuple[str, str],
    snapshot: _SnapshotData,
    *,
    is_tree: bool,
) -> None:
    generation = snapshot.generation
    if generation is None or generation != _generation(key[0]):
        return
    with _SNAPSHOT_LOCK:
        if generation.epoch != _SNAPSHOT_EPOCH or time.monotonic() - snapshot.created_at >= SNAPSHOT_TTL_SECONDS:
            return
        slot = _SNAPSHOTS.get(key)
        if slot is None:
            slot = _ProfileSlot()
            _SNAPSHOTS[key] = slot
        else:
            _SNAPSHOTS.move_to_end(key)
        mode_slot = slot.mode(snapshot.settled)
        current = mode_slot.tree if is_tree else mode_slot.active_project
        if current is not None and current.created_at >= snapshot.created_at:
            return
        if is_tree:
            mode_slot.tree = snapshot
        else:
            mode_slot.active_project = snapshot
        while len(_SNAPSHOTS) > MAX_CACHED_PROFILES:
            _SNAPSHOTS.popitem(last=False)


def _lookup_snapshot(
    key: tuple[str, str],
    project_id: str,
    cursor: ParsedCursor | None,
    requested_session_limit: int | None,
    generation: _Generation | None,
    *,
    settled: SettledMode = "include",
) -> _SnapshotData | None:
    now = time.monotonic()
    with _SNAPSHOT_LOCK:
        slot = _SNAPSHOTS.get(key)
        if slot is None or generation is None or generation.epoch != _SNAPSHOT_EPOCH:
            return None
        _SNAPSHOTS.move_to_end(key)
        mode_slot = slot.by_settled.get(settled)
        if mode_slot is None:
            return None
        candidates = [s for s in (mode_slot.active_project, mode_slot.tree) if s is not None]
        for snap in sorted(candidates, key=lambda s: s.created_at, reverse=True):
            if snap.generation != generation or now - snap.created_at >= SNAPSHOT_TTL_SECONDS:
                continue
            if snap.session_limit != requested_session_limit or snap.settled != settled:
                continue
            entry = snap.projects.get(project_id)
            if entry is None:
                if snap is mode_slot.tree and not snap.truncated:
                    return None  # a newer complete overview no longer contains the project
                continue
            if cursor is not None:
                return snap if entry.snapshot_id == cursor.snapshot_id or entry.retained(cursor, now) else None
            # Discovery-only nodes have no drill-in, and Home / auto buckets
            # depend on current filesystem placement. Never infer completeness.
            if (now - snap.created_at >= _FIRST_PAGE_TTL_SECONDS or snap.truncated
                    or entry.full_node.get("isAuto") or entry.full_node.get("isNoProject")):
                return None
            return snap
        return None


def _retain_cursor_order(key: tuple[str, str], snapshot: _SnapshotData, cursor: ParsedCursor) -> _SnapshotData:
    """Keep at most one previous ordering on a refreshed drill-in, never its row contents."""
    entry = snapshot.projects.get(cursor.project_id)
    generation = snapshot.generation
    if entry is None or generation is None or cursor.snapshot_id == entry.snapshot_id:
        return snapshot
    with _SNAPSHOT_LOCK:
        slot = _SNAPSHOTS.get(key)
        mode_slot = slot.by_settled.get(snapshot.settled) if slot else None
        candidates = (mode_slot.active_project, mode_slot.tree) if mode_slot else ()
    now = time.monotonic()
    order_key = _order_key_for(snapshot.settled)
    for old in candidates:
        if old is None or old.generation is None or old.session_limit != snapshot.session_limit:
            continue
        if old.settled != snapshot.settled:
            continue
        if now - old.created_at >= SNAPSHOT_TTL_SECONDS or not generation.same_stores(old.generation):
            continue
        previous = old.projects.get(cursor.project_id)
        if previous is None:
            continue
        order = previous.retained(cursor, now)
        if previous.snapshot_id == cursor.snapshot_id:
            order = _CursorOrder(old.created_at, cursor.snapshot_id,
                                 tuple(map(order_key, previous.ordered_sessions)))
        if order is not None:
            return replace(snapshot, projects={cursor.project_id: replace(entry, prior_order=order)})
    return snapshot


def _session_matches_ids(session: dict[str, Any], target_ids: set[str]) -> bool:
    if not target_ids:
        return False
    sid = session.get("id")
    if isinstance(sid, str) and sid in target_ids:
        return True
    root = session.get("_lineage_root_id")
    if isinstance(root, str) and root in target_ids:
        return True
    lineage = session.get("_lineage_ids")
    if isinstance(lineage, (list, tuple)):
        return any(isinstance(item, str) and item in target_ids for item in lineage)
    return False


def _copy_session_row(session: dict[str, Any], running_ids: set[str]) -> dict[str, Any]:
    row = dict(session)
    # Pages share the ranked rows, including the aliases used by shelf matching.
    if isinstance(aliases := row.get("_lineage_ids"), list):
        row["_lineage_ids"] = aliases.copy()
    if _session_matches_ids(row, running_ids):
        row["is_active"] = True
    return row


def _collect_shelf_sessions(
    ordered_sessions: list[dict[str, Any]],
    page_ids: dict[str, int],
    pinned_ids: set[str],
    running_ids: set[str],
) -> list[dict[str, Any]]:
    shelf: list[dict[str, Any]] = []
    for session in ordered_sessions:
        sid = session.get("id")
        if sid in page_ids:
            continue
        is_pinned = bool(session.get("pinned")) or _session_matches_ids(session, pinned_ids)
        is_running = bool(session.get("is_active")) or _session_matches_ids(session, running_ids)
        if is_pinned or is_running:
            shelf.append(_copy_session_row(session, running_ids))
    return shelf


def _retained_page(
    project_id: str, ordered_sessions: list[dict], prior_order: _CursorOrder, anchor: tuple[float, str], limit: int,
    *, settled: SettledMode = "include",
) -> tuple[list[dict], str | None]:
    # Compression can replace a chat's ID between pages. Resolve only within
    # this owner's project, keeping the original sort key even for a new tip.
    current = {row["id"]: row for row in ordered_sessions}
    for row in ordered_sessions:
        for alias in row.get("_lineage_ids") or ():
            current.setdefault(alias, row)
    rows: list[dict] = []
    seen: set[str] = set()
    last = anchor
    ts_field = "settled_at" if settled == "only" else "last_active"
    for key in prior_order.keys:
        row = current.get(key[1])
        if row is None or row["id"] in seen:
            continue
        # Include earlier pages in the deduplication, even when two formerly
        # separate entries now refer to one logical chat.
        seen.add(row["id"])
        if key >= anchor:
            continue
        if len(rows) == limit:
            return rows, encode_cursor(project_id, {ts_field: last[0], "id": last[1]}, prior_order.snapshot_id, settled=settled)
        rows.append(row)
        last = key
    return rows, None


def _page_window(project_id: str, ordered_sessions: list[dict], cursor: ParsedCursor | None,
                 snapshot_id: str, limit: int, prior_order: _CursorOrder | None,
                 *, settled: SettledMode = "include") -> tuple[list[dict], str | None]:
    eligible = ordered_sessions
    order_key = _order_key_for(settled)
    if cursor is not None:
        anchor = (cursor.last_active, cursor.session_id)
        if prior_order is not None:
            return _retained_page(project_id, ordered_sessions, prior_order, anchor, limit, settled=settled)
        eligible = [s for s in ordered_sessions if order_key(s) < anchor]
    rows = eligible[:limit]
    return rows, encode_cursor(project_id, rows[-1], snapshot_id, settled=settled) if len(eligible) > limit else None


def slice_project_page(
    full_node: dict[str, Any],
    ordered_sessions: list[dict[str, Any]],
    *,
    limit: int,
    cursor: ParsedCursor | None,
    snapshot_id: str,
    pinned_ids: set[str],
    running_ids: set[str],
    hydrate_lanes: bool,
    prior_order: _CursorOrder | None = None,
    settled: SettledMode = "include",
) -> dict[str, Any]:
    """Produce one paged ``ProjectTreeNode`` dict without mutating ``full_node``."""
    selected, next_cursor = _page_window(
        full_node["id"], ordered_sessions, cursor, snapshot_id, limit, prior_order, settled=settled,
    )
    page_rows = [_copy_session_row(s, running_ids) for s in selected]
    has_more = next_cursor is not None
    positions = {row["id"]: i for i, row in enumerate(page_rows) if row.get("id")}
    shelf_rows = (
        _collect_shelf_sessions(ordered_sessions, positions, pinned_ids, running_ids)
        if cursor is None and settled != "only"
        else []
    )

    repos: list[dict[str, Any]] = []
    for repo in full_node.get("repos") or []:
        groups: list[dict[str, Any]] = []
        for group in repo.get("groups") or []:
            group_copy = {
                "id": group["id"],
                "label": group["label"],
                "path": group.get("path"),
                "isMain": bool(group.get("isMain", False)),
                "isKanban": bool(group.get("isKanban", False)),
                "isGit": bool(group.get("isGit", True)),
                "sessions": (
                    [_copy_session_row(s, running_ids) for s in group.get("sessions") or [] if s.get("id") in positions]
                    if hydrate_lanes
                    else []
                ),
                "sessionCount": int(group.get("sessionCount", len(group.get("sessions") or []))),
            }
            if prior_order is not None:
                group_copy["sessions"].sort(key=lambda row: positions[row["id"]])
            groups.append(group_copy)
        repos.append({
            "id": repo["id"],
            "label": repo["label"],
            "path": repo.get("path"),
            "groups": groups,
            "sessionCount": int(repo.get("sessionCount", 0)),
        })

    session_ids: list[str] = []
    seen_ids: set[str] = set()
    for row in (*page_rows, *shelf_rows):
        sid = row.get("id")
        if isinstance(sid, str) and sid and sid not in seen_ids:
            seen_ids.add(sid)
            session_ids.append(sid)

    return {
        "id": full_node["id"],
        "label": full_node["label"],
        "path": full_node.get("path"),
        "color": full_node.get("color"),
        "icon": full_node.get("icon"),
        "isAuto": bool(full_node.get("isAuto", False)),
        "isNoProject": bool(full_node.get("isNoProject", False)),
        **({"folders": full_node["folders"]} if "folders" in full_node else {}),
        "sessionCount": int(full_node.get("sessionCount", 0)),
        "settledCount": int(full_node.get("settledCount", 0)),
        "lastActive": float(full_node.get("lastActive", 0.0)),
        "totalTokens": int(full_node.get("totalTokens", 0)),
        "totalCostUsd": float(full_node.get("totalCostUsd", 0.0)),
        "repos": repos,
        "previewSessions": [] if hydrate_lanes else page_rows,
        "sessionIds": session_ids,
        "hasMore": has_more,
        "nextCursor": next_cursor,
        "shelfSessions": shelf_rows,
    }


def _normalize_id_set(values: Any) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {str(v).strip() for v in values if isinstance(v, str) and v.strip()}


_ProjectRows = dict[str, dict[str, Any]]
_FetchPreviews = Callable[[_ProjectRows], dict[str, dict[str, str]]]


def _hydrate_node_previews(nodes: list[dict[str, Any]], fetch_previews: _FetchPreviews | None) -> None:
    """Only decorate the page, shelf and lane copies made by slice_project_page."""
    if fetch_previews is None:
        return
    rows = []
    for node in nodes:
        rows.extend(node.get("previewSessions", ()))
        rows.extend(node.get("shelfSessions", ()))
        for repo in node.get("repos", ()):
            for group in repo.get("groups", ()):
                rows.extend(group.get("sessions", ()))
    if rows:
        fields = fetch_previews({r["id"]: r for r in rows})
        for row in rows:
            row.update(fields[row["id"]])


def _rank_projects(
    reader: Any, generation: _Generation | None, session_limit: int | None, project_id: str | None,
    *, settled: SettledMode = "include",
) -> _SnapshotData:
    from tui_gateway import server

    started = time.monotonic()
    collected: dict[str, list[dict[str, Any]]] = {}
    fetched_count = [0]
    tree, active_id = server._build_project_tree(
        reader,
        preview_limit=0,
        hydrate=True,
        session_limit=session_limit,
        include_discovered=project_id is None and settled != "only",
        only_project_id=project_id,
        include_pinned=settled != "only",
        include_lane_counts=True,
        include_preview=False,
        collect_sessions=collected,
        fetched_count_out=fetched_count,
        settled=settled,
    )
    entries: dict[str, _ProjectEntry] = {}
    for node in tree["projects"]:
        pid = node["id"]
        ordered = collected.get(pid, [])
        entries[pid] = _ProjectEntry(node, ordered, _project_snapshot_id(pid, node, ordered, settled=settled))

    return _SnapshotData(
        created_at=started,
        generation=generation,
        active_id=active_id,
        session_limit=session_limit,
        truncated=session_limit is not None and fetched_count[0] >= session_limit,
        projects=entries,
        settled=settled,
    )


@contextlib.contextmanager
def _paged_read(
    db: Any, key: tuple[str, str], session_limit: int | None,
    project_id: str | None = None, cursor: ParsedCursor | None = None,
    *, fresh: bool = False, settled: SettledMode = "include",
):
    """Queue only the immutable ranking. Acquire no long reader while waiting.

    Keep the leader's reader open for its own previews. Followers borrow their
    own reader after the shared ranking, so no handle crosses a thread boundary.
    """
    from tui_gateway import server

    if store_home_key(db) != os.path.normcase(key[0]):
        raise ValueError("project store does not belong to the requested profile")
    generation = _generation(key[0])
    hit = (
        _lookup_snapshot(key, project_id, cursor, session_limit, generation, settled=settled)
        if project_id and not fresh
        else None
    )
    with contextlib.ExitStack() as stack:
        reader = None

        def build():
            nonlocal reader
            reader = stack.enter_context(open_long_read(db))
            return _rank_projects(reader, generation, session_limit, project_id, settled=settled)

        # An unreadable token disables reuse, but still goes through the build cap.
        flight = ("paged", key, project_id, session_limit, generation or object(), settled)
        snapshot = hit or server._coalesced_tree_build(flight, build)
        if cursor is not None and hit is None:
            snapshot = _retain_cursor_order(key, snapshot, cursor)
        if reader is None:
            reader = stack.enter_context(open_long_read(db))
        yield snapshot, reader
    if hit is None:
        _store_snapshot(key, snapshot, is_tree=project_id is None)


def build_paged_tree(
    snapshot: _SnapshotData,
    *,
    profile_name: str,
    per_project_limit: int,
    pinned_ids: Any = None,
    running_ids: set[str] | None = None,
    fetch_previews: _FetchPreviews | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Project caller-specific pages from the shared, fully hydrated lanes."""
    limit = clamp_page_size(per_project_limit)
    pinned_set = _normalize_id_set(pinned_ids)
    running_set = set(running_ids or ())
    paged_projects: list[dict[str, Any]] = []
    scoped_ids: list[str] = []
    seen_scoped: set[str] = set()
    for entry in snapshot.projects.values():
        sliced = slice_project_page(
            entry.full_node,
            entry.ordered_sessions,
            limit=limit,
            cursor=None,
            snapshot_id=entry.snapshot_id,
            pinned_ids=pinned_set,
            running_ids=running_set,
            hydrate_lanes=False,
            settled=snapshot.settled,
        )
        # When the global projects.tree scan hit session_limit, a project with <=limit rows
        # inside that window may still have older chats past the global cap. Omit hasMore so
        # Desktop leaves the project unhydrated and falls through to projects.project_sessions
        # (which queries the wider 5000-row window) on expand instead of locking hasMore=False.
        if snapshot.truncated and not sliced["hasMore"]:
            sliced["hasMore"] = None
            sliced["nextCursor"] = None
        paged_projects.append(sliced)
        for sid in sliced["sessionIds"]:
            if sid not in seen_scoped:
                seen_scoped.add(sid)
                scoped_ids.append(sid)

    _hydrate_node_previews(paged_projects, fetch_previews)
    stamp_profile(paged_projects, profile_name)
    return {"projects": paged_projects, "scoped_session_ids": scoped_ids}, snapshot.active_id


def build_paged_project_sessions(
    entry: _ProjectEntry,
    *,
    profile_name: str,
    limit: int | None,
    cursor: ParsedCursor | None,
    pinned_ids: Any = None,
    running_ids: set[str] | None = None,
    fetch_previews: _FetchPreviews | None = None,
    settled: SettledMode = "include",
) -> dict[str, Any]:
    """Materialize just the requested lanes, keeping the cached rows untouched."""
    sliced = slice_project_page(
        entry.full_node,
        entry.ordered_sessions,
        limit=clamp_page_size(limit),
        cursor=cursor,
        snapshot_id=entry.snapshot_id,
        pinned_ids=_normalize_id_set(pinned_ids),
        running_ids=set(running_ids or ()),
        hydrate_lanes=True,
        prior_order=entry.retained(cursor, time.monotonic()) if cursor else None,
        settled=settled,
    )
    _hydrate_node_previews([sliced], fetch_previews)
    stamp_profile([sliced], profile_name)
    return sliced


def running_session_ids_for_home(profile_home: str, db: Any = None) -> set[str]:
    """Read-only snapshot of live running session keys owned by ``profile_home``
    (in-process legacy ``_sessions`` plus active canonical ``session_turn_leases``)."""
    from tui_gateway import server

    target = os.path.realpath(profile_home) if profile_home else ""
    default_home = os.path.realpath(str(server._hermes_home)) if server._hermes_home else ""
    running: set[str] = set()
    with server._sessions_lock:
        records = list(server._sessions.values())
    for rec in records:
        if not isinstance(rec, dict) or rec.get("_finalized") or not rec.get("running"):
            continue
        raw_home = rec.get("profile_home")
        rec_home = os.path.realpath(str(raw_home)) if raw_home else default_home
        if target and rec_home and rec_home != target:
            continue
        for key_name in ("session_key", "lineage_root_id"):
            val = rec.get(key_name)
            if isinstance(val, str) and val.strip():
                running.add(val.strip())
    if db is not None:
        persistence_for = getattr(server, "_persistence_for", None)
        if persistence_for is not None:
            with contextlib.suppress(Exception):
                with persistence_for(db) as persistence:
                    for sid in persistence.coordination.list_active_turn_lease_ids():
                        if sid:
                            running.add(str(sid))
    return running


class PreviewSelectionChanged(RuntimeError):
    """The visible IDs or their branch boundaries changed after ranking."""


def project_preview_fields(store: Any, selected: _ProjectRows) -> dict[str, dict[str, str]]:
    """Read the tip's preview and the branch root's first new turn for one owner."""
    ordinary = [SessionId(sid) for sid, row in selected.items() if not row.get("_branched_from")]
    branches = [{"id": sid, "_lineage_root_id": row.get("_lineage_root_id")}
                for sid, row in selected.items() if row.get("_branched_from")]
    plain = store.sessions.previews_for(ordinary) if ordinary else {}
    fields = {str(sid): {"preview": text} for sid, text in plain.items()}
    if branches:
        # A branch may already have rotated. Reading the tip alone loses the
        # fork boundary, and a copied parent prompt can then become its label.
        for _ in range(2):
            with store.messages.read_snapshot() as consistent:
                projected = store.sessions.hydrate_listing(branches, compact_rows=True)
                if consistent():
                    break
        else:
            raise PreviewSelectionChanged("Branch changed while reading project previews. Retry the listing.")
        for row in projected:
            ranked = selected.get(row["id"])
            if (not ranked or not ranked.get("_branched_from")
                    or row.get("_lineage_root_id") != ranked.get("_lineage_root_id")
                    or row.get("_branched_from") != ranked.get("_branched_from")
                    or row.get("fork_after_row_id") != ranked.get("fork_after_row_id")):
                raise PreviewSelectionChanged("Branch changed while reading project previews. Retry the listing.")
            fields[row["id"]] = {k: row[k] for k in ("preview", "first_branch_message") if k in row}
    if fields.keys() != selected.keys():
        raise PreviewSelectionChanged("Session changed while reading project previews. Retry the listing.")
    return fields


def _fetch_previews_for_db(server_mod: Any, db: Any, selected: _ProjectRows) -> dict[str, dict[str, str]]:
    with server_mod._persistence_for(db) as persistence:
        return project_preview_fields(persistence, selected)


def _render_page(db, key, session_limit, render, project_id=None, cursor=None, *, settled: SettledMode = "include"):
    try:
        with _paged_read(db, key, session_limit, project_id, cursor, settled=settled) as page:
            return render(*page)
    except PreviewSelectionChanged:
        # Drop the first reader before reranking. A repeated conflict goes
        # to the RPC caller instead of looping under sustained writes.
        with _paged_read(db, key, session_limit, project_id, cursor, fresh=True, settled=settled) as page:
            return render(*page)


def handle_projects_tree_paged(rid: Any, params: dict[str, Any], db: Any) -> dict[str, Any]:
    """Handle opt-in paged ``projects.tree`` inside an already-bound ``_profile_db`` scope."""
    from tui_gateway import server

    try:
        settled = normalize_settled_mode(params.get("settled"))
    except ValueError as exc:
        return server._err(rid, 5063, str(exc))
    profile_name = server._response_profile_name(params.get("profile"))
    profile_home = str(get_hermes_home())
    key = _profile_key(profile_home, profile_name)
    page_size = int(params["per_project_limit"])
    raw_session_limit = params.get("session_limit")
    session_limit = int(raw_session_limit) if raw_session_limit is not None else None

    def render(snapshot, reader):
        return build_paged_tree(
            snapshot,
            profile_name=profile_name,
            per_project_limit=page_size,
            pinned_ids=params.get("pinned_ids"),
            running_ids=running_session_ids_for_home(profile_home, db=reader),
            fetch_previews=lambda rows: _fetch_previews_for_db(server, reader, rows),
        )

    tree, active_id = _render_page(db, key, session_limit, render, settled=settled)
    return server._ok(rid, {"projects": tree["projects"], "active_id": active_id,
                            "scoped_session_ids": tree["scoped_session_ids"]})


def handle_project_sessions_paged(
    rid: Any, params: dict[str, Any], db: Any, project_id: str,
) -> dict[str, Any]:
    """Handle opt-in cursor-paged ``projects.project_sessions`` inside ``_profile_db`` scope."""
    from tui_gateway import server

    try:
        settled = normalize_settled_mode(params.get("settled"))
    except ValueError as exc:
        return server._err(rid, 5063, str(exc))
    profile_name = server._response_profile_name(params.get("profile"))
    profile_home = str(get_hermes_home())
    key = _profile_key(profile_home, profile_name)
    raw_session_limit = params.get("session_limit")
    session_limit = int(raw_session_limit) if raw_session_limit is not None else None
    raw_cursor = params.get("cursor")
    try:
        cursor = decode_cursor(raw_cursor, project_id, expected_settled=settled) if raw_cursor is not None else None
    except InvalidCursorError as exc:
        return server._err(rid, 5063, str(exc))

    def render(snapshot, reader):
        entry = snapshot.projects.get(project_id)
        if entry is None:
            return None
        return build_paged_project_sessions(
            entry,
            profile_name=profile_name,
            limit=params.get("limit"),
            cursor=cursor,
            pinned_ids=params.get("pinned_ids"),
            running_ids=running_session_ids_for_home(profile_home, db=reader),
            fetch_previews=lambda rows: _fetch_previews_for_db(server, reader, rows),
            settled=settled,
        )

    node = _render_page(db, key, session_limit, render, project_id, cursor, settled=settled)
    return server._ok(rid, {"project": node})
