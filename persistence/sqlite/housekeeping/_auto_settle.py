"""Opt-in inactivity auto-settle and settled-to-archived aging passes for ``SessionMaintenance``.

Both sweeps run inside the existing ``session_retention.run_auto_archive`` cadence (no separate
timer or daemon), are bounded per pass (default 50 lineages), and re-verify every guard
(archived, settled, pinned, hidden, canonical Bot Chat, internal sources, ``unsettled_at``,
armed ``settle_after_run``, active admissions/workers/turn leases, and open human asks) inside
the write transaction before mutating a lineage.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE
from persistence.core.errors import AuthorityRefusal
from persistence.core.identity import SessionId

from .._state.errors import SessionCompressionInProgressError, SessionTurnLeaseLostError
from ..authority._runtime_guards import require_idle
from ..authority._settle import (
    _has_open_sidecar_human_ask,
    _idle_check_ids,
    _is_canonical_bot_chat_rows,
    _lineage_ids_on_conn,
)
from ..conversation._store.launch_waits import open_wait_root_on_conn
from ..conversation._store.sql_common import _not_pinned_sql, _sql_session_last_active

__all__ = [
    "AUTO_SETTLE_BATCH_CAP",
    "AUTO_SETTLE_EXCLUDED_SOURCES",
    "auto_archive_settled_sessions",
    "auto_settle_inactive_sessions",
]

AUTO_SETTLE_BATCH_CAP = 50
AUTO_SETTLE_EXCLUDED_SOURCES: tuple[str, ...] = ("cron", "kanban", "tool", "oneshot", "subagent")
_DAY_S = 86400.0
_LAST_ACTIVE_SQL = _sql_session_last_active("s")

OpenAskProbe = Callable[[Sequence[str]], bool]


def _parse_positive_days(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _norm_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    expanded = os.path.expanduser(raw.strip())
    normed = os.path.normcase(os.path.normpath(expanded)).replace("\\", "/")
    return normed.rstrip("/") or "/"


def _looks_like_path(key: str) -> bool:
    return "/" in key or "\\" in key or key.startswith("~")


def _parse_project_overrides(
    by_project: Optional[Mapping[str, Any]],
) -> tuple[dict[str, Optional[float]], list[tuple[str, Optional[float]]]]:
    if not isinstance(by_project, Mapping):
        return {}, []
    exact: dict[str, Optional[float]] = {}
    path_rules: list[tuple[str, Optional[float]]] = []
    for raw_key, raw_val in by_project.items():
        key = str(raw_key).strip()
        if not key:
            continue
        days = _parse_positive_days(raw_val)
        exact[key] = days
        if _looks_like_path(key):
            norm = _norm_path(key)
            if norm:
                path_rules.append((norm, days))
    path_rules.sort(key=lambda item: len(item[0]), reverse=True)
    return exact, path_rules


def _min_configured_days(
    default_days: Optional[float],
    by_project: Optional[Mapping[str, Any]],
) -> Optional[float]:
    values: list[float] = []
    parsed_default = _parse_positive_days(default_days)
    if parsed_default is not None:
        values.append(parsed_default)
    if isinstance(by_project, Mapping):
        for raw in by_project.values():
            parsed = _parse_positive_days(raw)
            if parsed is not None:
                values.append(parsed)
    return min(values) if values else None


def _path_matches(candidate: str, prefix: str) -> bool:
    if not candidate or not prefix:
        return False
    if candidate == prefix:
        return True
    if prefix == "/":
        return candidate.startswith("/")
    return candidate.startswith(prefix + "/")


def _resolve_session_settle_days(
    row: Mapping[str, Any],
    default_days: Optional[float],
    exact_rules: Mapping[str, Optional[float]],
    path_rules: Sequence[tuple[str, Optional[float]]],
) -> Optional[float]:
    project_id = str(row["project_id"] or "").strip()
    if project_id and project_id in exact_rules:
        return exact_rules[project_id]
    paths = [p for p in (_norm_path(row["cwd"]), _norm_path(row["git_repo_root"])) if p]
    if paths and path_rules:
        for prefix, days in path_rules:
            if any(_path_matches(path, prefix) for path in paths):
                return days
    return default_days


def _is_internal_model_config(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        parsed = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    return bool(parsed.get("_delegate_from") or parsed.get("cron_inbox"))


def _lineage_last_active_on_conn(conn, lineage: Sequence[str]) -> Optional[float]:
    placeholders = ",".join("?" for _ in lineage)
    row = conn.execute(
        f"SELECT MAX({_LAST_ACTIVE_SQL}) FROM sessions s WHERE s.id IN ({placeholders})",
        list(lineage),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


def _is_idle_and_ask_free(holder, conn, check_ids: list[str], has_open_ask: Optional[OpenAskProbe]) -> bool:
    if _has_open_sidecar_human_ask(check_ids):
        return False
    if has_open_ask is not None and has_open_ask(check_ids):
        return False
    try:
        require_idle(holder, conn, check_ids)
    except (AuthorityRefusal, SessionTurnLeaseLostError, SessionCompressionInProgressError):
        return False
    return open_wait_root_on_conn(conn, check_ids) is None  # a chat still owed a background result is not idle


def _lineage_eligible_for_auto_settle(conn, lineage: list[str], cutoff: float) -> bool:
    placeholders = ",".join("?" for _ in lineage)
    rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({placeholders})", lineage).fetchall()
    if not rows or _is_canonical_bot_chat_rows(rows):
        return False
    for row in rows:
        if row["archived"] or row["settled"] or row["pinned"] or row["hidden"]:
            return False
        if row["settle_after_run"] is not None:
            return False
        if (row["source"] or "") in AUTO_SETTLE_EXCLUDED_SOURCES or _is_internal_model_config(row["model_config"]):
            return False
        if row["unsettled_at"] is not None and float(row["unsettled_at"]) >= cutoff:
            return False
    last_active = _lineage_last_active_on_conn(conn, lineage)
    return last_active is not None and last_active < cutoff


def _scan_auto_settle_candidates(
    holder,
    *,
    now: float,
    default_days: Optional[float],
    exact_rules: Mapping[str, Optional[float]],
    path_rules: Sequence[tuple[str, Optional[float]]],
    broad_cutoff: float,
) -> list[tuple[str, float]]:
    excluded_ph = ",".join("?" for _ in AUTO_SETTLE_EXCLUDED_SOURCES)
    rows = holder._read_all(
        f"""
        SELECT s.id, s.project_id, s.cwd, s.git_repo_root, s.model_config, s.unsettled_at,
               {_LAST_ACTIVE_SQL} AS last_active
        FROM sessions s
        WHERE s.archived = 0
          AND s.settled = 0
          AND COALESCE(s.pinned, 0) = 0
          AND COALESCE(s.hidden, 0) = 0
          AND s.settle_after_run IS NULL
          AND COALESCE(s.end_reason, '') <> 'compression'
          AND COALESCE(s.title, '') <> ?
          AND s.source NOT IN ({excluded_ph})
          AND {_not_pinned_sql('s')}
          AND {_LAST_ACTIVE_SQL} < ?
        ORDER BY last_active ASC, s.started_at ASC
        """,
        (CANONICAL_BOT_CHAT_TITLE, *AUTO_SETTLE_EXCLUDED_SOURCES, broad_cutoff),
    )
    candidates: list[tuple[str, float]] = []
    for row in rows:
        if _is_internal_model_config(row["model_config"]):
            continue
        days = _resolve_session_settle_days(row, default_days, exact_rules, path_rules)
        if days is None:
            continue
        cutoff = now - days * _DAY_S
        last_active = row["last_active"]
        if last_active is None or float(last_active) >= cutoff:
            continue
        if row["unsettled_at"] is not None and float(row["unsettled_at"]) >= cutoff:
            continue
        candidates.append((str(row["id"]), cutoff))
    return candidates


def auto_settle_inactive_sessions(
    holder,
    *,
    default_days: Optional[float] = None,
    by_project: Optional[Mapping[str, Any]] = None,
    limit: int = AUTO_SETTLE_BATCH_CAP,
    now: Optional[float] = None,
    has_open_ask: Optional[OpenAskProbe] = None,
) -> tuple[SessionId, ...]:
    """Settle up to *limit* eligible inactive user lineages under global/per-project day windows."""
    if limit <= 0:
        return ()
    min_days = _min_configured_days(default_days, by_project)
    if min_days is None:
        return ()

    ts = time.time() if now is None else float(now)
    parsed_default = _parse_positive_days(default_days)
    exact_rules, path_rules = _parse_project_overrides(by_project)
    candidates = _scan_auto_settle_candidates(
        holder,
        now=ts,
        default_days=parsed_default,
        exact_rules=exact_rules,
        path_rules=path_rules,
        broad_cutoff=ts - min_days * _DAY_S,
    )
    if not candidates:
        return ()

    def _apply(conn) -> list[str]:
        settled: list[str] = []
        visited: set[str] = set()
        for sid, cutoff in candidates:
            if len(settled) >= limit:
                break
            if sid in visited:
                continue
            lineage = _lineage_ids_on_conn(conn, sid)
            visited.update(lineage)
            if not _lineage_eligible_for_auto_settle(conn, lineage, cutoff):
                continue
            check_ids = _idle_check_ids(conn, sid, lineage)
            if not _is_idle_and_ask_free(holder, conn, check_ids, has_open_ask):
                continue
            placeholders = ",".join("?" for _ in lineage)
            conn.execute(
                f"UPDATE sessions "
                f"SET settled = 1, settled_at = ?, settle_after_run = NULL, "
                f"    runtime_revision = runtime_revision + 1 "
                f"WHERE id IN ({placeholders}) AND archived = 0 AND settled = 0",
                (ts, *lineage),
            )
            settled.append(sid)
        return settled

    return tuple(SessionId(sid) for sid in holder._execute_write(_apply))


def _lineage_eligible_for_settled_archive(conn, sid: str, lineage: list[str], cutoff: float) -> bool:
    placeholders = ",".join("?" for _ in lineage)
    rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({placeholders})", lineage).fetchall()
    if not rows or _is_canonical_bot_chat_rows(rows):
        return False
    tip = next((r for r in rows if r["id"] == sid), None)
    if tip is None or not tip["settled"] or tip["settled_at"] is None:
        return False
    settled_times: list[float] = []
    for row in rows:
        if row["archived"] or row["pinned"]:
            return False
        if (row["source"] or "") in AUTO_SETTLE_EXCLUDED_SOURCES or _is_internal_model_config(row["model_config"]):
            return False
        if row["settled"] and row["settled_at"] is not None:
            settled_times.append(float(row["settled_at"]))
    return bool(settled_times) and max(settled_times) < cutoff


def auto_archive_settled_sessions(
    holder,
    *,
    settled_days: Optional[float] = None,
    limit: int = AUTO_SETTLE_BATCH_CAP,
    now: Optional[float] = None,
    has_open_ask: Optional[OpenAskProbe] = None,
) -> tuple[SessionId, ...]:
    """Soft-archive up to *limit* settled lineages older than *settled_days*, clearing settled state."""
    parsed_days = _parse_positive_days(settled_days)
    if parsed_days is None or limit <= 0:
        return ()

    ts = time.time() if now is None else float(now)
    cutoff = ts - parsed_days * _DAY_S
    excluded_ph = ",".join("?" for _ in AUTO_SETTLE_EXCLUDED_SOURCES)
    rows = holder._read_all(
        f"""
        SELECT s.id, s.model_config
        FROM sessions s
        WHERE s.archived = 0
          AND s.settled = 1
          AND s.settled_at IS NOT NULL
          AND s.settled_at < ?
          AND COALESCE(s.end_reason, '') <> 'compression'
          AND COALESCE(s.title, '') <> ?
          AND s.source NOT IN ({excluded_ph})
        ORDER BY s.settled_at ASC, s.started_at ASC
        """,
        (cutoff, CANONICAL_BOT_CHAT_TITLE, *AUTO_SETTLE_EXCLUDED_SOURCES),
    )
    candidate_ids = [str(row["id"]) for row in rows if not _is_internal_model_config(row["model_config"])]
    if not candidate_ids:
        return ()

    def _apply(conn) -> list[str]:
        archived: list[str] = []
        visited: set[str] = set()
        for sid in candidate_ids:
            if len(archived) >= limit:
                break
            if sid in visited:
                continue
            lineage = _lineage_ids_on_conn(conn, sid)
            visited.update(lineage)
            if not _lineage_eligible_for_settled_archive(conn, sid, lineage, cutoff):
                continue
            check_ids = _idle_check_ids(conn, sid, lineage)
            if not _is_idle_and_ask_free(holder, conn, check_ids, has_open_ask):
                continue
            placeholders = ",".join("?" for _ in lineage)
            conn.execute(
                f"UPDATE sessions "
                f"SET archived = 1, "
                f"    auto_archived = CASE WHEN archived = 0 THEN 1 ELSE auto_archived END, "
                f"    settled = 0, settled_at = NULL, settle_after_run = NULL, "
                f"    runtime_revision = runtime_revision + 1 "
                f"WHERE id IN ({placeholders})",
                lineage,
            )
            archived.append(sid)
        return archived

    return tuple(SessionId(sid) for sid in holder._execute_write(_apply))
