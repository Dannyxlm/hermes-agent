"""Per-profile change-notice attribution and monotonic sequencing (S5).

Keeps ``tui_gateway/change_watcher.py``'s ``sessions.changed`` and ``projects.changed`` payloads
profile- and chat-scoped; the only DB writes it relies on are the revision triggers' change journal:

- Idle watch ticks stay O(profiles) stat-only (handled by ``change_watcher._db_content_sig``).
- Heartbeat-only writes hit ``session_projection_revision()`` and never reach this module.
- Only when a profile's session projection actually moves (and outside the broadcast floor) do we
  read its compact projection fingerprints through a read-only store handle
  (``SessionMaintenance.session_change_window``), diff against the last-broadcast snapshot for that
  profile, and assign a monotonic per-profile ``seq``.
- A store over 10,000 rows diffs its most recently active rows, and names writes to older rows from the
  trigger-written change journal (the rows each revision bump touched since the last broadcast).
- Unreadable/foreign DBs, file swaps/restores, bulk changes (> 64 rows), a journal that does not cover the
  revision span (pruned, or a revision trigger missing on either side), crossing the 10,000-row window, and compression-lineage rotations fall back to ``full_refresh=True``.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Collection, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.sqlite_safe_read import UntrackableConnectionError, connect_tracked
from persistence.core.errors import PersistenceError
from persistence.housekeeping.maintenance import (
    SESSIONS_LIST_REVISION_KEY,
    SESSIONS_LIST_REVISION_TRIGGERS,
    SESSIONS_STRUCTURE_REVISION_KEY,
    SESSIONS_STRUCTURE_REVISION_TRIGGERS,
    SessionChangeWindow,
    SessionFingerprint,
)
from sqlite_support import read_only_db_uri

MAX_TRACKED_ROWS = 10_000
MAX_DELTA_SESSION_IDS = 64

_PLACEMENT_FIELDS = frozenset({
    "archived", "cwd", "git_branch", "git_repo_root", "hidden", "parent_session_id", "project_id", "settled", "source",
})
_MTIME_FALLBACK_TAG = "mtime-fallback"
# Sources always excluded from project trees (_PROJECT_TREE_EXCLUDED_SOURCES).
_ALWAYS_EXCLUDED_TREE_WORKER_SOURCES = frozenset({"kanban", "oneshot"})
# Sources excluded from project trees only when they are delegated children
# (parent_session_id set and not a user-facing /branch child; see include_children=False).
_DELEGATE_CHILD_WORKER_SOURCES = frozenset({"subagent", "tool"})


def _is_tree_excluded_worker(fp: SessionFingerprint) -> bool:
    if fp.source in _ALWAYS_EXCLUDED_TREE_WORKER_SOURCES:
        return True
    return fp.source in _DELEGATE_CHILD_WORKER_SOURCES and bool(fp.parent_session_id) and not fp.is_branch
@dataclass(slots=True)
class ProfileSessionSig:
    """Per-profile signature stored in ``_change_sigs['sessions.changed']``.

    ``fingerprints`` is excluded from equality so ``_sessions_sig()`` stays O(1) revision-only
    and never scans the table; fingerprints are populated on seed and on actual broadcasts only.
    """

    db_path: Path | None
    db_identity: tuple[int, int] | None
    sig: Any
    fingerprints: Mapping[str, SessionFingerprint] | None = field(default=None, compare=False)
    # Read in the same snapshot as ``fingerprints``: the list revision they reflect (None when the store keeps
    # no change journal) and whether they are only the recent window of a larger store.
    revision: int | None = field(default=None, compare=False)
    truncated: bool = field(default=False, compare=False)
    # The store's schema cookie read before that snapshot. It moves when a revision trigger is dropped or
    # reinstalled and when a backup is restored in place: the journal cannot vouch for writes across either.
    schema_cookie: int | None = field(default=None, compare=False)

    def inherit_baseline(self, prev: ProfileSessionSig) -> None:
        self.fingerprints, self.revision, self.truncated = prev.fingerprints, prev.revision, prev.truncated
        self.schema_cookie = prev.schema_cookie


def read_session_fingerprints(
    db_path: Path | None,
    *,
    busy_timeout_s: float = 0.05,
    max_rows: int = MAX_TRACKED_ROWS,
) -> Mapping[str, SessionFingerprint] | None:
    """Fingerprints of the ``max_rows`` most recently active rows of ``db_path``'s ``sessions`` table.

    Returns ``{}`` when no DB file exists yet, or ``None`` when the DB is unreadable, lacks an
    ``id`` column, or is a legacy store too large to window (all of which fall back to
    ``full_refresh=True``).
    """
    window = _read_session_window(db_path, (), busy_timeout_s=busy_timeout_s, max_rows=max_rows)
    return None if window is None else window.rows


def seed_session_baseline(sig: ProfileSessionSig) -> None:
    """Populate ``sig``'s fingerprints, revision and overflow state from one snapshot (watcher seed)."""
    sig.schema_cookie = read_store_revisions(sig.db_path)[2]
    window = None if sig.sig is None else _read_session_window(sig.db_path, ())
    sig.fingerprints = {} if sig.sig is None else None if window is None else window.rows
    sig.revision = None if window is None else window.revision
    sig.truncated = window is not None and window.overflow


