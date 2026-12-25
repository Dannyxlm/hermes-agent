# ty: ignore[unresolved-reference]  -- bodies run on server.py's globals (bind_module)
"""``prompt.submit`` and the receipt of an identified one (``prompt.submission_receipt``).

The submit itself lives in ``methods_prompt``; this module decides whether it runs. Bodies are rebound onto
server.py's globals at install time (``method_ctx.bind_module``), so they reference server.py globals bare.
"""

from __future__ import annotations

import contextlib

from persistence.core.errors import STORE_FAILURES as _STORE_FAILURES
from tui_gateway.submission_gate import (
    bound as _bound_gate, current as _current_gate, is_open as _submission_queued,
)
from tui_gateway.submission_receipts import (
    await_outcome as _await_submission, claim as _claim_submission, content_digest as _content_digest,
    owned_by as _submission_owned_by, public_receipt as _public_submission_receipt, receipt_principal as _receipt_principal,
    resolve as _resolve_submission, same_lineage as _submission_same_lineage,
)

from .method_ctx import HandlerRegistry, bind_module
from .methods_prompt import _accept_submit
from .prompt_attachments import _peer_principal

_registry = HandlerRegistry()
method = _registry.method

_MAX_SUBMISSION_ID = 128


def _takes_submission_ids(transport) -> bool:
    """Allow-list: only phone clients (``HermesMobile/<digits>`` -> ``client == "phone"``) and
    in-process callers (``transport is None``) use the legacy bridge's identified-submit protocol.
    Desktop (stable or pre-release channels), stdio TUI, and unlabeled WebSocket peers keep the
    ``4000`` unknown-param refusal they rely on."""
    return transport is None or getattr(transport, "client", None) == "phone"


def _submission_id_problem(submission_id, transport) -> str | None:
    if not _takes_submission_ids(transport):
        return "invalid params for prompt.submit: submission_id: this backend does not take it from this client"
    if not isinstance(submission_id, str) or not 0 < len(submission_id) <= _MAX_SUBMISSION_ID or not submission_id.isprintable():
        return f"invalid params for prompt.submit: submission_id: 1 to {_MAX_SUBMISSION_ID} printable characters expected"
    return None


def _submission_home(session: dict | None, profile) -> str | None:
    """The profile home whose store holds the receipt (None: the launch profile): the live session's, else the
    requested profile's, else the one the connection is bound to."""
    from tui_gateway.ws_legacy_fallback import connection_profile_home
    if session is not None:
        return session.get("profile_home")
    home = _profile_home(profile) if profile else connection_profile_home()
    return None if home is None else str(home)


@contextlib.contextmanager
def _submission_store(home: str | None):
    """The store of ``home`` for one call. Raises the storage family's refusal when it cannot be opened."""
    from persistence.core.errors import StoreUnavailable
    with _session_db({"profile_home": home}) as db, _persistence_for(db) as persistence:
        if persistence is None:
            raise StoreUnavailable("session storage is unavailable")
        yield persistence


def _submission_key(principal: str, home: str | None, submission_id: str):
    from persistence.authority.runtime import SubmissionKey  # classes are not published onto server's globals
    from persistence_assembly import profile_scope
    return SubmissionKey(principal, profile_scope(home=Path(home or _hermes_home)).name, submission_id)


def _submission_answer(rid, row: dict) -> dict:
    """The answer a resend gets from the receipt of the first copy."""
    submission_id = row["submission_id"]
    if row["state"] == "accepted":
        return _ok(rid, {**row["result"], "submission_id": submission_id})
    if row["state"] == "refused":
        error = row["result"]["error"]
        return _err(rid, error["code"], error["message"], error.get("data"))
    return _ok(rid, {"status": "interrupted" if row["state"] == "interrupted" else "pending",
                     "submission_id": submission_id})


def _submission_conflict(rid, submission_id: str) -> dict:
    return _err(rid, 4020, "This submission_id already belongs to a message with other text or attachments. "
                "Nothing was sent.", {"reason": "refused_conflict", "submission_id": submission_id})


@method("prompt.submit")
def _(rid, params: dict) -> dict:
    submission_id, transport = params.get("submission_id"), current_transport()
    if submission_id is None:
        return _accept_submit(rid, params)
    if (problem := _submission_id_problem(submission_id, transport)) is not None:
        return _err(rid, 4000, problem)
    gate = _current_gate()
    if gate is not None:
        return _submit_identified(rid, params, gate)
    from tui_gateway.submission_gate import ReplyGate
    gate = ReplyGate(_receipt_principal(transport), submission_id)  # no socket lane made one: in-process callers
    with _bound_gate(gate):
        try:
            return _submit_identified(rid, params, gate)
        finally:
            gate.finish()


