"""The reclaim of aged-out deletion tombstones and expired state_meta TTL entries the prune runs inside
its deleting transaction, a module function on the open connection. The deletion fence itself is the
conversation store's (``conversation._store.retirement``)."""

from __future__ import annotations

import json
import time
from typing import Any

from ..conversation._store.retirement import RETIRED_PREFIX
from ..conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX, WORKER_PREFIX, identity_key
from ..gateway._routes import _EXPIRED, RETRY_HORIZON_S, ROUTE_FENCE_PREFIX, _reclaim_expired

POLICY_PREFIX = "gateway.local_policy.v1:"

__all__ = ["prune_expired_state_meta", "prune_retired_tombstones"]

# Automated / ephemeral sources whose local_policy receipt can be reclaimed once the session is
# archived, ended, and older than the TTL horizon (interactive chats keep their policy so unarchive
# remains resumable).
_EXPIRABLE_POLICY_SOURCES = frozenset({"cron", "subagent", "tool", "oneshot", "kanban"})
_ACTIVE_ADMISSION_SQL = "SELECT 1 FROM session_admissions WHERE target_session_id = ? AND status != 'terminal' LIMIT 1"
_ACTIVE_WORKER_SQL = "SELECT 1 FROM worker_executions WHERE session_id = ? AND status != 'terminal' LIMIT 1"


def _has_active_work(conn, session_ids: set[str]) -> bool:
    for sid in session_ids:
        if conn.execute(_ACTIVE_ADMISSION_SQL, (sid,)).fetchone() is not None:
            return True
        if conn.execute(_ACTIVE_WORKER_SQL, (sid,)).fetchone() is not None:
            return True
    return False


def _policy_member_ids(owner: str, entry_sid: Any, lineage_raw: Any) -> set[str]:
    members = {owner}
    if isinstance(entry_sid, str) and entry_sid:
        members.add(entry_sid)
    if isinstance(lineage_raw, str) and lineage_raw:
        try:
            lineage = json.loads(lineage_raw)
        except (TypeError, ValueError):
            lineage = None
        if isinstance(lineage, list):
            for sid in lineage:
                if isinstance(sid, str) and sid:
                    members.add(sid)
    return members


