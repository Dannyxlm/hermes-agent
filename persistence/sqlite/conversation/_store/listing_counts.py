"""Paired listing totals without rescanning the same visibility scope."""
import os
from .sessions import _session_filter_where, _where_sql, _own_profile_name
from .local import exclude_superseded_segments


def _normalize_workspace_cwd(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    norm = os.path.normpath(text)
    return norm.rstrip("/\\") or norm


def listing_counts(
    db, *, include_archived=False, archived_only=False, exclude_threads=False,
    settled="include", **scope,
):
    total, archived, _settled_count, _by_ws = listing_counts_with_settled(
        db, include_archived=include_archived, archived_only=archived_only,
        exclude_threads=exclude_threads, settled=settled, include_workspaces=False, **scope,
    )
    return total, archived


def listing_counts_with_settled(
    db, *, include_archived=False, archived_only=False, exclude_threads=False,
    settled="include", include_workspaces=True, **scope,
):
    """Return ``(total, archived_count, settled_count, settled_counts_by_workspace)``."""
    if settled not in ("include", "exclude", "only"):
        raise ValueError(f"Invalid settled filter: {settled!r}")
    where, params = _session_filter_where(
        include_archived=True, archived_only=False, settled="include",
        thread_profile=(_own_profile_name(db) or "default") if exclude_threads else None, **scope,
    )
    if scope.get('exclude_children'):
        exclude_superseded_segments(db, where, params)
    # Ordinary pages hide bot-mode rows. Archived-only is also a recovery
    # surface and intentionally counts hidden archives, just like listing_rows.
    row = db._read_one(
        'SELECT COUNT(CASE WHEN s.hidden = 0 THEN 1 END), '
        'COUNT(CASE WHEN s.archived = 0 AND s.hidden = 0 THEN 1 END), '
        'COUNT(CASE WHEN s.archived = 0 AND s.hidden = 0 AND s.settled = 0 THEN 1 END), '
        'COUNT(CASE WHEN s.archived = 0 AND s.hidden = 0 AND s.settled = 1 THEN 1 END), '
        'COUNT(CASE WHEN s.archived = 1 THEN 1 END) '
        f'FROM sessions s{_where_sql(where, " ")}', params)
    all_non_hidden, visible, active, settled_count, archived = row
    if archived_only:
        total = archived
    elif settled == "only":
        total = settled_count
    elif include_archived:
        total = (all_non_hidden - settled_count) if settled == "exclude" else all_non_hidden
    else:
        total = active if settled == "exclude" else visible

    by_workspace: dict[str, int] = {}
    if include_workspaces and settled_count > 0:
        ws_where, ws_params = _session_filter_where(
            include_archived=False, archived_only=False, settled="only",
            thread_profile=(_own_profile_name(db) or "default") if exclude_threads else None, **scope,
        )
        ws_where.append("s.hidden = 0")
        if scope.get('exclude_children'):
            exclude_superseded_segments(db, ws_where, ws_params)
        ws_rows = db._read_all(
            'SELECT COALESCE(NULLIF(TRIM(s.cwd), \'\'), \'\') AS ws, COUNT(*) '
            f'FROM sessions s{_where_sql(ws_where, " ")} GROUP BY ws',
            ws_params,
        )
        for raw_cwd, count in ws_rows:
            key = _normalize_workspace_cwd(raw_cwd)
            if key:
                by_workspace[key] = by_workspace.get(key, 0) + int(count or 0)

    return total, archived, int(settled_count or 0), by_workspace
