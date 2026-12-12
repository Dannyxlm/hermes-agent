"""Reference implementation of ``SessionRuntimeRepository`` in memory, every verb implemented.

The verbs live in ``runtime_meta`` (epoch, picks, policy refresh, viewer closes, retirement reads, the ledger-gated ends) and ``mutation`` (``prepare_mutation``, ``mutate``), with the command handlers in ``mutation_commands`` and the guards and local snapshot in ``mutation_guards``. Every public method runs under the backend-wide lock, so a verb is one atomic step. The local policy receipt and history-control bindings are the binding reference's own stored values, so both repositories read one store.

Reference limits: ``mutate`` with ``Reset``, ``Branch`` or ``Compress`` runs its fences and then refuses ``CapabilityUnsupported`` (see ``mutation_commands``); the rewind receipt's ``target_message`` is the reference's replay projection of the row.
"""

from __future__ import annotations

import copy
from typing import Any, Mapping

from .._authority import AuthorityState, authority_state, record_retirement
from ..backend import register_repository
from .mutation import RECEIPT_FAILPOINT, MutationMixin
from .runtime_meta import RuntimeMetaMixin

__all__ = ["RECEIPT_FAILPOINT", "InMemorySessionRuntimeRepository"]


class InMemorySessionRuntimeRepository(MutationMixin, RuntimeMetaMixin):
    """See ``persistence.authority.runtime.SessionRuntimeRepository`` for the contract each method implements."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def _state(self) -> AuthorityState:
        return authority_state(self._backend, self._backend.scope)

    def _tables(self) -> dict[str, Any]:
        return self._backend.scope_store(self._backend.scope)

    def accept_local_receipt(self, receipt):
        with self._state().transaction() as staged:
            key = (receipt["session_id"], receipt["input_id"])
            staged.scope.setdefault("queue_receipts", {})[key] = copy.deepcopy(receipt)

    def settle_local_receipt(self, updated):
        with self._state().transaction() as staged:
            key = (updated["session_id"], updated["input_id"])
            receipts = staged.scope.setdefault("queue_receipts", {})
            if key not in receipts:
                return copy.deepcopy(updated)
            if receipts[key]["status"] != "terminal":
                receipts[key] = copy.deepcopy(updated)
            return copy.deepcopy(receipts[key])

    def reconcile_local_receipts(self, session_id, classify):
        family = set(self._backend.lineage.lineage(session_id)) or {session_id}
        with self._state().transaction() as staged:
            result = []
            for (sid, _), row in staged.scope.get("queue_receipts", {}).items():
                if sid not in family:
                    continue
                view = copy.deepcopy(row)
                owner = classify(view)
                if owner == "unsettled" and view["status"] not in {"terminal", "unknown"}:
                    view.update(status="unknown", outcome=None, reason="terminal_receipt_unsaved")
                if owner == "lost" and row["status"] in {"queued", "transferred"}:
                    if row["status"] == "queued":
                        row.update(status="terminal", outcome="cancelled", reason="backend_restart")
                    else:
                        row.update(status="unknown", outcome=None, reason="backend_restart_after_dispatch")
                    view = copy.deepcopy(row)
                result.append(view)
            return result

    def blocking_ledger_entry(self, session_key):
        state = self._state().snapshot
        priority = {"unknown": 0, "started": 1, "running": 1, "registered": 2}
        choices = []
        for order, (table, field) in enumerate((("admissions", "target_session_id"), ("workers", "session_id"))):
            for row in state[table].values():
                if row[field] == session_key and row["status"] != "terminal":
                    choices.append((priority.get(row["status"], 3), order, row.get("seq", 0), row))
        if not choices:
            return None, None
        _, worker, _, winner = min(choices, key=lambda choice: choice[:3])
        return winner["status"], None if worker else winner["admission_id"]

    # ── fixture seeding seams ─────────────────────────────────────────────────

    def seed_local_receipt(self, session_id: str, receipt: Mapping[str, Any]) -> None:
        """Store ``receipt`` where the binding reference keeps a local policy receipt."""
        from .bindings import _RECEIPT_PREFIX

        with self._state().transaction() as staged:
            staged.authority["meta"][_RECEIPT_PREFIX + session_id] = copy.deepcopy(dict(receipt))

    def seed_retirement(self, session_id: str, *, expires: bool = False) -> None:
        """Record the retirement marker of ``session_id`` alone; ``expires`` makes it a sweep's marker."""
        with self._state().transaction() as staged:
            record_retirement(staged.authority, session_id, expires=expires)


register_repository("runtime", InMemorySessionRuntimeRepository, {"authority_fences": True})
