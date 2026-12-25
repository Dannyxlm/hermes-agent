"""The durable receipt of an identified ``prompt.submit`` on the legacy bridge.

A phone that loses the connection mid-send resends the same message under the same ``submission_id``. The receipt
makes that safe: it is claimed before anything of the prompt is looked at, so a resend finds it and reads what became
of the first copy, and never starts a second turn. Its states:

* ``accepting``: this process is deciding. A refusal before anything was written deletes the row, so the same id can
  be sent again.
* ``forwarded``: the prompt went to the gateway that owns the chat. Only that owner's ledger can say what became of
  it; this backend never runs it itself, not even once the chat is idle.
* ``accepted``: a turn runs it, or it waits in a queue. The stored answer is the answer to every resend.
* ``refused``: nothing ran, and the sender had already been told ``pending``, so the reason is kept for it to read.
* ``interrupted``: the process died, or lost the owner, with the outcome unproven. Never rerun automatically.

A row whose writer is gone is settled from durable evidence only: an admission in the owner's ledger, or a queued
input this backend handed to a turn. A saved user message proves neither.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import Any

from gateway.owner_identity import host_owner_subject
from gateway.session_identity import authenticated_principal_digest, is_authenticated_identity
from hermes_cli.input_sanitize import sanitize_user_prompt_text
from persistence.authority.runtime import SubmissionKey
from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
from tui_gateway.submission_gate import ReplyGate
from tui_gateway.turn_marker import _writer_identity, marker_writer_state

logger = logging.getLogger(__name__)

#: How long a lost owner's ledger is asked before silence means the prompt never reached it. A frame the owner had
#: already read is still handled after the socket drops.
FORWARD_GRACE_S = 60.0
#: How often a resend rereads a receipt another process is writing. This process's own writes wake it at once.
_FOREIGN_POLL_S = 0.5
_UNSETTLED = ("accepting", "forwarded")
_LOCAL_PRINCIPAL = "local-owner"

#: Opens the store that holds the receipt, for one call.
Store = Callable[[], AbstractContextManager[Any]]

_current: ContextVar[Submission | None] = ContextVar("prompt_submission", default=None)
_changed = threading.Condition()
_changes = 0
#: The submissions this process still works on. A row it wrote and no longer works on has no other writer. A claim and
#: its entry here appear together under ``_claiming``.
_active: dict[SubmissionKey, Submission] = {}
_claiming = threading.Lock()
#: Outcomes the store refused to save; the next reader saves them.
_unsaved: dict[SubmissionKey, dict[str, Any]] = {}


def receipt_principal(transport: Any) -> str:
    """The sender a receipt belongs to, from the identity the socket's upgrade minted, never from the request."""
    identity = getattr(transport, "auth_identity", None)
    if isinstance(identity, dict) and is_authenticated_identity(identity):
        return authenticated_principal_digest(identity)
    return _LOCAL_PRINCIPAL


def content_digest(text: Any, operation_ids: Any) -> str:
    """What makes two sends the same message: the text as it would be stored, and the uploads in their order."""
    canonical = sanitize_user_prompt_text(text) if isinstance(text, str) else text
    return hashlib.sha256(json.dumps([canonical, list(operation_ids or [])], sort_keys=True).encode()).hexdigest()


@functools.cache
def _boot_id(pid: int) -> str:
    started = _writer_identity().get("writer_start_time")
    return f"{pid}:{'' if started is None else started}:{uuid.uuid4().hex}"


def boot_id() -> str:
    """This process, as receipts name their writer: pid and start time, so a recycled pid is not mistaken for it."""
    return _boot_id(os.getpid())


def _writer_gone(writer: str) -> bool:
    """Whether the process that wrote a receipt can no longer finish it. Unknown counts as still running."""
    if writer == boot_id():
        return True  # the caller has checked that this process no longer works on it
    pid, _, rest = writer.partition(":")
    started = rest.partition(":")[0]
    if not pid.isdecimal():
        return True
    entry = {"writer_pid": int(pid), **({"writer_start_time": float(started)} if started else {})}
    return marker_writer_state(entry) == "dead"


def current() -> Submission | None:
    """The identified submission this thread is handling. A turn's own thread starts from a copy of the handler's
    context; what it submits later is another prompt, so the copy does not count."""
    submission = _current.get()
    return submission if submission is not None and submission.thread == threading.get_ident() else None


def note_dispatch(result: dict[str, Any]) -> None:
    """The current submission's turn is about to start and ``result`` is its answer."""
    if (submission := current()) is not None:
        submission.accept(result)


def name_queued(envelope: dict[str, Any]) -> None:
    """Keep the current submission's id on the queue envelope its text landed in. A merged envelope carries the id of
    every send it holds; the list is replaced, not extended, because a rolled-back queue shares the old one."""
    if (submission := current()) is not None:
        envelope["_submission_ids"] = [*envelope.get("_submission_ids", ()), submission.submission_id]


def dispatched(response: dict[str, Any]) -> bool:
    """Whether a ``prompt.submit`` answer proves that a turn or a queue took the prompt. ``pending`` proves nothing."""
    return response.get("result", {}).get("status") in ("streaming", "queued", "steered", "redirected")