def _read_session_window(
    db_path: Path | None,
    tracked_ids: Collection[str],
    since_revision: int | None = None,
    *,
    busy_timeout_s: float = 0.05,
    max_rows: int = MAX_TRACKED_ROWS,
    baseline: Mapping[str, SessionFingerprint] | None = None,
) -> SessionChangeWindow | None:
    if db_path is None or not db_path.is_file():
        return SessionChangeWindow({}, {}, False)
    from persistence_assembly import open_persistence_reader

    try:
        # A failed watch read is this module's own fallback, never the process's store diagnostic.
        with open_persistence_reader(db_path, patience_s=busy_timeout_s, record_init_error=False) as store:
            return store.maintenance.session_change_window(
                max_rows=max_rows, named_ids=tracked_ids, since_revision=since_revision,
                max_outside=MAX_DELTA_SESSION_IDS, busy_timeout_s=busy_timeout_s, baseline=baseline,
            )
    # ConfigBackendUnavailable is a SystemExit: the reader loads the profile's config, and a backend that
    # cannot serve it must read as unknown here, not end the shared watcher thread.
    except (PersistenceError, UntrackableConnectionError, OSError, ValueError, ConfigBackendUnavailable):  # unreadable, locked, foreign or unknown-provider store, or no config backend
        return None


def _is_mtime_fallback(sig: Any) -> bool:
    return isinstance(sig, tuple) and len(sig) >= 1 and sig[0] == _MTIME_FALLBACK_TAG


def _requires_full_refresh(before: ProfileSessionSig | None, after: ProfileSessionSig | None) -> bool:
    if before is None or after is None:
        return True
    if _is_mtime_fallback(after.sig) or after.sig is None:
        return True
    # File swap (different inode after a previously existing DB) or SQLite backup() cookie change.
    if before.db_identity is not None and after.db_identity != before.db_identity:
        return True
    if None not in (before.schema_cookie, after.schema_cookie) and before.schema_cookie != after.schema_cookie:
        return True
    return before.fingerprints is None


def _has_lineage_transition(
    changed_ids: list[str],
    before_fps: Mapping[str, SessionFingerprint],
    after_fps: Mapping[str, SessionFingerprint],
) -> bool:
    for sid in changed_ids:
        after_fp = after_fps[sid]
        before_fp = before_fps.get(sid)
        if after_fp.end_reason == "compression" and (before_fp is None or before_fp.end_reason != "compression"):
            return True
        if before_fp is None and after_fp.parent_session_id and not _is_tree_excluded_worker(after_fp):
            return True
    return False


