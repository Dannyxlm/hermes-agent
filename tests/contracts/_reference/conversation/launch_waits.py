"""Thread waits of the reference: the steps the admission verbs run inside their own staged write, and the session repository's wait verbs. ``launches`` is the scope's ``work_launches`` table, ``admissions`` the authority's admission rows."""

from __future__ import annotations

import json
import time
from typing import Any, Mapping, Optional, Protocol, Sequence

from persistence import JsonValue, SessionId
from persistence.conversation.sessions import LaunchWait, ReleasedWaits
from persistence.core.errors import AuthorityRefusal
from session_rules.launches import WAIT_LIMIT_S, is_brief, short_title

from .._authority import authority_state
from ..backend import InMemoryStore

_STOP_FENCE = "thread.stop_fence."
_WAIT_FIELDS = ("root_admission_id", "continuation_admission_id", "awaited_at", "released_at", "release_reason")


def waits(tables: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [row for row in tables.get("work_launches", {}).values() if row.get("root_admission_id")]


def _under(tables: Mapping[str, Any], root: str) -> list[dict[str, Any]]:
    return [row for row in waits(tables) if row["root_admission_id"] == root]


def _release(row: dict[str, Any], reason: str, link: Optional[str] = None) -> None:
    row.update(awaited=False, released_at=time.time(), release_reason=reason, continuation_admission_id=link)


def _completion_ids(principal_id: str, request_id: str, payload: Mapping[str, Any]) -> set[str]:
    if not principal_id.startswith("automation:"):
        return set()
    found = set()
    for identity in (payload.get("local_automation_v1") or {}).get("identities") or [request_id]:
        try:
            parts = json.loads(identity)
        except ValueError:
            continue
        if isinstance(parts, list) and parts[0] == "completion":
            found.add("process:" + parts[1])
    return found


def link_continuation(tables: Mapping[str, Any], row: Mapping[str, Any], folded_id: Optional[str]) -> None:
    ids = _completion_ids(row["principal_id"], row["request_id"], row["payload"])
    owned = [wait for wait in waits(tables) if wait["launch_id"] in ids]
    fresh = [wait for wait in owned if wait["awaited"]]
    if folded_id is not None:
        carried = any(wait["continuation_admission_id"] == folded_id for wait in owned)
        if carried != bool(fresh) or (owned and not fresh):
            raise AuthorityRefusal("stale_generation")
    if owned and not fresh and len(owned) == len(ids):
        raise AuthorityRefusal("wait_released")
    for wait in fresh:
        _release(wait, "admitted", row["admission_id"])
    for wait in waits(tables):
        if folded_id is not None and wait["continuation_admission_id"] == folded_id:
            wait["continuation_admission_id"] = row["admission_id"]


def root_of(tables: Mapping[str, Any], admissions: Mapping[str, Any], row: Mapping[str, Any]) -> Optional[str]:
    if not row["principal_id"].startswith("automation:"):
        return None
    roots = [admissions[wait["root_admission_id"]] for wait in waits(tables)
             if wait["continuation_admission_id"] == row["admission_id"] and wait["release_reason"] == "admitted"
             and wait["root_admission_id"] in admissions]
    return max(roots, key=lambda root: root["seq"])["admission_id"] if roots else None


def _alive(root: Mapping[str, Any]) -> bool:
    return root["status"] != "terminal" or root["outcome"] == "completed"


def end_root(tables: Mapping[str, Any], admissions: dict[str, Any], root_id: str) -> tuple[str, ...]:
    """The rule for a brief that ended without completing: cancel its queued follow-ups, hand its running waits on, release the rest."""
    under = _under(tables, root_id)
    if not under or root_id not in admissions:
        return ()
    cancelled = []
    for wait in under:
        turn = admissions.get(wait["continuation_admission_id"])
        if turn is None or turn["status"] != "queued" or wait["release_reason"] != "admitted":
            continue
        shared = any(other["continuation_admission_id"] == turn["admission_id"] and other["root_admission_id"] != root_id
                     and _alive(admissions[other["root_admission_id"]]) for other in waits(tables))
        if not shared:
            turn.update(status="terminal", outcome="cancelled")
            cancelled.append(turn)
    session = admissions[root_id]["target_session_id"]
    heirs = [row for row in admissions.values() if row["target_session_id"] == session and row["status"] == "queued" and is_brief(row["request_id"])]
    for wait in under:
        if not wait["awaited"]:
            continue
        if heirs and wait.get("terminal_cause") is None:
            wait["root_admission_id"] = min(heirs, key=lambda row: row["seq"])["admission_id"]
        else:
            _release(wait, "root_ended")
    return tuple(row["admission_id"] for row in sorted(cancelled, key=lambda row: row["seq"]))


def adopt_waits(tables: Mapping[str, Any], admissions: Mapping[str, Any], row: Mapping[str, Any]) -> None:
    for wait in waits(tables):
        root = admissions.get(wait["root_admission_id"])
        if (root is not None and root["target_session_id"] == row["target_session_id"] and wait["release_reason"] == "root_ended"
                and wait["continuation_admission_id"] is None and wait.get("terminal_cause") is None and wait["awaited_at"] > time.time() - WAIT_LIMIT_S):
            wait.update(awaited=True, root_admission_id=row["admission_id"], released_at=None, release_reason=None)


def clear_stop_fence(tables: Mapping[str, Any], admission_id: str) -> None:
    tables.get("state_meta", {}).pop(_STOP_FENCE + admission_id, None)


def cancelled_follow_ups(tables: Mapping[str, Any], admissions: Mapping[str, Any], root_id: str) -> tuple[str, ...]:
    if root_id not in admissions or _alive(admissions[root_id]):
        return ()
    turns = [admissions.get(wait["continuation_admission_id"]) for wait in _under(tables, root_id) if wait["release_reason"] == "admitted"]
    ended = {row["admission_id"]: row for row in turns if row is not None and row["outcome"] == "cancelled"}
    return tuple(row["admission_id"] for row in sorted(ended.values(), key=lambda row: row["seq"]))


def _wait(row: Mapping[str, Any], admissions: Mapping[str, Any]) -> LaunchWait:
    root = admissions.get(row["root_admission_id"])
    return LaunchWait(
        launch_id=row["launch_id"], process_id=row.get("backend_ref"), title=row.get("title"), awaited=row["awaited"],
        finished_at=row.get("finished_at"), session_id=root["target_session_id"] if root else None, **{name: row[name] for name in _WAIT_FIELDS})


class _Host(Protocol):
    _backend: InMemoryStore


class LaunchWaits:
    def arm_wait(self: _Host, launch: Mapping[str, JsonValue], *, root_admission_id: str, cap: int) -> bool:
        with authority_state(self._backend, self._backend.scope).transaction() as staged:
            admissions = staged.authority["admissions"]
            root = admissions.get(root_admission_id)
            if root is None:
                raise AuthorityRefusal("root_not_here")
            under = _under(staged.scope, root_admission_id)
            linked = {wait["continuation_admission_id"] for wait in under} - {None}
            follow_ups = {wait["continuation_admission_id"] for wait in under if wait["release_reason"] == "admitted"}
            running = [turn for turn in (root_admission_id, *follow_ups) if turn in admissions and admissions[turn]["status"] == "started"]
            if not running:
                raise AuthorityRefusal("turn_ended")
            launches = staged.scope.setdefault("work_launches", {})
            fields = {**launch, "title": short_title(launch.get("title"))}
            row = launches.setdefault(launch["launch_id"], {**fields, "awaited": False, "created_at": time.time(), **dict.fromkeys(_WAIT_FIELDS)})
            if any(row.get(name) != value for name, value in fields.items()):
                raise AuthorityRefusal("launch_conflict")
            if row.get("terminal_cause") is not None:
                raise AuthorityRefusal("already_finished")
            stopped = any(_STOP_FENCE + turn in staged.scope.get("state_meta", {}) for turn in running)
            if stopped:
                row.update(root_admission_id=root_admission_id, awaited_at=time.time())
                _release(row, "stopped")
            elif row["awaited"]:
                return row["root_admission_id"] == root_admission_id
            elif sum(wait["awaited"] for wait in under) + len(linked) >= cap:
                raise AuthorityRefusal("follow_up_cap")
            else:
                row.update(dict.fromkeys(_WAIT_FIELDS), awaited=True, root_admission_id=root_admission_id, awaited_at=time.time())
        if stopped:
            raise AuthorityRefusal("turn_ended", detail="stopped")
        return True

    def release_wait(self: _Host, launch_id: str, reason: str, *, consumer: Optional[str] = None) -> Optional[str]:
        with authority_state(self._backend, self._backend.scope).transaction() as staged:
            admissions = staged.authority["admissions"]
            row = staged.scope.get("work_launches", {}).get(launch_id)
            if row is None or not row.get("awaited"):
                return None
            root, turn = admissions.get(row["root_admission_id"]), admissions.get(consumer)
            linked = (root is not None and turn is not None and turn is not root and not is_brief(turn["request_id"])
                      and reason in ("admitted", "consumed") and turn["seq"] > root["seq"])
            _release(row, reason, consumer if linked else None)
            return root["target_session_id"] if root else ""

    def release_thread_waits(self: _Host, session_ids: Sequence[SessionId], *, epoch: int) -> ReleasedWaits:
        state = authority_state(self._backend, self._backend.scope)
        with state.transaction() as staged:
            state.require_epoch(staged.authority, epoch)
            admissions, ids = staged.authority["admissions"], set(session_ids)
            mine = [wait for wait in waits(staged.scope) if admissions.get(wait["root_admission_id"], {}).get("target_session_id") in ids]
            owed = [wait for wait in mine if wait["awaited"] or (
                wait["release_reason"] in ("stopped", "root_ended") and wait.get("terminal_cause") is None)]
            fences = staged.scope.setdefault("state_meta", {})
            fences.update({_STOP_FENCE + key: "1" for key, turn in admissions.items() if turn["target_session_id"] in ids and turn["status"] == "started"})
            roots = {wait["root_admission_id"]: None for wait in owed if wait["awaited"]}
            queued = {}
            for wait in mine:
                turn = admissions.get(wait["continuation_admission_id"])
                if turn is not None and turn["status"] == "queued" and wait["release_reason"] == "admitted":
                    queued[turn["admission_id"]] = turn
                    roots[wait["root_admission_id"]] = None
            for turn in queued.values():
                turn.update(status="terminal", outcome="cancelled")
            for wait in owed:
                if wait["release_reason"] != "stopped":
                    _release(wait, "stopped")
            return ReleasedWaits(
                processes=[{"launch_id": wait["launch_id"], "process_id": wait.get("backend_ref"), "title": wait.get("title")} for wait in owed],
                cancelled_follow_ups=sorted(queued, key=lambda turn: queued[turn]["seq"]), roots=list(roots))

    def open_waits(self: _Host) -> Sequence[LaunchWait]:
        store, admissions = _committed(self)
        return [_wait(row, admissions) for row in sorted(waits(store), key=lambda row: row["awaited_at"]) if row["awaited"]]

    def get_wait(self: _Host, launch_id: str) -> Optional[LaunchWait]:
        store, admissions = _committed(self)
        return next((_wait(row, admissions) for row in waits(store) if row["launch_id"] == launch_id), None)

    def stale_process_launches(self: _Host, *, before: float) -> Sequence[str]:
        store, _ = _committed(self)
        return [key for key, row in store.get("work_launches", {}).items()
                if key.startswith("process:") and row.get("terminal_cause") is None and not row.get("awaited") and row.get("created_at", before) < before]


def _committed(host: _Host) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    store = host._backend
    return store.scope_store(store.scope), authority_state(store, store.scope).snapshot["admissions"]
