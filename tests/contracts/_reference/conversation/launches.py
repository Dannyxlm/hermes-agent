"""Launch records in the same scope and serialized verb as the child session write."""

from __future__ import annotations

import time
from typing import Any, Mapping, Optional, Protocol

from persistence import JsonValue, ProfileScope, SessionId
from persistence.conversation.sessions import NewSession, SessionLineageKind
from session_rules.launches import TERMINAL_CAUSES, short_title

from ..backend import InMemoryStore


def launches(store) -> dict[str, dict[str, Any]]:
    return store.scope_store(store.scope).setdefault("work_launches", {})


def thread_origins(store) -> dict[str, str]:
    parents: dict[str, str] = {}
    for key, row in store.scope_store(store.scope).get("work_launches", {}).items():
        sid = row.get("child_session_id")
        parent = row["launcher_session_id"]
        if not isinstance(sid, str) or not sid or not isinstance(parent, str) or not parent.strip():
            continue
        if key.startswith("thread:") and row["child_profile"] == (store.owner_profile or "default"):
            parents.setdefault(sid, parent)
    return parents


def stage_launch(store, child_id, fields):
    """Validate identity and binding before creating a child. A failed create publishes neither insert."""
    key = fields["launch_id"]
    previous = launches(store).get(key)
    row = dict(fields, child_session_id=child_id)
    for name in ("title", "batch_name"):
        row[name] = short_title(row.get(name))
    if not key or not row["child_profile"] or not row["launcher_profile"]:
        raise ValueError("invalid launch")
    if previous is not None:
        if any(previous.get(name) != value for name, value in row.items()):
            raise ValueError("launch identity conflict")
        if previous.get("terminal_cause") != "owner_restart":
            row["terminal_cause"] = previous.get("terminal_cause")
    return row


class _ReservationHost(Protocol):
    """The session repository provides the bound store and the session creation verb."""

    _backend: InMemoryStore

    def _table(self, scope: ProfileScope) -> dict[str, dict[str, Any]]: ...

    def create(self, spec: NewSession) -> SessionId: ...


class LaunchReservations:
    def reserve_background(
        self: _ReservationHost, *, parent_session_id: SessionId, child_session_id: SessionId, title: str,
        source: str, fallback_profile: Optional[str] = None,
    ) -> str:
        store = self._backend
        parent = self._table(store.scope).get(parent_session_id, {})
        profile = parent.get("profile_name") or fallback_profile or store.owner_profile or "default"
        lid = "background:" + child_session_id
        row = stage_launch(store, child_session_id, dict(
            launch_id=lid, kind="background", launcher_profile=profile, launcher_session_id=parent_session_id,
            child_profile=profile, title=title, backend_ref=child_session_id,
        ))
        self.create(NewSession(child_session_id, source, profile_name=profile))
        launches(store)[lid] = row
        return lid

    def reserve_helper(
        self: _ReservationHost, *, parent_session_id: SessionId, child_session_id: SessionId, metadata: Mapping[str, JsonValue],
    ) -> None:
        store = self._backend
        parent = self._table(store.scope).get(parent_session_id, {})
        profile = parent.get("profile_name") or store.owner_profile
        row = stage_launch(store, child_session_id, dict(
            **metadata, kind="helper", launcher_profile=profile, launcher_session_id=parent_session_id,
            child_profile=profile,
        ))
        self.create(NewSession(child_session_id, "subagent", profile_name=profile, parent_session_id=parent_session_id,
                               lineage_kind=SessionLineageKind.DELEGATE))
        launches(store)[row["launch_id"]] = row

    def finish_launch(self: _ReservationHost, launch_id: str, terminal_cause: str) -> None:
        if terminal_cause not in TERMINAL_CAUSES:
            raise ValueError("invalid terminal cause")
        row = launches(self._backend).get(launch_id)
        if row is not None and row.get("terminal_cause") in (None, "unknown"):
            row["terminal_cause"] = terminal_cause
            row.setdefault("finished_at", time.time())

    def thread_launch(self: _ReservationHost, launch_id: str) -> Optional[Mapping[str, Optional[str]]]:
        store = self._backend
        row = store.scope_store(store.scope).get("work_launches", {}).get(launch_id)
        if row is None:
            return None
        return {name: row[name] for name in ("child_session_id", "launcher_profile", "launcher_session_id")}