def _lineage(persistence, session_id: str) -> tuple[str, ...]:
    return tuple(persistence.lineage.lineage(session_id)) or (session_id,)


def _notify() -> None:
    global _changes
    with _changed:
        _changes += 1
        _changed.notify_all()


class Submission:
    """One identified prompt this process is handling, from its claim to its outcome."""

    def __init__(self, key: SubmissionKey, session_id: str, gate: ReplyGate, store: Store):
        self.key, self.session_id, self.gate, self.store = key, session_id, gate, store
        self.accepted: dict[str, Any] | None = None
        self.thread: int | None = None
        #: The sender was, or is about to be, told ``pending``: a refusal must stay readable. Guards the handover
        #: between the submit handler, which stops waiting, and the owner relay, which goes on.
        self.lock = threading.Lock()
        self.detached = False

    @property
    def submission_id(self) -> str:
        return self.key.submission_id

    def detach(self, outcome: Future) -> bool:
        """Stop waiting for the owner's ``outcome``; its relay settles the receipt when it comes. False: it is here."""
        with self.lock:
            self.detached = not outcome.done()
            return self.detached

    def _update(self, changes: dict[str, Any], expected: tuple[str, ...]) -> dict[str, Any] | None:
        with self.store() as persistence:
            return persistence.runtime.update_submission(self.key, changes, expected=expected, writer_boot_id=boot_id())

    def _settle(self, changes: dict[str, Any], expected: tuple[str, ...] = _UNSETTLED) -> None:
        try:
            self._update(changes, expected)
        except (*STORE_FAILURES, AuthorityRefusal, OSError):
            logger.warning("receipt of submission %s could not be saved", self.submission_id, exc_info=True)
            _unsaved[self.key] = changes
        _notify()

    def forwarding(self, target: str) -> None:
        """Record the owner before the prompt is sent to it. A failure raises: without the record, nothing is sent."""
        stored = self._update({"state": "forwarded", "route_owner_id": host_owner_subject(),
                               "route_target_session_id": target}, ("accepting",))
        if stored is None or stored["state"] != "forwarded":
            raise RuntimeError("the submission receipt is no longer this send's")
        self.gate.mark("route")

    def accept(self, result: dict[str, Any]) -> None:
        """Record that a turn or a queue has the prompt. Called before a local turn starts, and once more with the
        final answer, which changes nothing."""
        if self.accepted is not None:
            return
        self.accepted = {key: value for key, value in result.items() if key != "submission_id"}
        self._settle({"state": "accepted", "result": self.accepted, "admission_id": result.get("admission_id"),
                      "user_message_id": result.get("user_row_id")})
        self.gate.mark("commit")

    def refuse(self, error: dict[str, Any]) -> None:
        """Nothing ran and nothing will: free the id, or keep the reason for a sender that was told ``pending``."""
        refused = {"state": "refused", "result": {"error": error}}
        if self.detached or not self.gate.take_outcome():
            self._settle(refused)
            return
        try:
            with self.store() as persistence:
                persistence.runtime.release_submission(self.key, writer_boot_id=boot_id())
        except (*STORE_FAILURES, AuthorityRefusal, OSError):
            logger.warning("receipt of submission %s could not be released", self.submission_id, exc_info=True)
            _unsaved[self.key] = refused
        _notify()

    def interrupt(self) -> None:
        """The outcome cannot be proven, or the accepted turn could not be started."""
        self._settle({"state": "interrupted"}, (*_UNSETTLED, "accepted"))

    @contextmanager
    def handling(self):
        """Make this the thread's current submission until the handler is done with it."""
        self.thread = threading.get_ident()
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)
            self.thread = None
            with self.lock:
                if not self.detached:
                    self.end()

    def end(self) -> None:
        """This process stops working on it."""
        _active.pop(self.key, None)
        _notify()


def claim(store: Store, key: SubmissionKey, session_id: str, digest: str, operation_ids: list[str],
          gate: ReplyGate) -> tuple[dict[str, Any], Submission | None]:
    """The receipt of ``key``, and the submission to run when this call created it."""
    with store() as persistence, _claiming:
        row, created = persistence.runtime.claim_submission(key, {
            "session_id": session_id, "lineage_root_id": _lineage(persistence, session_id)[0],
            "content_digest": digest, "staged_op_ids": operation_ids, "state": "accepting",
            "writer_boot_id": boot_id()})
        if not created:
            return row, None
        _unsaved.pop(key, None)
        submission = _active[key] = Submission(key, session_id, gate, store)
        return row, submission


def _in_hand(key: SubmissionKey) -> bool:
    """Whether this process still works on ``key``, a claim being made right now included."""
    with _claiming:
        return key in _active


def _owner_admission(persistence, row: dict[str, Any]):
    """The owner's durable admission of this submission, in any segment of the chat."""
    for session_id in dict.fromkeys(filter(None, (row["route_target_session_id"], row["session_id"]))):
        admission = persistence.admissions.find_in_lineage(
            principal_id=row["route_owner_id"] or host_owner_subject(), session_id=session_id,
            request_id=row["submission_id"])
        if admission is not None:
            return admission
    return None