def prune_expired_state_meta(
    conn,
    older_than: float = RETRY_HORIZON_S,
    *,
    prune_policies: bool = True,
) -> dict[str, int]:
    """Prune orphaned and TTL-expired ``gateway.admission.result.v1.*`` and ``gateway.local_policy.v1:*``
    rows from ``state_meta``.

    1. ``gateway.admission.result.v1.<id>``:
       - Orphaned rows (no matching ``session_admissions`` row and no ``gateway.terminal_admission.v1.<id>``
         tombstone) are unreachable and deleted immediately.
       - Rows whose ``_settled_at < cutoff`` or whose terminal ``session_admissions`` target session is
         archived and ended before ``cutoff`` (with no live work) are deleted before stamping.
       - Remaining rows without ``_settled_at`` are stamped now so legacy rows age from this pass.
    2. ``gateway.local_policy.v1:<owner>`` (when *prune_policies* is True):
       - Well-formed orphaned rows (valid ``entry.session_id``, no referenced session in ``sessions``,
         and no live ledger work) are deleted immediately.
       - Rows whose owner/target session is archived, ended before ``cutoff``, belongs to an automated
         source (``cron``, ``subagent``, ``tool``, ``oneshot``, ``kanban``), and has no live work
         are deleted.
    """
    now = time.time()
    cutoff = now - max(0.0, float(older_than))
    result_prefix_len = len(RESULT_PREFIX) + 1

    # 1a. Delete orphaned gateway.admission.result.v1.* (unreachable by settled_result/retry).
    del_orphans = conn.execute(
        f"""
        DELETE FROM state_meta
        WHERE key GLOB ?
          AND NOT EXISTS (
              SELECT 1 FROM session_admissions a
              WHERE a.admission_id = substr(state_meta.key, {result_prefix_len})
          )
          AND NOT EXISTS (
              SELECT 1 FROM state_meta t
              WHERE t.key = ? || substr(state_meta.key, {result_prefix_len})
          )
        """,
        (RESULT_PREFIX + "*", ADMISSION_PREFIX),
    ).rowcount

    # 1b. Delete expired admission.result rows BEFORE stamping _settled_at on survivors.
    del_expired_results = conn.execute(
        f"""
        DELETE FROM state_meta
        WHERE key GLOB ?
          AND (
              (json_valid(value) AND json_extract(value, '$._settled_at') < ?)
              OR EXISTS (
                  SELECT 1 FROM session_admissions a
                  JOIN sessions s ON s.id = a.target_session_id
                  WHERE a.admission_id = substr(state_meta.key, {result_prefix_len})
                    AND a.status = 'terminal'
                    AND COALESCE(s.archived, 0) <> 0
                    AND s.ended_at IS NOT NULL
                    AND COALESCE(s.ended_at, s.last_activity_at, s.started_at) < ?
                    AND NOT EXISTS (
                        SELECT 1 FROM session_admissions p
                        WHERE p.target_session_id = s.id AND p.status != 'terminal'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM worker_executions w
                        WHERE w.session_id = s.id AND w.status != 'terminal'
                    )
              )
          )
        """,
        (RESULT_PREFIX + "*", cutoff, cutoff),
    ).rowcount

    # 1c. Stamp _settled_at on surviving admission.result rows lacking it so they age out by TTL.
    conn.execute(
        "UPDATE state_meta SET value = json_set(value, '$._settled_at', ?) "
        "WHERE key GLOB ? AND json_valid(value) AND json_extract(value, '$._settled_at') IS NULL",
        (now, RESULT_PREFIX + "*"),
    )

    # 2. Prune orphaned and expired automated gateway.local_policy.v1:* rows (extract only IDs in SQL).
    stale_policy_keys: list[tuple[str,]] = []
    if prune_policies:
        policy_rows = conn.execute(
            "SELECT key, "
            "CASE WHEN json_valid(value) THEN json_extract(value, '$.entry.session_id') END, "
            "CASE WHEN json_valid(value) THEN json_extract(value, '$.lineage') END "
            "FROM state_meta WHERE key GLOB ?",
            (POLICY_PREFIX + "*",),
        ).fetchall()
        for key, entry_sid, lineage_raw in policy_rows:
            # Leave malformed rows untouched (they refuse cleanly on their own reads).
            if not isinstance(entry_sid, str) or not entry_sid:
                continue
            owner = key[len(POLICY_PREFIX):]
            members = _policy_member_ids(owner, entry_sid, lineage_raw)
            if _has_active_work(conn, members):
                continue
            marks = ",".join("?" for _ in members)
            sess_rows = conn.execute(
                f"SELECT id, source, COALESCE(archived, 0) AS archived, ended_at, last_activity_at, started_at "
                f"FROM sessions WHERE id IN ({marks})",
                tuple(members),
            ).fetchall()
            if not sess_rows:
                stale_policy_keys.append((key,))
                continue
            if all(
                r[1] in _EXPIRABLE_POLICY_SOURCES
                and r[2] != 0
                and r[3] is not None
                and float(r[3] or r[4] or r[5] or 0.0) < cutoff
                for r in sess_rows
            ):
                stale_policy_keys.append((key,))
        if stale_policy_keys:
            conn.executemany("DELETE FROM state_meta WHERE key = ?", stale_policy_keys)

    return {
        "admission_results_deleted": int(del_orphans or 0) + int(del_expired_results or 0),
        "local_policies_deleted": len(stale_policy_keys),
    }


def prune_retired_tombstones(conn, older_than=RETRY_HORIZON_S):
    """Reclaim deletion tombstones retired more than *older_than* seconds ago: the terminal admission
    with its identity pointer and compacted result, terminal workers and a sweep's (``expires``)
    retired-session marker or shared routing fence. A user delete's marker is the deletion fence itself and is never
    reclaimed: it holds only ``retired_at``, and without it a deleted id could be recreated,
    re-admitted or reissued as a Bot Chat generation.
    Tombstones written before ``retired_at`` existed are stamped now and age from this pass."""
    prefixes = (ADMISSION_PREFIX, WORKER_PREFIX)
    now = time.time()
    for prefix in prefixes:
        conn.execute("UPDATE state_meta SET value=json_set(value, '$.retired_at', ?) WHERE key GLOB ? "
                     "AND json_valid(value) AND json_extract(value, '$.retired_at') IS NULL", (now, prefix + '*'))
    cutoff = now - older_than
    for key, raw in conn.execute(f'SELECT key,value FROM state_meta WHERE key GLOB ? AND {_EXPIRED}',
                                 (ADMISSION_PREFIX + '*', cutoff)).fetchall():
        row = json.loads(raw)
        conn.execute('DELETE FROM state_meta WHERE key IN (?,?,?)', (key, RESULT_PREFIX + row['admission_id'],
                     identity_key(row['principal_id'], row['target_session_id'], row['request_id'])))
    conn.execute(f'DELETE FROM state_meta WHERE key GLOB ? AND {_EXPIRED}', (WORKER_PREFIX + '*', cutoff))
    for prefix in (RETIRED_PREFIX, ROUTE_FENCE_PREFIX):
        _reclaim_expired(conn, prefix, cutoff)
    prune_expired_state_meta(conn, older_than=older_than, prune_policies=False)
