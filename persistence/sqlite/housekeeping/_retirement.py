"""The reclaim of aged-out deletion tombstones and expired state_meta TTL entries the prune runs inside
its deleting transaction, a module function on the open connection. The deletion fence itself is the
conversation store's (``conversation._store.retirement``)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any, Sequence

from persistence.housekeeping.maintenance import StateMetaPruneCursor

from ..conversation._store.retirement import RETIRED_PREFIX
from ..conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX, WORKER_PREFIX, identity_key, steer_evidence_key
from ..gateway._routes import _EXPIRED, RETRY_HORIZON_S, ROUTE_FENCE_PREFIX, _reclaim_expired

POLICY_PREFIX = "gateway.local_policy.v1:"

__all__ = [
    "StateMetaBatchCandidates",
    "apply_state_meta_prune_batch",
    "count_remaining_state_meta",
    "prune_expired_state_meta",
    "prune_retired_tombstones",
    "scan_state_meta_prune_batch",
]


def _prefix_upper_bound(prefix: str) -> str:
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


_RESULT_UPPER = _prefix_upper_bound(RESULT_PREFIX)
_POLICY_UPPER = _prefix_upper_bound(POLICY_PREFIX)
_SCAN_PAGE_SIZE = 50
_SQL_IN_CHUNK = 900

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


def _placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _key_chunks(keys: Sequence[str], size: int = _SQL_IN_CHUNK):
    seq = list(keys)
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def _is_policy_row_prunable(conn, key: str, entry_sid: Any, lineage_raw: Any, cutoff: float) -> bool:
    """Return True if a ``gateway.local_policy.v1:*`` row is orphaned or expired-automated."""
    if not isinstance(entry_sid, str) or not entry_sid:
        return False
    owner = key[len(POLICY_PREFIX):]
    members = _policy_member_ids(owner, entry_sid, lineage_raw)
    if _has_active_work(conn, members):
        return False
    marks = _placeholders(len(members))
    sess_rows = conn.execute(
        f"SELECT id, source, COALESCE(archived, 0) AS archived, ended_at, last_activity_at, started_at "
        f"FROM sessions WHERE id IN ({marks})",
        tuple(members),
    ).fetchall()
    if not sess_rows:
        return True
    return all(
        r[1] in _EXPIRABLE_POLICY_SOURCES
        and r[2] != 0
        and r[3] is not None
        and float(r[3] or r[4] or r[5] or 0.0) < cutoff
        for r in sess_rows
    )


def _is_result_row_expired(conn, key: str, is_json: int, settled_at: Any, cutoff: float) -> str:
    """Classify one ``gateway.admission.result.v1.*`` row as ``'delete'``, ``'stamp'``, or ``'keep'``."""
    aid = key[len(RESULT_PREFIX):]
    adm_row = conn.execute(
        "SELECT target_session_id, status FROM session_admissions WHERE admission_id = ?",
        (aid,),
    ).fetchone()
    if adm_row is None:
        tomb = conn.execute(
            "SELECT 1 FROM state_meta WHERE key = ? LIMIT 1",
            (ADMISSION_PREFIX + aid,),
        ).fetchone()
        if tomb is None:
            return "delete"
    if is_json and isinstance(settled_at, (int, float)) and float(settled_at) < cutoff:
        return "delete"
    if adm_row is not None and adm_row[1] == "terminal":
        sid = adm_row[0]
        sess = conn.execute(
            "SELECT COALESCE(archived, 0), ended_at, last_activity_at, started_at FROM sessions WHERE id = ?",
            (sid,),
        ).fetchone()
        if (
            sess is not None
            and sess[0] != 0
            and sess[1] is not None
            and float(sess[1] or sess[2] or sess[3] or 0.0) < cutoff
            and not _has_active_work(conn, {sid})
        ):
            return "delete"
    if is_json and settled_at is None:
        return "stamp"
    return "keep"


@dataclass(slots=True)
class StateMetaBatchCandidates:
    """Read-only candidate selection for one resumable ``state_meta`` TTL prune batch."""

    result_delete_keys: list[str]
    result_stamp_keys: list[str]
    policy_delete_keys: list[str]
    processed: int
    bytes_examined: int
    completed: bool
    next_cursor: StateMetaPruneCursor | None


def _budget_exhausted(
    examined: int,
    bytes_examined: int,
    mutations: int,
    started_mono: float,
    *,
    batch_size: int,
    max_bytes: int,
    max_wall_ms: float,
) -> bool:
    if examined <= 0:
        return False
    if examined >= batch_size or mutations >= batch_size:
        return True
    if max_bytes > 0 and bytes_examined >= max_bytes:
        return True
    if max_wall_ms > 0 and (time.monotonic() - started_mono) * 1000.0 >= max_wall_ms:
        return True
    return False


def scan_state_meta_prune_batch(
    rconn,
    *,
    now: float,
    cursor: StateMetaPruneCursor | None = None,
    older_than: float = RETRY_HORIZON_S,
    batch_size: int = 200,
    max_wall_ms: float = 150.0,
    max_bytes: int = 8 * 1024 * 1024,
) -> StateMetaBatchCandidates:
    """Select expired/unstamped ``state_meta`` keys on a read-only connection using a resumable
    phase-specific keyset cursor, bounding examined rows, bytes, mutations, and wall time."""
    cutoff = float(now) - max(0.0, float(older_than))
    limit = max(1, int(batch_size))
    phase = cursor.phase if cursor is not None else "results"
    after_key = cursor.after_key if cursor is not None else ""
    started = time.monotonic()

    result_delete_keys: list[str] = []
    result_stamp_keys: list[str] = []
    policy_delete_keys: list[str] = []
    examined = 0
    bytes_examined = 0

    def _hit_budget() -> bool:
        mutations = len(result_delete_keys) + len(result_stamp_keys) + len(policy_delete_keys)
        return _budget_exhausted(
            examined, bytes_examined, mutations, started,
            batch_size=limit, max_bytes=max_bytes, max_wall_ms=max_wall_ms,
        )

    if phase == "results":
        while True:
            page_limit = min(_SCAN_PAGE_SIZE, max(1, limit - examined))
            rows = rconn.execute(
                "SELECT key, LENGTH(CAST(value AS BLOB)), json_valid(value), "
                "CASE WHEN json_valid(value) THEN json_extract(value, '$._settled_at') END "
                "FROM state_meta WHERE key >= ? AND key < ? AND key > ? "
                "ORDER BY key ASC LIMIT ?",
                (RESULT_PREFIX, _RESULT_UPPER, after_key, page_limit),
            ).fetchall()
            if not rows:
                phase = "policies"
                after_key = ""
                break
            for key, val_bytes, is_json, settled_at in rows:
                after_key = key
                examined += 1
                bytes_examined += int(val_bytes or 0)
                action = _is_result_row_expired(rconn, key, int(is_json or 0), settled_at, cutoff)
                if action == "delete":
                    result_delete_keys.append(key)
                elif action == "stamp":
                    result_stamp_keys.append(key)
                if _hit_budget():
                    return StateMetaBatchCandidates(
                        result_delete_keys=result_delete_keys,
                        result_stamp_keys=result_stamp_keys,
                        policy_delete_keys=policy_delete_keys,
                        processed=examined,
                        bytes_examined=bytes_examined,
                        completed=False,
                        next_cursor=StateMetaPruneCursor(phase="results", after_key=after_key),
                    )
            if len(rows) < page_limit:
                phase = "policies"
                after_key = ""
                break

    if phase == "policies":
        while True:
            if _hit_budget():
                return StateMetaBatchCandidates(
                    result_delete_keys=result_delete_keys,
                    result_stamp_keys=result_stamp_keys,
                    policy_delete_keys=policy_delete_keys,
                    processed=examined,
                    bytes_examined=bytes_examined,
                    completed=False,
                    next_cursor=StateMetaPruneCursor(phase="policies", after_key=after_key),
                )
            page_limit = min(_SCAN_PAGE_SIZE, max(1, limit - examined))
            rows = rconn.execute(
                "SELECT key, LENGTH(CAST(value AS BLOB)), "
                "CASE WHEN json_valid(value) THEN json_extract(value, '$.entry.session_id') END, "
                "CASE WHEN json_valid(value) THEN json_extract(value, '$.lineage') END "
                "FROM state_meta WHERE key >= ? AND key < ? AND key > ? "
                "ORDER BY key ASC LIMIT ?",
                (POLICY_PREFIX, _POLICY_UPPER, after_key, page_limit),
            ).fetchall()
            if not rows:
                break
            for key, val_bytes, entry_sid, lineage_raw in rows:
                after_key = key
                examined += 1
                bytes_examined += int(val_bytes or 0)
                if _is_policy_row_prunable(rconn, key, entry_sid, lineage_raw, cutoff):
                    policy_delete_keys.append(key)
                if _hit_budget():
                    return StateMetaBatchCandidates(
                        result_delete_keys=result_delete_keys,
                        result_stamp_keys=result_stamp_keys,
                        policy_delete_keys=policy_delete_keys,
                        processed=examined,
                        bytes_examined=bytes_examined,
                        completed=False,
                        next_cursor=StateMetaPruneCursor(phase="policies", after_key=after_key),
                    )
            if len(rows) < page_limit:
                break

    return StateMetaBatchCandidates(
        result_delete_keys=result_delete_keys,
        result_stamp_keys=result_stamp_keys,
        policy_delete_keys=policy_delete_keys,
        processed=examined,
        bytes_examined=bytes_examined,
        completed=True,
        next_cursor=None,
    )


def count_remaining_state_meta(rconn, cursor: StateMetaPruneCursor | None) -> int:
    """Count remaining keys in the primary-key range after *cursor* (index-only range count)."""
    if cursor is None:
        return 0
    if cursor.phase == "results":
        rem_results = rconn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE key >= ? AND key < ? AND key > ?",
            (RESULT_PREFIX, _RESULT_UPPER, cursor.after_key),
        ).fetchone()[0]
        rem_policies = rconn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE key >= ? AND key < ?",
            (POLICY_PREFIX, _POLICY_UPPER),
        ).fetchone()[0]
        return int(rem_results or 0) + int(rem_policies or 0)
    if cursor.phase == "policies":
        rem_policies = rconn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE key >= ? AND key < ? AND key > ?",
            (POLICY_PREFIX, _POLICY_UPPER, cursor.after_key),
        ).fetchone()[0]
        return int(rem_policies or 0)
    return 0


def apply_state_meta_prune_batch(
    conn,
    candidates: StateMetaBatchCandidates,
    *,
    now: float,
    older_than: float = RETRY_HORIZON_S,
) -> tuple[int, int, int]:
    """Re-verify candidate keys inside a short RW transaction and delete/stamp by key only.

    Stamps ``last_state_meta_ttl_prune`` ONLY when ``candidates.completed`` is True.
    Returns ``(admission_results_deleted, admission_results_stamped, local_policies_deleted)``.
    """
    cutoff = float(now) - max(0.0, float(older_than))
    result_prefix_len = len(RESULT_PREFIX) + 1
    results_deleted = 0
    results_stamped = 0
    policies_deleted = 0

    for chunk in _key_chunks(candidates.result_delete_keys):
        ph = _placeholders(len(chunk))
        del_orphans = conn.execute(
            f"""
            DELETE FROM state_meta
            WHERE key IN ({ph})
              AND key >= ? AND key < ?
              AND NOT EXISTS (
                  SELECT 1 FROM session_admissions a
                  WHERE a.admission_id = substr(state_meta.key, {result_prefix_len})
              )
              AND NOT EXISTS (
                  SELECT 1 FROM state_meta t
                  WHERE t.key = ? || substr(state_meta.key, {result_prefix_len})
              )
            """,
            (*chunk, RESULT_PREFIX, _RESULT_UPPER, ADMISSION_PREFIX),
        ).rowcount
        del_expired = conn.execute(
            f"""
            DELETE FROM state_meta
            WHERE key IN ({ph})
              AND key >= ? AND key < ?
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
            (*chunk, RESULT_PREFIX, _RESULT_UPPER, cutoff, cutoff),
        ).rowcount
        results_deleted += int(del_orphans or 0) + int(del_expired or 0)

    for chunk in _key_chunks(candidates.result_stamp_keys):
        ph = _placeholders(len(chunk))
        stamped = conn.execute(
            f"UPDATE state_meta SET value = json_set(value, '$._settled_at', ?) "
            f"WHERE key IN ({ph}) AND key >= ? AND key < ? "
            f"AND json_valid(value) AND json_extract(value, '$._settled_at') IS NULL",
            (float(now), *chunk, RESULT_PREFIX, _RESULT_UPPER),
        ).rowcount
        results_stamped += int(stamped or 0)

    for chunk in _key_chunks(candidates.policy_delete_keys):
        ph = _placeholders(len(chunk))
        rows = conn.execute(
            f"SELECT key, "
            f"CASE WHEN json_valid(value) THEN json_extract(value, '$.entry.session_id') END, "
            f"CASE WHEN json_valid(value) THEN json_extract(value, '$.lineage') END "
            f"FROM state_meta WHERE key IN ({ph}) AND key >= ? AND key < ?",
            (*chunk, POLICY_PREFIX, _POLICY_UPPER),
        ).fetchall()
        confirmed = [
            key for key, entry_sid, lineage_raw in rows
            if _is_policy_row_prunable(conn, key, entry_sid, lineage_raw, cutoff)
        ]
        if confirmed:
            cph = _placeholders(len(confirmed))
            policies_deleted += int(
                conn.execute(f"DELETE FROM state_meta WHERE key IN ({cph})", confirmed).rowcount or 0
            )

    if candidates.completed:
        conn.execute(
            "INSERT INTO state_meta(key, value) VALUES('last_state_meta_ttl_prune', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(now),),
        )

    return results_deleted, results_stamped, policies_deleted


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
    retired-session marker or shared routing fence. An admission's interrupted-steer evidence goes with its tombstone. A user delete's marker is the deletion fence itself and is never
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
        conn.execute('DELETE FROM state_meta WHERE key IN (?,?,?,?)', (key, RESULT_PREFIX + row['admission_id'],
                     identity_key(row['principal_id'], row['target_session_id'], row['request_id']),
                     steer_evidence_key(row['admission_id'])))
    conn.execute(f'DELETE FROM state_meta WHERE key GLOB ? AND {_EXPIRED}', (WORKER_PREFIX + '*', cutoff))
    for prefix in (RETIRED_PREFIX, ROUTE_FENCE_PREFIX):
        _reclaim_expired(conn, prefix, cutoff)
    prune_expired_state_meta(conn, older_than=older_than, prune_policies=False)