def _live_sessions() -> dict[str, Any]:
    from tui_gateway import server
    return getattr(server, "_sessions", {})


def _local_receipt_classifier():
    from tui_gateway.local_queue_receipts import classify_receipt
    live = _live_sessions()
    return lambda receipt: classify_receipt(receipt, live)


def _evidence(persistence, row: dict[str, Any]) -> dict[str, Any] | None:
    """The accepted answer that durable records prove for ``row``."""
    if (admission := _owner_admission(persistence, row)) is not None:
        return {"status": "queued", "admission_id": admission.admission_id, "forwarded": True}
    if row["route_owner_id"]:
        return None
    for receipt in persistence.runtime.reconcile_local_receipts(row["session_id"], _local_receipt_classifier()):
        if row["submission_id"] in receipt.get("submission_ids", ()) and (
                receipt["status"] == "transferred"
                or (receipt["status"] == "terminal" and receipt.get("reason") != "backend_restart")):
            return {"status": "queued", "input_id": receipt["input_id"]}
    return None


def _queued_input_cancelled_by_restart(persistence, row: dict[str, Any]) -> bool:
    """True when an accepted locally-queued submission was cancelled by its writer dying before dispatch."""
    result = row.get("result") or {}
    input_id = result.get("input_id")
    if not input_id or row.get("admission_id") or row["writer_boot_id"] == boot_id():
        return False
    for receipt in persistence.runtime.reconcile_local_receipts(row["session_id"], _local_receipt_classifier()):
        if receipt.get("input_id") == input_id or row["submission_id"] in receipt.get("submission_ids", ()):
            return receipt.get("status") == "terminal" and receipt.get("reason") == "backend_restart"
    return False


def resolve(persistence, key: SubmissionKey) -> dict[str, Any] | None:
    """The receipt of ``key`` as it stands now, settled first when its writer is gone."""
    runtime = persistence.runtime
    row = runtime.submission(key)
    if row is None or _in_hand(key):
        return row
    if (changes := _unsaved.get(key)) is not None:
        row = runtime.update_submission(key, changes, expected=_UNSETTLED)
        _unsaved.pop(key, None)
        return row
    if row["state"] == "accepted" and _queued_input_cancelled_by_restart(persistence, row):
        return runtime.update_submission(key, {"state": "interrupted"}, expected=("accepted",),
                                         writer_boot_id=row["writer_boot_id"])
    lost_owner = row["state"] == "interrupted" and row["route_owner_id"]
    if row["state"] not in _UNSETTLED and not lost_owner:
        return row
    if (result := _evidence(persistence, row)) is not None:
        return runtime.update_submission(
            key, {"state": "accepted", "result": result, "admission_id": result.get("admission_id")},
            expected=(row["state"],))
    if lost_owner or not _writer_gone(row["writer_boot_id"]):
        return row
    if row["state"] == "forwarded" and time.time() - row["updated_at"] < FORWARD_GRACE_S:
        return row
    return runtime.update_submission(key, {"state": "interrupted"}, expected=(row["state"],),
                                     writer_boot_id=row["writer_boot_id"])


def await_outcome(store: Store, key: SubmissionKey, gate: ReplyGate) -> dict[str, Any] | None:
    """:func:`resolve`, waiting for an unsettled receipt until ``gate``'s answer is due."""
    while True:
        seen = _changes
        with store() as persistence:
            row = resolve(persistence, key)
        remaining = gate.remaining()
        if row is None or row["state"] not in _UNSETTLED or not remaining:
            return row
        with _changed:
            _changed.wait_for(lambda: _changes != seen, min(remaining, _FOREIGN_POLL_S))


def same_lineage(persistence, row: dict[str, Any], session_id: str) -> bool:
    """Whether *session_id* belongs to the same compression lineage as *row*."""
    if session_id == row["session_id"]:
        return True
    lineage = _lineage(persistence, session_id)
    return row["session_id"] in lineage or row["lineage_root_id"] == lineage[0]


def owned_by(persistence, row: dict[str, Any], session_id: str | None, same_owner: Callable[[str], bool]) -> bool:
    """Whether the asking sender may read ``row``: its chat still belongs to them, and ``session_id``, when they name
    one, is a segment of that chat."""
    stored = persistence.sessions.get(row["session_id"])
    if stored is not None and stored.user_id and not same_owner(stored.user_id):
        return False
    if session_id is None:
        return True
    return same_lineage(persistence, row, session_id)


def public_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """``row`` as ``prompt.submission_receipt`` answers it."""
    result = row["result"] or {}
    error = result.get("error") or {}
    return {"submission_id": row["submission_id"],
            "status": "pending" if row["state"] in _UNSETTLED else row["state"],
            "session_id": row["route_target_session_id"] or row["session_id"],
            "admission_id": row["admission_id"],
            "input_id": result.get("input_id"),
            "user_message_id": row["user_message_id"],
            "error_code": error.get("code"), "error_message": error.get("message")}