def _affects_project_tree(
    sid: str,
    before_fps: Mapping[str, SessionFingerprint],
    current: Mapping[str, SessionFingerprint],
) -> bool:
    after_fp = current[sid]
    before_fp = before_fps.get(sid)
    if _is_tree_excluded_worker(after_fp) and (before_fp is None or _is_tree_excluded_worker(before_fp)):
        return False
    return before_fp is None or before_fp.placement != after_fp.placement
class ChangeNoticeLog:
    """Thread-safe per-profile monotonic sequence counters.

    Watermarks are retained for the lifetime of the current replay epoch so a
    returning profile never resets back to ``seq=1`` while connected clients
    still hold a higher watermark for the same epoch.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions_seq: dict[str, int] = {}
        self._projects_seq: dict[str, int] = {}

    def _bump_counter(self, table: dict[str, int], key: str) -> int:
        seq = table.get(key, 0) + 1
        table[key] = seq
        return seq

    def next_sessions_seq(self, profile: str) -> int:
        with self._lock:
            return self._bump_counter(self._sessions_seq, profile)

    def next_projects_seq(self, profile: str) -> int:
        with self._lock:
            return self._bump_counter(self._projects_seq, profile)

    def reset(self) -> None:
        with self._lock:
            self._sessions_seq.clear()
            self._projects_seq.clear()


def read_store_revisions_from_conn(
    conn: sqlite3.Connection,
) -> tuple[int | None, int | None, int | None]:
    """Read ``(list_revision, structure_revision, store_schema_cookie)`` from an open RO connection.

    Returns ``None`` for any revision whose 3 triggers are not all installed, and ``(None, None, None)``
    when ``state_meta`` does not exist. Caller should hold an active read transaction if snapshot
    consistency with another read is required; otherwise this function opens a short ``BEGIN`` snapshot.
    """
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='state_meta'"
        ).fetchone() is None:
            return None, None, None
        cookie_row = conn.execute("PRAGMA main.schema_version").fetchone()
        cookie = int(cookie_row[0]) if cookie_row is not None else None
        list_row = conn.execute(
            "SELECT COALESCE((SELECT value FROM state_meta WHERE key=?), '0') "
            "WHERE (SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' AND tbl_name='sessions' "
            "AND name IN (?, ?, ?)) = ?",
            (SESSIONS_LIST_REVISION_KEY, *SESSIONS_LIST_REVISION_TRIGGERS, len(SESSIONS_LIST_REVISION_TRIGGERS)),
        ).fetchone()
        struct_row = conn.execute(
            "SELECT COALESCE((SELECT value FROM state_meta WHERE key=?), '0') "
            "WHERE (SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' AND tbl_name='sessions' "
            "AND name IN (?, ?, ?)) = ?",
            (
                SESSIONS_STRUCTURE_REVISION_KEY,
                *SESSIONS_STRUCTURE_REVISION_TRIGGERS,
                len(SESSIONS_STRUCTURE_REVISION_TRIGGERS),
            ),
        ).fetchone()
        list_rev = int(list_row[0]) if list_row is not None else None
        struct_rev = int(struct_row[0]) if struct_row is not None else None
        return list_rev, struct_rev, cookie
    except (sqlite3.Error, TypeError, ValueError):
        return None, None, None
    finally:
        if own_snapshot and conn.in_transaction:
            conn.rollback()


def read_store_revisions(
    db_path: Path | None,
    *,
    busy_timeout_s: float = 0.05,
) -> tuple[int | None, int | None, int | None]:
    """Read ``(list_revision, structure_revision, store_schema_cookie)`` read-only from ``db_path``."""
    if db_path is None or not db_path.is_file():
        return None, None, None
    try:
        uri = read_only_db_uri(db_path)
        with closing(connect_tracked(uri, uri=True, timeout=busy_timeout_s, tracking_path=db_path)) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute(f"PRAGMA busy_timeout = {max(1, int(busy_timeout_s * 1000))}")
            return read_store_revisions_from_conn(conn)
    except (sqlite3.Error, OSError, UntrackableConnectionError):
        return None, None, None


def _attach_revisions(
    entry: dict[str, Any],
    revisions: tuple[int | None, int | None, int | None],
) -> dict[str, Any]:
    list_rev, struct_rev, cookie = revisions
    if list_rev is not None:
        entry["list_revision"] = list_rev
    if struct_rev is not None:
        entry["structure_revision"] = struct_rev
    if cookie is not None:
        entry["store_schema_cookie"] = cookie
    return entry


def diff_profile_sessions(
    profile: str,
    before: ProfileSessionSig | None,
    after: ProfileSessionSig | None,
    log: ChangeNoticeLog,
) -> dict[str, Any] | None:
    """Compute one ``ProfileSessionsChangePayload`` dict for a moved profile and update ``after``'s baseline.

    Profiles over ``MAX_TRACKED_ROWS`` diff their most recently active rows plus every row the change
    journal names since the baseline's revision; when the journal cannot cover that span, the store
    crosses the window size, or too many rows left the window, this falls back to a full refresh.
    """
    before_fps = before.fingerprints if before is not None else None
    if after is not None:
        after.schema_cookie = read_store_revisions(after.db_path)[2]
    # Fingerprints of another file, or of a store restored in place, say nothing about this one.
    same_store = not _requires_full_refresh(before, after)
    journal_vouches = (
        same_store and before is not None and after is not None
        and before.schema_cookie is not None and after.schema_cookie is not None
    )
    window = (
        _read_session_window(
            after.db_path, before_fps or (), before.revision if before is not None else None,
            baseline=before_fps if journal_vouches else None)
        if after is not None else None
    )
    if after is not None:
        after.fingerprints = None if window is None else window.rows
        after.revision = None if window is None else window.revision
        after.truncated = window is not None and window.overflow
    # Read after the window: clients use these as a floor, so they must never be older than a row the notice names.
    revisions = read_store_revisions(after.db_path) if after is not None else (None, None, None)

    full_refresh = {"profile": profile, "full_refresh": True, "tree_changed": True}
    if (
        not same_store
        or window is None
        or window.outside is None
        or before is None
        or after is None
        # A window only sees what the journal names, so both sides need a trigger-kept revision and the
        # same schema; a span with a missing trigger cannot vouch for writes to older rows.
        or (window.overflow and (window.touched is None or not journal_vouches))
        or window.overflow != before.truncated  # crossing the window size: the old baseline cannot vouch for it
    ):
        return _attach_revisions({**full_refresh, "seq": log.next_sessions_seq(profile)}, revisions)

    assert before_fps is not None
    current = {**window.outside, **window.rows}
    changed_ids = sorted(sid for sid, fp in current.items() if before_fps.get(sid) != fp)
    deleted_ids = sorted({sid for sid in (*before_fps, *(window.touched or ())) if sid not in current})

    if not changed_ids and not deleted_ids:
        # Revision moved and reverted within the floor window; nothing visible differs.
        return None

    if (
        len(changed_ids) + len(deleted_ids) > MAX_DELTA_SESSION_IDS
        or _has_lineage_transition(changed_ids, before_fps, current)
    ):
        return _attach_revisions({**full_refresh, "seq": log.next_sessions_seq(profile)}, revisions)

    tree_changed = any(
        (fp := before_fps.get(sid)) is None or not _is_tree_excluded_worker(fp)
        for sid in deleted_ids
    ) or any(_affects_project_tree(sid, before_fps, current) for sid in changed_ids)
    entry: dict[str, Any] = {
        "profile": profile,
        "seq": log.next_sessions_seq(profile),
        "full_refresh": False,
        "tree_changed": tree_changed,
    }
    if changed_ids:
        entry["session_ids"] = changed_ids
    if deleted_ids:
        entry["deleted_ids"] = deleted_ids
    return _attach_revisions(entry, revisions)
