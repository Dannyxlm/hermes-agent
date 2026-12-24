"""Settled-thread mutations, turn-fenced queued settle, admission auto-unsettle, ask disarm, and ``thread:*`` cascade.

All functions taking ``conn`` run inside the caller's single SQLite write transaction.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from typing import Any

from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
from persistence.core.errors import AuthorityRefusal
from process_identity import holder_process_is_dead

from .._state.errors import SessionCompressionInProgressError, SessionTurnLeaseLostError
from ..conversation._store.compression import _session_turn_lease_key_on_conn
from ..conversation._store.core import CANONICAL_BOT_CHAT_TITLE
from ..conversation._store.launch_waits import (
    WAIT_FENCE, follows_root_on_conn, format_wait_fence, open_wait_root_on_conn)
from ..conversation._store.local import local_lineage_owner
from ..conversation._store.sessions import _LINEAGE_CTE_SQL, _own_profile_name
from ._local import local_physical_target
from ._mutation_read import set_read_in_transaction
from ._runtime_guards import require_idle

__all__ = [
    "SETTLE_PAYLOAD_KEYS",
    "apply_session_settle_on_completion",
    "apply_settle_in_transaction",
    "clear_settle_after_run_on_conn",
    "disarm_settled_on_ask_holder",
    "finalize_sidecar_settle_after_run_on_conn",
    "format_admission_fence",
    "format_lease_fence",
    "reopen_settled_on_admission_conn",
    "should_reopen_settled_admission",
]

SETTLE_PAYLOAD_KEYS = frozenset({"settled", "when_done", "settle_after_run", "cascade_children"})
_QUIET_AUTOMATION_PRINCIPALS = frozenset({CRON_PRINCIPAL_ID, "local_automation_v1"})


def format_admission_fence(generation: int, admission_id: str) -> str:
    """Turn fence stored in ``sessions.settle_after_run`` for an authority-admitted turn."""
    return f"adm:{int(generation)}:{admission_id}"


def format_lease_fence(holder: str, acquired_at: float) -> str:
    """Turn fence stored in ``sessions.settle_after_run`` for a sidecar-leased turn."""
    return f"lease:{holder}:{float(acquired_at)!r}"


def should_reopen_settled_admission(
    *, principal_id: str, request_id: str, payload: Mapping[str, Any] | None = None,
) -> bool:
    """Exact auto-unsettle precedence truth table (R6 / KTD6).

    1. ``request_id`` starting with ``thread_update:`` always reopens (even though ``thread_wake`` sets
       ``display_kind="internal_notification"``).
    2. Quiet automation (``cron-owner``, ``local_automation_v1``, ``automation:*`` principal/request, or
       ``local_automation_v1`` / ``native_text_v1.automation`` payload) stays settled unless the turn fails
       or opens a human ask.
    3. Every other admission (human GUI/CLI/TUI/mobile/messaging/API turns, ``thread-*`` follow-ups) reopens.
    """
    if request_id.startswith("thread_update:"):
        return True
    if (
        principal_id in _QUIET_AUTOMATION_PRINCIPALS
        or principal_id.startswith("automation:")
        or request_id.startswith("automation:")
    ):
        return False
    if isinstance(payload, Mapping):
        if "local_automation_v1" in payload:
            return False
        native = payload.get("native_text_v1")
        if isinstance(native, Mapping) and native.get("automation"):
            return False
    return True


def _lineage_ids_on_conn(conn, session_id: str) -> list[str]:
    rows = conn.execute(_LINEAGE_CTE_SQL + "SELECT id FROM lineage", (session_id, session_id)).fetchall()
    return [row[0] for row in rows] or [session_id]


def _idle_check_ids(conn, session_id: str, lineage: Iterable[str] | None = None) -> list[str]:
    """Listed id, local lineage owner, local physical target, and compression lineage (R3 / KTD5)."""
    ids: list[str] = [session_id]
    seen = {session_id}
    for candidate in (local_lineage_owner(conn, session_id), local_physical_target(conn, session_id)):
        if candidate and candidate not in seen:
            seen.add(candidate)
            ids.append(candidate)
    for sid in lineage if lineage is not None else _lineage_ids_on_conn(conn, session_id):
        if sid not in seen:
            seen.add(sid)
            ids.append(sid)
    return ids


def _is_canonical_bot_chat_rows(rows) -> bool:
    return any(bool(row["hidden"]) and (row["title"] or "") == CANONICAL_BOT_CHAT_TITLE for row in rows)


def _has_open_sidecar_human_ask(session_ids: Iterable[str]) -> bool:
    try:
        from tui_gateway import server_requests
    except (ImportError, AttributeError, RuntimeError):
        return False
    return server_requests.has_pending_human_for_stored(session_ids)


def _find_active_turn_fence(holder, conn, check_ids: list[str]) -> str | None:
    """Resolve the active turn fence on ``check_ids`` inside the arming transaction.

    Raises ``AuthorityRefusal('unknown_execution')`` if any admission or worker is ``unknown``.
    """
    placeholders = ",".join("?" for _ in check_ids)
    unknown_adm = conn.execute(
        f"SELECT 1 FROM session_admissions WHERE target_session_id IN ({placeholders}) "
        "AND status = 'unknown' LIMIT 1",
        check_ids,
    ).fetchone()
    unknown_worker = conn.execute(
        f"SELECT 1 FROM worker_executions WHERE session_id IN ({placeholders}) "
        "AND status = 'unknown' LIMIT 1",
        check_ids,
    ).fetchone()
    if unknown_adm or unknown_worker:
        raise AuthorityRefusal("unknown_execution")

    started = conn.execute(
        f"SELECT admission_id, generation FROM session_admissions "
        f"WHERE target_session_id IN ({placeholders}) AND status = 'started' AND generation IS NOT NULL "
        "ORDER BY seq DESC LIMIT 1",
        check_ids,
    ).fetchone()
    if started is not None:
        return format_admission_fence(int(started["generation"]), str(started["admission_id"]))

    now = time.time()
    checked_keys: set[str] = set()
    for sid in check_ids:
        conv_id = _session_turn_lease_key_on_conn(holder, conn, sid)
        if not conv_id or conv_id in checked_keys:
            continue
        checked_keys.add(conv_id)
        lease = conn.execute(
            "SELECT holder, acquired_at, expires_at FROM session_turn_leases WHERE conversation_id = ?",
            (conv_id,),
        ).fetchone()
        if lease is None:
            continue
        if float(lease["expires_at"]) > now and not holder_process_is_dead(str(lease["holder"])):
            return format_lease_fence(str(lease["holder"]), float(lease["acquired_at"]))
    return None


def _has_live_turn_lease(holder, conn, check_ids: list[str]) -> bool:
    now = time.time()
    checked_keys: set[str] = set()
    for sid in check_ids:
        conv_id = _session_turn_lease_key_on_conn(holder, conn, sid)
        if not conv_id or conv_id in checked_keys:
            continue
        checked_keys.add(conv_id)
        lease = conn.execute(
            "SELECT holder, expires_at FROM session_turn_leases WHERE conversation_id = ?",
            (conv_id,),
        ).fetchone()
        if lease is not None and float(lease["expires_at"]) > now and not holder_process_is_dead(str(lease["holder"])):
            return True
    return False


def _cascade_thread_children(
    holder, conn, parent_lineage: list[str], *, now: float, own_profile: str | None = None,
) -> tuple[set[str], list[str], list[dict[str, str]]]:
    """Settle idle unpinned non-archived ask-free same-profile ``thread:*`` children in the same txn,
    and return ``pending_cross_profile_children`` for caller dispatch (R5 / KTD7)."""
    placeholders = ",".join("?" for _ in parent_lineage)
    rows = conn.execute(
        f"SELECT child_profile, child_session_id FROM work_launches "
        f"WHERE launcher_session_id IN ({placeholders}) "
        "AND launch_id GLOB 'thread:*' AND child_session_id IS NOT NULL "
        "ORDER BY created_at, launch_id",
        parent_lineage,
    ).fetchall()
    if not rows:
        return set(), [], []

    resolved_own_profile = own_profile or _own_profile_name(holder) or "default"
    parent_set = set(parent_lineage)
    affected: set[str] = set()
    cascaded_targets: list[str] = []
    pending_cross: list[dict[str, str]] = []
    seen_same: set[str] = set()
    seen_cross: set[tuple[str, str]] = set()

    for launch in rows:
        child_sid = str(launch["child_session_id"])
        child_profile = str(launch["child_profile"] or resolved_own_profile)
        if child_profile != resolved_own_profile:
            key = (child_profile, child_sid)
            if key not in seen_cross:
                seen_cross.add(key)
                pending_cross.append({"profile": child_profile, "session_id": child_sid})
            continue
        if child_sid in seen_same or child_sid in parent_set:
            continue
        child_row = conn.execute("SELECT * FROM sessions WHERE id = ?", (child_sid,)).fetchone()
        if child_row is None or child_row["archived"] or child_row["settled"] or child_row["pinned"]:
            continue
        child_lineage = _lineage_ids_on_conn(conn, child_sid)
        child_ph = ",".join("?" for _ in child_lineage)
        child_rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({child_ph})", child_lineage).fetchall()
        if (
            any(r["archived"] or r["pinned"] or r["settled"] for r in child_rows)
            or _is_canonical_bot_chat_rows(child_rows)
        ):
            continue
        child_check_ids = _idle_check_ids(conn, child_sid, child_lineage)
        if _has_open_sidecar_human_ask(child_check_ids) or open_wait_root_on_conn(conn, child_check_ids) is not None:
            continue
        try:
            require_idle(holder, conn, child_check_ids)
        except (AuthorityRefusal, SessionTurnLeaseLostError, SessionCompressionInProgressError):
            continue
        conn.execute(
            f"UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0, "
            f"last_read_at = MAX(COALESCE(last_read_at, 0.0), ?) WHERE id IN ({child_ph})",
            (now, now, *child_lineage),
        )
        affected.update(child_lineage)
        seen_same.update(child_lineage)
        cascaded_targets.append(child_sid)

    return affected, cascaded_targets, pending_cross


def _fence_to_settle_behind(holder, conn, check_ids: list[str], *, later: bool) -> str | None:
    """The fence of what this chat still has to finish; None when it can settle now. Refused as busy unless the
    settle may come ``later``, or when nothing running or awaited would ever fire it."""
    open_root = open_wait_root_on_conn(conn, check_ids)
    busy = AuthorityRefusal("session_busy")
    try:
        require_idle(holder, conn, check_ids)
        if open_root is None:
            return None
    except AuthorityRefusal as exc:
        if exc.reason == "unknown_execution":
            raise
        busy = exc
    except (SessionTurnLeaseLostError, SessionCompressionInProgressError):
        pass
    fence = _find_active_turn_fence(holder, conn, check_ids) if later else None
    if later and fence is None and open_root is not None:
        fence = format_wait_fence(open_root)
    if fence is None:
        raise busy
    return fence


def apply_settle_in_transaction(
    holder, conn, session_id: str, payload: Mapping[str, Any], *, owner=None, own_profile: str | None = None,
) -> tuple[set[str], dict[str, Any]]:
    """Apply ``settled`` / ``when_done`` / ``settle_after_run`` / ``cascade_children`` inside ``sidebar``."""
    settled_val = payload.get("settled")
    when_done = bool(payload.get("when_done"))
    sar_val = payload.get("settle_after_run")
    cascade = bool(payload.get("cascade_children"))

    lineage = _lineage_ids_on_conn(conn, session_id)
    placeholders = ",".join("?" for _ in lineage)
    lineage_rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({placeholders})", lineage).fetchall()
    target_row = next((r for r in lineage_rows if r["id"] == session_id), None)
    if target_row is None:
        raise AuthorityRefusal("not_found")

    # Case 1: Disarm armed queued settle (settle_after_run=False alone).
    if sar_val is False and settled_val is None and not when_done:
        conn.execute(
            f"UPDATE sessions SET settle_after_run = NULL WHERE id IN ({placeholders}) AND settle_after_run IS NOT NULL",
            lineage,
        )
        return set(lineage), {"settle_after_run": False}

    # Case 2: Unsettle (settled=False).
    if settled_val is False:
        now = time.time()
        conn.execute(
            f"UPDATE sessions SET settled = 0, settled_at = NULL, unsettled_at = ?, settle_after_run = NULL "
            f"WHERE id IN ({placeholders})",
            (now, *lineage),
        )
        return set(lineage), {
            "settled": False,
            "settled_at": None,
            "unsettled_at": now,
            "settle_after_run": False,
        }

    # Case 3: Immediate settle or queued settle (settled=True / when_done=True / settle_after_run=True).
    if _is_canonical_bot_chat_rows(lineage_rows):
        raise AuthorityRefusal("bot_chat_protected", field="session_id", detail="cannot settle canonical Bot Chat")
    if target_row["archived"]:
        raise AuthorityRefusal("invalid_params", field="settled", detail="cannot settle an archived session")

    # Idempotent short-circuit: never clobber settled_at or previous_pinned on a lost-response retry.
    if bool(target_row["settled"]):
        if any(r["settle_after_run"] is not None for r in lineage_rows):
            conn.execute(
                f"UPDATE sessions SET settle_after_run = NULL WHERE id IN ({placeholders})",
                lineage,
            )
        result: dict[str, Any] = {
            "settled": True,
            "settled_at": target_row["settled_at"],
            "settle_after_run": False,
            "pinned": bool(target_row["pinned"]),
            "previous_pinned": False,
            "previous_last_read_at": target_row["last_read_at"],
            "already_settled": True,
        }
        affected: set[str] = set(lineage)
        if cascade:
            now = time.time()
            c_aff, c_targets, pending_cross = _cascade_thread_children(
                holder, conn, lineage, now=now, own_profile=own_profile,
            )
            affected.update(c_aff)
            result["cascaded_targets"] = c_targets
            result["pending_cross_profile_children"] = pending_cross
        return affected, result

    check_ids = _idle_check_ids(conn, session_id, lineage)
    if _has_open_sidecar_human_ask(check_ids):
        raise AuthorityRefusal(
            "pending_human_input",
            field="session_id",
            detail="Answer the pending request before marking this chat done.",
        )

    fence = _fence_to_settle_behind(holder, conn, check_ids, later=when_done or sar_val is True)
    if fence is not None:
        conn.execute(
            f"UPDATE sessions SET settle_after_run = ? WHERE id IN ({placeholders})",
            (fence, *lineage),
        )
        return set(lineage), {"settled": False, "settle_after_run": True}

    # Session is idle, ask-free and owed nothing: settle immediately in this transaction.
    now = time.time()
    previous_pinned = any(bool(r["pinned"]) for r in lineage_rows)
    previous_last_read_at = target_row["last_read_at"]
    conn.execute(
        f"UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0 "
        f"WHERE id IN ({placeholders})",
        (now, *lineage),
    )
    read_affected = set_read_in_transaction(holder, conn, session_id, False, owner=owner)
    affected = set(lineage) | set(read_affected)
    out: dict[str, Any] = {
        "settled": True,
        "settled_at": now,
        "settle_after_run": False,
        "pinned": False,
        "unread": False,
        "previous_pinned": previous_pinned,
        "previous_last_read_at": previous_last_read_at,
    }
    if cascade:
        c_aff, c_targets, pending_cross = _cascade_thread_children(
            holder, conn, lineage, now=now, own_profile=own_profile,
        )
        affected.update(c_aff)
        out["cascaded_targets"] = c_targets
        out["pending_cross_profile_children"] = pending_cross
    return affected, out


def _fence_this_turn_fires(conn, lineage_rows, *, admission_id: str, generation: int) -> str | None:
    """The armed fence a completed turn acts on: its own, or that of the brief whose background result it reports."""
    own = (format_admission_fence(generation, admission_id), format_wait_fence(admission_id))
    for fence in {row["settle_after_run"] for row in lineage_rows} - {None}:
        if fence in own or (
            fence.startswith(WAIT_FENCE) and follows_root_on_conn(conn, admission_id, fence.removeprefix(WAIT_FENCE))
        ):
            return fence
    return None


def apply_session_settle_on_completion(
    holder, conn, *, session_id: str, admission_id: str, generation: int, outcome: str,
) -> bool:
    """Authority queued-settle commit inside ``settle_session_input`` (R4 / KTD5).

    Covers both ``finish_result`` and managed-worker ``retain_result`` because both commit through
    ``settle_session_input``. Returns True when the session transitioned to settled.
    """
    lineage = _lineage_ids_on_conn(conn, session_id)
    placeholders = ",".join("?" for _ in lineage)
    if outcome in ("failed", "interrupted"):
        # Failed or interrupted turns always clear any armed fence and reopen a settled thread (R4 / R6).
        changed = conn.execute(
            f"UPDATE sessions SET settled = 0, settled_at = NULL, settle_after_run = NULL "
            f"WHERE id IN ({placeholders}) AND (settled = 1 OR settle_after_run IS NOT NULL) RETURNING id",
            lineage,
        ).fetchall()
        other_ids = [r[0] for r in changed if r[0] != session_id]
        if other_ids:
            conn.executemany(
                "UPDATE sessions SET runtime_revision = runtime_revision + 1 WHERE id = ?",
                [(sid,) for sid in other_ids],
            )
        return False

    if outcome != "completed":
        conn.execute(
            f"UPDATE sessions SET settle_after_run = NULL WHERE id IN ({placeholders}) AND settle_after_run IS NOT NULL",
            lineage,
        )
        return False

    lineage_rows = conn.execute(f"SELECT * FROM sessions WHERE id IN ({placeholders})", lineage).fetchall()
    fence = _fence_this_turn_fires(conn, lineage_rows, admission_id=admission_id, generation=generation)
    if fence is None:
        return False

    check_ids = _idle_check_ids(conn, session_id, lineage)
    check_ph = ",".join("?" for _ in check_ids)
    open_root = open_wait_root_on_conn(conn, check_ids)
    has_other_work = (
        # A queued turn that reports a brief's background result is that brief's own work, not other work.
        conn.execute(
            f"SELECT 1 FROM session_admissions a WHERE target_session_id IN ({check_ph}) "
            "AND status IN ('queued','started','unknown') AND NOT (status = 'queued' AND EXISTS ("
            "SELECT 1 FROM work_launches w WHERE w.continuation_admission_id = a.admission_id "
            "AND w.release_reason = 'admitted')) LIMIT 1",
            check_ids,
        ).fetchone() is not None
        or conn.execute(
            f"SELECT 1 FROM worker_executions WHERE session_id IN ({check_ph}) "
            "AND status IN ('registered','running','unknown') LIMIT 1",
            check_ids,
        ).fetchone() is not None
        or _has_live_turn_lease(holder, conn, check_ids)
        or _has_open_sidecar_human_ask(check_ids)
    )
    blocked = has_other_work or any(r["archived"] for r in lineage_rows) or _is_canonical_bot_chat_rows(lineage_rows)
    if blocked or open_root is not None:
        # Still owed a background result: the settle waits for the turn that reports it.
        conn.execute(
            f"UPDATE sessions SET settle_after_run = ? WHERE id IN ({placeholders}) AND settle_after_run = ?",
            (None if blocked else format_wait_fence(open_root), *lineage, fence),
        )
        return False

    now = time.time()
    changed = conn.execute(
        f"UPDATE sessions SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0, "
        f"last_read_at = MAX(COALESCE(last_read_at, 0.0), ?) "
        f"WHERE id IN ({placeholders}) AND archived = 0 RETURNING id",
        (now, now, *lineage),
    ).fetchall()
    other_ids = [r[0] for r in changed if r[0] != session_id]
    if other_ids:
        conn.executemany(
            "UPDATE sessions SET runtime_revision = runtime_revision + 1 WHERE id = ?",
            [(sid,) for sid in other_ids],
        )
    return bool(changed)


def clear_settle_after_run_on_conn(
    conn, session_ids: Iterable[str], *, unsettle: bool = False, bump_revision: bool = False,
) -> list[str]:
    """Clear armed ``settle_after_run`` (and optionally ``settled``) across the compression lineages of ``session_ids``."""
    seed = [sid for sid in session_ids if sid]
    if not seed:
        return []
    expanded_set: set[str] = set()
    for sid in seed:
        expanded_set.update(_lineage_ids_on_conn(conn, sid))
    expanded = sorted(expanded_set)
    if not expanded:
        return []
    placeholders = ",".join("?" for _ in expanded)
    if unsettle:
        rows = conn.execute(
            f"UPDATE sessions SET settled = 0, settled_at = NULL, settle_after_run = NULL "
            f"WHERE id IN ({placeholders}) AND (settled = 1 OR settle_after_run IS NOT NULL) RETURNING id",
            expanded,
        ).fetchall()
    else:
        rows = conn.execute(
            f"UPDATE sessions SET settle_after_run = NULL "
            f"WHERE id IN ({placeholders}) AND settle_after_run IS NOT NULL RETURNING id",
            expanded,
        ).fetchall()
    changed = [r[0] for r in rows]
    if bump_revision and changed:
        conn.executemany(
            "UPDATE sessions SET runtime_revision = runtime_revision + 1 WHERE id = ?",
            [(sid,) for sid in changed],
        )
    return changed


def reopen_settled_on_admission_conn(
    conn, *, session_id: str, principal_id: str, request_id: str, payload: Mapping[str, Any] | None = None,
) -> list[str]:
    """Conditional no-op auto-unsettle inside ``admit_session_input`` (R6 / KTD6)."""
    if not should_reopen_settled_admission(principal_id=principal_id, request_id=request_id, payload=payload):
        return []
    return clear_settle_after_run_on_conn(conn, [session_id], unsettle=True, bump_revision=False)


def disarm_settled_on_ask_holder(holder, session_id: str) -> list[str]:
    """Disarm ``settled`` and ``settle_after_run`` when a human ask opens (off ``event_stream.lock``)."""
    if not session_id:
        return []

    def write(conn):
        return clear_settle_after_run_on_conn(conn, [session_id], unsettle=True, bump_revision=True)

    return holder._execute_write(write)


def finalize_sidecar_settle_after_run_on_conn(
    holder, conn, *, session_id: str, lease_holder: str, acquired_at: float,
    clean: bool, unsettle_on_failure: bool = False,
) -> bool:
    """Sidecar queued-settle commit BEFORE releasing ``session_turn_leases`` (R4 / KTD5).

    On clean completion, executes one conditional UPDATE joined on the still-held ``session_turn_leases`` row
    and matching fence ``lease:<holder>:<acquired_at>`` when zero non-terminal admissions/workers exist.
    On error/interrupt/cancel/non-clean exit, clears ``settle_after_run = NULL`` (and unsettles on failure).
    """
    lineage = _lineage_ids_on_conn(conn, session_id)
    placeholders = ",".join("?" for _ in lineage)
    if not clean:
        clear_settle_after_run_on_conn(conn, lineage, unsettle=unsettle_on_failure, bump_revision=True)
        return False

    conv_id = _session_turn_lease_key_on_conn(holder, conn, session_id)
    expected_fence = format_lease_fence(lease_holder, acquired_at)
    check_ids = _idle_check_ids(conn, session_id, lineage)
    check_ph = ",".join("?" for _ in check_ids)
    open_root = open_wait_root_on_conn(conn, check_ids)
    if open_root is not None:
        conn.execute(
            f"UPDATE sessions SET settle_after_run = ? WHERE id IN ({placeholders}) AND settle_after_run = ?",
            (format_wait_fence(open_root), *lineage, expected_fence),
        )
        return False
    now = time.time()
    # One conditional UPDATE joined on the still-held session_turn_leases row + fence + zero pending admissions/workers.
    changed = conn.execute(
        f"UPDATE sessions "
        f"SET settled = 1, settled_at = ?, settle_after_run = NULL, pinned = 0, "
        f"    last_read_at = MAX(COALESCE(last_read_at, 0.0), ?), "
        f"    runtime_revision = runtime_revision + 1 "
        f"WHERE id IN ({placeholders}) "
        f"  AND archived = 0 "
        f"  AND NOT (hidden != 0 AND title = ?) "
        f"  AND EXISTS ("
        f"      SELECT 1 FROM sessions t WHERE t.id IN ({placeholders}) AND t.settle_after_run = ?"
        f"  ) "
        f"  AND EXISTS ("
        f"      SELECT 1 FROM session_turn_leases "
        f"      WHERE conversation_id = ? AND holder = ? AND acquired_at = ?"
        f"  ) "
        f"  AND NOT EXISTS ("
        f"      SELECT 1 FROM session_admissions "
        f"      WHERE target_session_id IN ({check_ph}) AND status IN ('queued','started','unknown')"
        f"  ) "
        f"  AND NOT EXISTS ("
        f"      SELECT 1 FROM worker_executions "
        f"      WHERE session_id IN ({check_ph}) AND status IN ('registered','running','unknown')"
        f"  ) "
        f"  AND NOT EXISTS ("
        f"      SELECT 1 FROM sessions b WHERE b.id IN ({placeholders}) AND (b.archived != 0 OR (b.hidden != 0 AND b.title = ?))"
        f"  ) "
        f"RETURNING id",
        (
            now, now,
            *lineage,
            CANONICAL_BOT_CHAT_TITLE,
            *lineage, expected_fence,
            conv_id, lease_holder, float(acquired_at),
            *check_ids,
            *check_ids,
            *lineage, CANONICAL_BOT_CHAT_TITLE,
        ),
    ).fetchall()
    if changed:
        return True
    # Clear matching fence if it didn't fire (e.g. pending admission or archived) so it never leaks to a later turn.
    conn.execute(
        f"UPDATE sessions SET settle_after_run = NULL WHERE id IN ({placeholders}) AND settle_after_run = ?",
        (*lineage, expected_fence),
    )
    return False