def _submit_identified(rid, params: dict, gate) -> dict:
    gate.mark("handler")
    try:
        answer, submission = _claim_or_answer(rid, params, gate)
    except _STORE_FAILURES as exc:
        logger.warning("prompt.submit: submission receipt unavailable: %s", exc, exc_info=True)
        return _err(rid, 5071, "Session storage is unavailable, so this message was not sent. Send it again.")
    return answer if submission is None else _run_submission(rid, params, submission)


def _claim_or_answer(rid, params: dict, gate) -> tuple:
    """``(None, submission)`` when this call must run the prompt, else ``(answer, None)``."""
    session = _sessions.get(params.get("session_id") or "")
    home = _submission_home(session, params.get("profile"))
    key = _submission_key(gate.principal, home, gate.submission_id)
    operation_ids = params.get("attachment_operation_ids") or []
    digest = _content_digest(params.get("text", ""), operation_ids)

    def store():
        return _submission_store(home)

    while True:
        if session is not None:
            row, submission = _claim_submission(store, key, _submit_row_target_key(session), digest, operation_ids, gate)
            gate.mark("receipt_claim")
            if submission is not None:
                return None, submission
        else:  # the runtime is gone; what it did with the first copy is not
            with store() as persistence:
                row = persistence.runtime.submission(key)
            if row is None:
                return _sess_nowait(params, rid)[1], None
        if row["content_digest"] != digest:
            return _submission_conflict(rid, gate.submission_id), None
        if session is not None:
            target_key = _submit_row_target_key(session)
            with store() as persistence:
                if not _submission_same_lineage(persistence, row, target_key):
                    return _submission_conflict(rid, gate.submission_id), None
        if (row := _await_submission(store, key, gate)) is not None:
            return _submission_answer(rid, row), None
        # The first copy was refused and its receipt released: this one takes its place.


def _run_submission(rid, params: dict, submission) -> dict:
    """Run the submit this process has claimed, and record what came of it."""
    from hermes_cli.config_backend import ConfigBackendUnavailable, ConfigIgnoredError
    with submission.handling():
        try:
            response = _accept_submit(rid, params)
        except (ProfileUnavailableError, SessionNotOwned, ConfigBackendUnavailable, ConfigIgnoredError) as exc:
            submission.refuse({"code": 4090, "message": str(exc)})  # each is raised before anything is written
            raise
        except BaseException:
            submission.interrupt()
            raise
        return _settle_submission(rid, submission, response)


def _settle_submission(rid, submission, response: dict) -> dict:
    submission_id = submission.submission_id
    if submission.accepted is None and (error := response.get("error")) is not None:
        data = error.get("data") or {}
        if data.get("reason") == SESSION_OWNER_UNCONFIRMED:  # the receipt keeps asking the owner's ledger
            return _ok(rid, {"status": "pending", "submission_id": submission_id})
        if data.get("delivery_uncertain"):
            submission.interrupt()
            return _ok(rid, {"status": "interrupted", "submission_id": submission_id})
        submission.refuse(error)
        return response
    # An error after the turn started (its attachment receipt could not be saved) does not take the message back.
    result = submission.accepted if "error" in response else response["result"]
    submission.accept(result)
    return _ok(rid, {**result, "submission_id": submission_id})


@method("prompt.submission_receipt")
def _(rid, params: dict) -> dict:
    submission_id, transport = params.get("submission_id"), current_transport()
    if not isinstance(submission_id, str) or not submission_id:
        return _err(rid, 4002, "submission_id is required")
    asked = params.get("session_id") or None
    session = _sessions.get(asked) if asked else None
    home = _submission_home(session, params.get("profile"))
    principal, row = _receipt_principal(transport), None
    try:
        if home is None or (Path(home) / "state.db").is_file():  # asking creates no store
            with _submission_store(home) as persistence:
                row = _resolve_submission(persistence, _submission_key(principal, home, submission_id))
                if row is not None and not _submission_owned_by(
                        persistence, row, asked if session is None else _submit_row_target_key(session),
                        lambda owner: _sender_owns(_peer_principal(transport), owner)):
                    row = None
    except _STORE_FAILURES as exc:
        return _err(rid, 5071, f"The receipt could not be read: {exc}")
    if row is not None:
        return _ok(rid, _public_submission_receipt(row))
    return _ok(rid, {"submission_id": submission_id,
                     "status": "pending" if _submission_queued(principal, submission_id) else "not_found"})


def _sender_owns(peer: str | None, owner: str) -> bool:
    from gateway.owner_identity import owners_agree
    return peer is None or owners_agree(owner, peer)


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
