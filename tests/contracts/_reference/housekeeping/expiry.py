"""Apply the runtime retention window to the reference backend's in-memory records."""

from persistence.authority.vocabulary import RETRY_HORIZON_S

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
