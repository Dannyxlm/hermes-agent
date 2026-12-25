"""``SessionRuntimeRepository`` on SQLite: the store-wide epoch, the receipted mutations, the deferred and chat picks,
the frozen-policy refresh, the viewer closes, the retirement reads and the ledger-gated ends.

Each verb converts its typed parameters to its body's arguments, runs one body (one transaction) inside
``refused`` and converts the result to the contract record. The bodies live in ``_mutation``, ``_runtime_ends``,
``_runtime_guards``, ``_runtime_picks`` and ``_runtime_retirement``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from persistence.authority.admissions import GateRefusal
from persistence.authority.bindings import api_generation_id, generation_request_id, local_session_id, room_session_id
from persistence.authority.runtime import (
    ApiGenerations,
    ChatPickParams,
    DeferredPick,
    DeleteFootprint,
    GenerationChain,
    GenerationPick,
    GenerationRow,
    HistoryWrite,
    LocalSnapshot,
    MutationCommand,
    MutationOutcome,
    PinnedIdentity,
    PreparedMutation,
    RoomGenerations,
    SessionRuntimeState,
    StoredDeferredPick,
    SubmissionKey,
)
from persistence.authority.vocabulary import OwnerRule
from persistence.core.identity import SessionId

from .._backend import SQLiteStore, register_repository
from . import _local_receipts, _mutation, _runtime_ends, _runtime_guards, _runtime_picks, _runtime_retirement, _submission_receipts
from ._runtime import refused

__all__ = ["SQLiteSessionRuntimeRepository"]


def _derive(chain: GenerationChain):
    """The id of each generation of ``chain`` (the contract package's pure derivations)."""
    if isinstance(chain, ApiGenerations):
        return lambda n: str(api_generation_id(chain.session_id, n))
    if isinstance(chain, RoomGenerations):
        return lambda n: str(room_session_id(chain.identity, n))
    return lambda n: str(local_session_id(chain.profile_id, chain.principal_id, generation_request_id(chain.base_request_id, n)))


def _mutation_call(command: MutationCommand) -> dict[str, Any]:
    """The ``operation`` and ``payload`` of ``command`` as the mutation body takes them; anything else is left for the
    payload check to refuse."""
    payload = getattr(command, "payload", None)
    return {"operation": getattr(command, "operation", None), "payload": payload() if callable(payload) else None}


def _legacy_prepared(prepared: PreparedMutation | None) -> dict[str, Any] | None:
    """The prepared commit as the mutation body takes it: the snapshot under ``snapshot`` beside the prepared values."""
    if prepared is None:
        return None
    snapshot = prepared.snapshot
    return {"snapshot": {"receipt": snapshot.receipt, "target": snapshot.target, "target_revision": snapshot.target_revision},
            **prepared.values}


def _chat_params(params: ChatPickParams) -> dict[str, Any]:
    return {"request_id": params.request_id, "operation": params.operation, "payload": dict(params.payload),
            "expected_revision": params.expected_revision, "expected_generation": params.expected_generation}


class SQLiteSessionRuntimeRepository:
    """The runtime authority of the bound profile's ``state.db``."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    # Writes

    def accept_local_receipt(self, receipt: dict[str, Any]) -> None:
        _local_receipts.accept(self._store.holder(), receipt)

    def settle_local_receipt(self, updated: dict[str, Any]) -> dict[str, Any]:
        return _local_receipts.settle(self._store.holder(), updated)

    def reconcile_local_receipts(
        self, session_id: str, classify: Callable[[dict[str, Any]], Literal["live", "lost", "unsettled"]],
    ) -> list[dict[str, Any]]:
        return _local_receipts.reconcile(self._store.holder(), session_id, classify)

    def claim_submission(self, key: SubmissionKey, fields: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        with refused():
            return _submission_receipts.claim(self._store.holder(), key, fields)

    def update_submission(self, key: SubmissionKey, changes: Mapping[str, Any], *, expected: tuple[str, ...],
                          writer_boot_id: str | None = None) -> dict[str, Any] | None:
        with refused():
            return _submission_receipts.update(self._store.holder(), key, changes, expected=expected,
                                               writer_boot_id=writer_boot_id)

    def release_submission(self, key: SubmissionKey, *, writer_boot_id: str) -> bool:
        with refused():
            return _submission_receipts.release(self._store.holder(), key, writer_boot_id=writer_boot_id)

    def begin_epoch(self, *, instance_id: str) -> int:
        with refused():
            return _runtime_ends.begin_runtime_epoch(self._store.holder(), instance_id=instance_id)

    def prepare_mutation(self, epoch: int, *, principal_id: str, session_id: str, request_id: str, expected_revision: int,
                         command: MutationCommand, expected_generation: int | None = None,
                         live_guard: GateRefusal | None = None) -> LocalSnapshot | MutationOutcome:
        holder = self._store.holder()
        with refused(holder, session_id):
            result, _gone, replayed = _mutation.mutate_runtime_session(
                holder, epoch=epoch, principal_id=principal_id, session_id=session_id, request_id=request_id,
                expected_revision=expected_revision, expected_generation=expected_generation, live_guard=live_guard,
                prepare_only=True, **_mutation_call(command))
        if replayed:
            return MutationOutcome(result=result, replayed=True, gone=None)
        snapshot = result["snapshot"]
        return LocalSnapshot(receipt=snapshot["receipt"], target=snapshot["target"], target_revision=snapshot["target_revision"])

    def mutate(self, epoch: int, *, principal_id: str, session_id: str, request_id: str, expected_revision: int,
               command: MutationCommand, expected_generation: int | None = None, live_guard: GateRefusal | None = None,
               history: HistoryWrite | None = None, prepared: PreparedMutation | None = None,
               media_root: str | None = None, owner: OwnerRule | None) -> MutationOutcome:
        holder = self._store.holder()
        with refused(holder, session_id):
            result, gone, replayed = _mutation.mutate_runtime_session(
                holder, epoch=epoch, principal_id=principal_id, session_id=session_id, request_id=request_id,
                expected_revision=expected_revision, expected_generation=expected_generation, live_guard=live_guard,
                history=history, prepared=_legacy_prepared(prepared), media_root=media_root, owner=owner,
                profile_dir=self._store.scope.profile_dir, profile_id=self._store.scope.name,
                **_mutation_call(command))
        return MutationOutcome(result=result, replayed=replayed, gone=gone)

    def defer_model_pick(self, epoch: int, *, key: str, digest: str, session_id: str, pick: DeferredPick) -> dict[str, Any]:
        with refused():
            return _runtime_picks.defer_pick(
                self._store.holder(), epoch=epoch, key=key, digest=digest, session_id=session_id,
                operation=pick.operation, principal_id=pick.principal_id, request_id=pick.request_id,
                payload=dict(pick.payload), shown=pick.shown)

    def forget_deferred_pick(self, session_id: str, *, stored: str) -> None:
        with refused():
            _runtime_picks.forget_deferred_pick(self._store.holder(), session_id, stored)

    def mark_deferred_pick_asked(self, session_id: str, *, stored: str, confirm: str) -> None:
        with refused():
            _runtime_picks.mark_deferred_pick_asked(self._store.holder(), session_id, stored, confirm)

    def replace_deferred_pick(self, session_id: str, *, stored: str, pick: Mapping[str, Any]) -> str:
        with refused():
            return _runtime_picks.replace_deferred_pick(self._store.holder(), session_id, stored, dict(pick))

    def commit_chat_pick(self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams, result: Mapping[str, Any]) -> dict[str, Any]:
        with refused():
            return _runtime_picks.commit_chat_pick(self._store.holder(), epoch=epoch, key=key, digest=digest,
                                                   session_id=session_id, params=_chat_params(params), result=dict(result))

    def commit_refreshed_policy(self, epoch: int, *, session_id: str, old: Mapping[str, Any], new: Mapping[str, Any], generation: int) -> int:
        with refused():
            return _runtime_picks.commit_refreshed_policy(self._store.holder(), epoch=epoch, session_id=session_id,
                                                          old=dict(old), new=dict(new), generation=generation)

    def store_viewer_close(self, epoch: int, *, session_id: str, record: str) -> None:
        with refused():
            _runtime_ends._persist_close(self._store.holder(), epoch=epoch, session_id=session_id, record=record)

    def forget_viewer_close(self, epoch: int, *, session_id: str, record: str) -> bool:
        with refused():
            return _runtime_ends.forget_persisted_close(self._store.holder(), epoch=epoch, session_id=session_id, record=record)

    def disarm_settled_for_ask(self, session_id: str) -> list[str]:
        """Clear ``settled`` and ``settle_after_run`` across ``session_id``'s lineage when a human ask opens."""
        from ._settle import disarm_settled_on_ask_holder
        with refused():
            return disarm_settled_on_ask_holder(self._store.holder(), session_id)

    def reopen_settled_on_submit(
        self, session_id: str, *, principal_id: str = "", request_id: str = "",
    ) -> list[str]:
        """Auto-unsettle ``session_id``'s lineage on a non-automation submit (R6 / KTD6)."""
        from ._settle import disarm_settled_on_ask_holder, should_reopen_settled_admission
        if not should_reopen_settled_admission(principal_id=principal_id, request_id=request_id):
            return []
        with refused():
            return disarm_settled_on_ask_holder(self._store.holder(), session_id)

    def inbox_read_all(self, marker_key: str, *, limit: int = 200) -> list[str]:
        """Atomically mark every currently unread non-settled inbox row within *limit* read."""
        from ._inbox_batch import inbox_read_all
        with refused():
            return inbox_read_all(self._store.holder(), marker_key, limit=limit)

    def inbox_settle(
        self,
        marker_key: str,
        *,
        session_id: str | None = None,
        mode: str | None = None,
        limit: int = 200,
        live_busy_check=None,
        session_ids: set[str] | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Atomically settle one marked inbox item or all read idle ask-free inbox items (``mode='read'``)."""
        from ._inbox_batch import inbox_settle
        with refused():
            return inbox_settle(
                self._store.holder(), marker_key, session_id=session_id, mode=mode,
                limit=limit, live_busy_check=live_busy_check, session_ids=session_ids,
            )

    def inbox_unsettle(
        self,
        marker_key: str,
        session_ids: list[str],
        *,
        restore_unread_ids: set[str] | None = None,
    ) -> list[str]:
        """Validate inbox markers on every ID and atomically restore settled=0 (+ optional unread watermarks)."""
        from ._inbox_batch import inbox_unsettle
        with refused():
            return inbox_unsettle(
                self._store.holder(), marker_key, session_ids, restore_unread_ids=restore_unread_ids,
            )

    def inbox_running_chat_ids(self, session_ids: list[str]) -> set[str]:
        """Return the subset of *session_ids* with an active admission, worker execution, or live turn lease."""
        from ._inbox_chat_batch import inbox_running_chat_ids
        with refused():
            return inbox_running_chat_ids(self._store.holder(), session_ids)

    def inbox_mark_chats_read(self, session_ids: list[str], *, read: bool = True) -> list[str]:
        """Atomically update ``last_read_at`` watermarks across every requested chat's compression lineage."""
        from ._inbox_chat_batch import inbox_mark_chats_read
        with refused():
            return inbox_mark_chats_read(self._store.holder(), session_ids, read=read)

    def inbox_settle_chats(
        self,
        session_ids: list[str],
        *,
        require_read: bool = False,
        skip_pinned: bool = False,
        single: bool = False,
        live_busy_check=None,
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """Atomically settle authorized user chats for Unified Inbox."""
        from ._inbox_chat_batch import inbox_settle_chats
        with refused():
            return inbox_settle_chats(
                self._store.holder(), session_ids, require_read=require_read,
                skip_pinned=skip_pinned, single=single, live_busy_check=live_busy_check,
            )

    def inbox_unsettle_chats(
        self,
        session_ids: list[str],
        *,
        restore_unread_ids: set[str] | None = None,
        restore_pinned_ids: set[str] | None = None,
    ) -> list[str]:
        """Atomically restore settled=0 (and optional unread watermarks / pins) on authorized chats."""
        from ._inbox_chat_batch import inbox_unsettle_chats
        with refused():
            return inbox_unsettle_chats(
                self._store.holder(),
                session_ids,
                restore_unread_ids=restore_unread_ids,
                restore_pinned_ids=restore_pinned_ids,
            )

    def forget_finished_viewer_closes(self, epoch: int) -> int:
        with refused():
            return _runtime_ends.forget_finished_closes(self._store.holder(), epoch=epoch)

    def end_unless_ledger_busy(self, session_id: str, *, session_key: str | None, end_reason: str) -> bool:
        with refused():
            return _runtime_ends._end_unless_ledger_busy(self._store.holder(), session_id, session_key, end_reason)

    def end_after_settlement(self, epoch: int, *, session_id: str, admission_id: str, generation: int, admission_epoch: int, reason: str) -> bool:
        with refused():
            return _runtime_ends.finalize_webhook(self._store.holder(), epoch=epoch, session_id=session_id,
                                                  admission_id=admission_id, generation=generation,
                                                  admission_epoch=admission_epoch, reason=reason)

    # Reads

    def submission(self, key: SubmissionKey) -> dict[str, Any] | None:
        with refused():
            return _submission_receipts.get(self._store.holder(), key)

    def current_epoch(self) -> int | None:
        with refused():
            return _runtime_ends.current_epoch(self._store.holder())

    def has_mutation_receipt(self, principal_id: str, session_id: str, request_id: str) -> bool:
        with refused():
            return _runtime_retirement.has_mutation_receipt(self._store.holder(), principal_id, session_id, request_id)

    def deferred_pick(self, session_id: str) -> StoredDeferredPick | None:
        with refused():
            stored = _runtime_picks.deferred_pick(self._store.holder(), session_id)
        return None if stored is None else StoredDeferredPick(pick=json.loads(stored), stored=stored)

    def prepare_chat_pick(self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams) -> dict[str, Any] | SessionRuntimeState:
        with refused():
            prepared = _runtime_picks.prepare_chat_pick(self._store.holder(), epoch=epoch, key=key, digest=digest,
                                                        session_id=session_id, params=_chat_params(params))
        if "receipt" in prepared:
            return prepared["receipt"]
        row = prepared["row"]
        return SessionRuntimeState(revision=row["runtime_revision"], generation=row["runtime_generation"])

    def policy_picks(self, session_id: str) -> set[str]:
        with refused():
            return _runtime_picks.policy_picks(self._store.holder(), session_id)

    def retired_session(self, session_id: str) -> bool:
        with refused():
            return _runtime_retirement.retired_session(self._store.holder(), session_id)

    def first_generation(self, chain: GenerationChain, *, pinned: PinnedIdentity | None = None, start: int = 0) -> GenerationPick:
        with refused():
            generation, sid, row = _runtime_retirement.first_generation(
                self._store.holder(), _derive(chain),
                pinned=None if pinned is None else (pinned.principal_id, pinned.request_id), start=start)
        return GenerationPick(generation=generation, session_id=sid,
                              row=None if row is None else GenerationRow(title=row[0], source=row[1], archived=bool(row[2])))

    def expiring_retirements(self, session_ids: Sequence[str]) -> set[str]:
        with refused():
            return _runtime_retirement.expiring_retirements(self._store.holder(), session_ids)

    def viewer_close(self, session_id: str) -> str | None:
        with refused():
            return _runtime_ends.stored_close(self._store.holder(), session_id)

    def viewer_closes(self) -> list[tuple[str, str]]:
        with refused():
            return sorted(_runtime_ends.stored_closes(self._store.holder()))

    def blocking_ledger_entry(self, session_key: str) -> tuple[str | None, str | None]:
        with refused(), self._store.holder()._read_ctx() as conn:
            row = conn.execute("""SELECT status,admission_id FROM (
                SELECT status,admission_id,seq FROM session_admissions WHERE target_session_id=? AND status!='terminal'
                UNION ALL SELECT status,NULL,0 FROM worker_executions WHERE session_id=? AND status!='terminal'
                ) ORDER BY CASE status WHEN 'unknown' THEN 0 WHEN 'started' THEN 1 WHEN 'running' THEN 1
                    WHEN 'registered' THEN 2 ELSE 3 END, admission_id IS NULL, seq LIMIT 1""",
                (session_key, session_key)).fetchone()
        return (row[0], row[1]) if row is not None else (None, None)

    def pending_ledger_status(self, session_key: str) -> str | None:
        with refused():
            return _runtime_ends.pending_ledger_status(self._store.holder(), session_key)

    def delete_footprint(self, session_id: SessionId, owner: OwnerRule | None) -> DeleteFootprint:
        with refused():
            targets, children = _runtime_guards.delete_footprint(self._store.holder(), session_id, owner)
        return DeleteFootprint(targets=tuple(SessionId(sid) for sid in targets),
                               children=tuple(SessionId(sid) for sid in children))


register_repository("runtime", SQLiteSessionRuntimeRepository, {"authority_fences": True})
