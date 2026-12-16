"""Apply the runtime retention window to the reference backend's in-memory records."""

from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence.housekeeping.maintenance import StateMetaPruneCursor, StateMetaPruneProgress

from ..authority.admissions_rows import _terminal_key
from ..authority.bindings_lineage import RECEIPT_PREFIX


def _expired_result(state, sessions, busy, key, value, cutoff):
    aid = key[1]
    admission = state["admissions"].get(aid)
    if admission is None and _terminal_key(aid) not in state["meta"]:
        return True
    if isinstance(value, dict) and isinstance(value.get("_settled_at"), (int, float)) and value["_settled_at"] < cutoff:
        return True
    if not admission or admission["status"] != "terminal":
        return False
    sid = admission["target_session_id"]
    session = sessions.get(sid, {})
    return bool(sid not in busy and session.get("archived") and session.get("ended_at") is not None
                and session["ended_at"] < cutoff)


def _expired_policy(sessions, busy, key, value, cutoff):
    if not isinstance(value, dict) or not isinstance(value.get("entry"), dict):
        return False
    target = value["entry"].get("session_id")
    if not isinstance(target, str) or not target:
        return False
    family = {target, key[len(RECEIPT_PREFIX):]}
    if isinstance(value.get("lineage"), list):
        family.update(sid for sid in value["lineage"] if isinstance(sid, str) and sid)
    if busy.intersection(family):
        return False
    return all(row.get("source") in {"cron", "subagent", "tool", "oneshot", "kanban"}
               and row.get("archived") and row.get("ended_at") is not None and row["ended_at"] < cutoff
               for sid in family if (row := sessions.get(sid)) is not None)


def prune(staged, now):
    state = staged.authority
    meta = state["meta"]
    sessions = staged.scope.get("sessions", {})
    cutoff = now - RETRY_HORIZON_S
    busy = {row["target_session_id"] for row in state["admissions"].values() if row["status"] != "terminal"}
    busy.update(row["session_id"] for row in state["workers"].values() if row["status"] != "terminal")
    stats = {"admission_results_deleted": 0, "local_policies_deleted": 0}
    for key, value in list(meta.items()):
        if isinstance(key, tuple) and key[0] == "admission_result":
            if _expired_result(state, sessions, busy, key, value, cutoff):
                del meta[key]
                stats["admission_results_deleted"] += 1
            elif isinstance(value, dict) and value.get("_settled_at") is None:
                value["_settled_at"] = now
        elif isinstance(key, str) and key.startswith(RECEIPT_PREFIX):
            if _expired_policy(sessions, busy, key, value, cutoff):
                del meta[key]
                stats["local_policies_deleted"] += 1
    staged.scope.setdefault("state_meta", {})["last_state_meta_ttl_prune"] = str(now)
    return stats


def prune_batch(
    staged,
    now: float,
    *,
    cursor: StateMetaPruneCursor | None = None,
    batch_size: int = 200,
) -> StateMetaPruneProgress:
    """Bounded resumable batch prune matching SQLite's ``prune_expired_state_meta_batch`` contract."""
    state = staged.authority
    meta = state["meta"]
    sessions = staged.scope.get("sessions", {})
    cutoff = now - RETRY_HORIZON_S
    limit = max(1, int(batch_size))
    busy = {row["target_session_id"] for row in state["admissions"].values() if row["status"] != "terminal"}
    busy.update(row["session_id"] for row in state["workers"].values() if row["status"] != "terminal")

    phase = cursor.phase if cursor is not None else "results"
    after_key = cursor.after_key if cursor is not None else ""
    processed = 0
    results_deleted = 0
    results_stamped = 0
    policies_deleted = 0

    result_keys = sorted(
        (k for k in meta if isinstance(k, tuple) and k[0] == "admission_result"),
        key=lambda k: k[1],
    )
    policy_keys = sorted(k for k in meta if isinstance(k, str) and k.startswith(RECEIPT_PREFIX))

    if phase == "results":
        for key in result_keys:
            if after_key and key[1] <= after_key:
                continue
            after_key = key[1]
            processed += 1
            value = meta[key]
            if _expired_result(state, sessions, busy, key, value, cutoff):
                del meta[key]
                results_deleted += 1
            elif isinstance(value, dict) and value.get("_settled_at") is None:
                value["_settled_at"] = now
                results_stamped += 1
            if processed >= limit:
                rem_res = sum(1 for k in result_keys if k[1] > after_key)
                return StateMetaPruneProgress(
                    completed=False,
                    processed=processed,
                    remaining=rem_res + len(policy_keys),
                    admission_results_deleted=results_deleted,
                    admission_results_stamped=results_stamped,
                    local_policies_deleted=policies_deleted,
                    next_cursor=StateMetaPruneCursor(phase="results", after_key=after_key),
                )
        phase = "policies"
        after_key = ""

    if phase == "policies":
        for key in policy_keys:
            if after_key and key <= after_key:
                continue
            after_key = key
            processed += 1
            if _expired_policy(sessions, busy, key, meta[key], cutoff):
                del meta[key]
                policies_deleted += 1
            if processed >= limit:
                rem_pol = sum(1 for k in policy_keys if k > after_key)
                return StateMetaPruneProgress(
                    completed=False,
                    processed=processed,
                    remaining=rem_pol,
                    admission_results_deleted=results_deleted,
                    admission_results_stamped=results_stamped,
                    local_policies_deleted=policies_deleted,
                    next_cursor=StateMetaPruneCursor(phase="policies", after_key=after_key),
                )

    staged.scope.setdefault("state_meta", {})["last_state_meta_ttl_prune"] = str(now)
    return StateMetaPruneProgress(
        completed=True,
        processed=processed,
        remaining=0,
        admission_results_deleted=results_deleted,
        admission_results_stamped=results_stamped,
        local_policies_deleted=policies_deleted,
        next_cursor=None,
    )
