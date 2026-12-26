"""Server→client JSON-RPC requests: the backend asks the renderer a question and waits for the
response frame carrying the same ``id``.

JSON-RPC is peer-to-peer; this is the backend's half. Every "ask the renderer" bridge (clarify,
approval, sudo, secret, vault prompts, desktop GUI reads, MCP setup consent, the tour) is one
:func:`send` (blocking) or :func:`send_async` (queue-backed approvals) and one response frame from
the client — no paired ``*.request`` notification / ``*.respond`` method, no per-kind ``*.expire``.

Ids are ``srq-<12 hex>``: strings never collide with client-minted integer ids, and the random
part keeps a compute-host child's requests distinct from the parent's when both reach one socket.
A request that times out or is cancelled (interrupt, session close, shutdown) emits ONE
``request.cancel {id, method, reason}`` notification so every renderer tears the card down the
same way. An answered request emits it once with reason ``resolved`` so other attached clients
dismiss the card. A response for an id that is no longer open is dropped — the wait already returned.

Reconnect: unanswered requests are returned as ``open_requests`` by ``session.resume`` /
``session.activate`` / ``session.events.since`` (:func:`open_requests`); the shared TypeScript
channel re-delivers them as if they had just arrived, so the notification replay ring never
has to carry "a question still waiting for an answer".
Vault preview operations are live-only: their script payload is discarded after
dispatch and is never included in these reconnect snapshots.

Batch clarify keeps per-question locks (``clarify.lock`` → :func:`lock_answer`): answers stay
editable until every question is locked, locked answers survive a timeout, and the last lock
resolves the request with the full answer set.

Window-owned bridges (``preview.read`` / ``preview.act`` / ``terminal.read`` / ``window.read`` /
``tour``) are answered only by the window showing the session; every other attached window declines
with :data:`NOT_SHOWN_CODE`. A decline does not settle the request — the owner may still answer — until
every answering client attached to the session has declined; then the request resolves with
:data:`NOT_SHOWN_MESSAGE` at once instead of the agent waiting out the deadline (#119333).

Capability: a client says once per connection that it answers server→client requests
(``client.capabilities {server_requests: true}`` → :func:`advertise`). A WebSocket client that never
did is a build older than this half of the protocol — it drops the frame silently and the agent
would wait the full deadline (clarify's 300s) for nothing — so :func:`send` / :func:`send_async`
return the same ``None`` an error response produces without writing the frame (#112548).
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from collections.abc import Iterable
from typing import Any, Callable

from approval.clarify_batch import settle_batch

logger = logging.getLogger(__name__)


class ServerRequest:
    __slots__ = (
        "answered",
        "created_at",
        "deadline_monotonic",
        "declined",
        "error",
        "event",
        "expires_at",
        "id",
        "locked",
        "method",
        "on_result",
        "params",
        "profile_home",
        "qids",
        "replayable",
        "result",
        "revision",
        "sid",
        "timeout_seconds",
        "transport",
        "withdrawn",
        "writing",
    )

    def __init__(self, sid: str, method: str, params: dict, *, qids: list[str] | None = None,
                 on_result: Callable[[dict | None], None] | None = None,
                 timeout: float | None = None, deadline_monotonic: float | None = None,
                 created_at: float | None = None) -> None:
        self.id = f"srq-{uuid.uuid4().hex[:12]}"
        self.sid = sid
        self.method = method
        self.params = dict(params)
        self.replayable = can_replay_request(method, params)
        self.event = threading.Event()
        self.result: dict | None = None
        self.error: dict | None = None
        self.answered = False
        from hermes_constants import get_hermes_home
        from pathlib import Path
        self.profile_home = str(Path(get_hermes_home()).resolve())
        self.created_at = time.time() if created_at is None else created_at
        self.timeout_seconds = timeout
        self.deadline_monotonic = (deadline_monotonic if deadline_monotonic is not None else
                                   time.monotonic() + timeout if timeout is not None else None)
        self.expires_at = self.created_at + timeout if timeout is not None else None
        self.revision = 1
        # Batch clarify: question ids still to lock, and the answers locked so far.
        self.qids = list(qids) if qids else ([q["qid"] for q in params.get("questions", [])] or None if method == "clarify" else None)
        self.locked: dict[str, str | None] = {}
        self.on_result = on_result
        # Client transports that answered NOT_SHOWN_CODE (no window there shows this session).
        self.declined: set = set()
        # Set = the frame goes to this one client socket and only a response from it settles the request.
        self.transport: Any = None
        # Published but frame not yet written; a cancel in that gap parks its reason in ``withdrawn`` for _register.
        self.writing = False
        self.withdrawn: str | None = None

    def frame(self) -> dict:
        return {"jsonrpc": "2.0", "id": self.id, "method": self.method,
                "params": self.wire_params()}

    def wire_params(self) -> dict:
        from .human_input import SECURE_METHODS, approval_quick_once, safe_params
        params = safe_params(self.method, self.params) if self.method in SECURE_METHODS else self.params
        if self.method == "approval":
            params = {**params, "quick_once": approval_quick_once(params), "risk": params.get("risk", "unknown")}
            params.pop("scoped_approval_response", None)
            if self.expires_at is not None:
                params["scoped_approval_response"] = 1
        return {**params, "session_id": self.sid, "created_at": self.created_at,
                "expires_at": self.expires_at, "timeout_seconds": self.timeout_seconds,
                "server_time": time.time(), "request_epoch": inbox_epoch(), "request_revision": self.revision}

    def expired(self) -> bool:
        return self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic

    def snapshot(self) -> dict:
        """``open_requests`` entry: the request as sent, plus the batch answers locked so far so a
        reconnecting client restores its ✓ state."""
        params = self.wire_params()
        if self.locked:
            params["answers"] = dict(self.locked)
        return {"id": self.id, "method": self.method, "params": params}


_lock = threading.Lock()
_open: dict[str, ServerRequest] = {}
# Bounded metadata-only reconciliation caches, never answer values or value digests.
_terminal: dict[str, dict] = {}
_receipts: dict[tuple, dict] = {}
_MAX_RECEIPTS = 4096
_preview_openers: dict[str, str] = {}
_preview_owners: dict[tuple[str, str], Any] = {}
_preview_pins: dict[str, Any] = {}


def preview_request_transport(frame: dict, transport: Any = None) -> Any:
    """Bind vault follow-ups to the window that opened the target; retain no script."""
    params = frame.get("params") or {}
    if frame.get("method") != "preview.act" or params.get("action") != "vault":
        return transport
    vault = params.get("vault") or {}
    rid, sid = frame["id"], str(params.get("session_id") or "")
    with _lock:
        if vault.get("operation") == "open":
            _preview_openers[rid] = sid
        else:
            key = (sid, str(vault.get("target") or ""))
            transport = transport if transport is not None else _preview_owners.get(key)
            if transport is None:
                raise ValueError("Preview window is no longer available")
            if len(_preview_pins) >= _MAX_RECEIPTS:
                raise ValueError("Too many pending preview requests")
            _preview_pins[rid] = transport
            if vault.get("operation") == "close":
                _preview_owners.pop(key, None)
        while len(_preview_openers) > _MAX_RECEIPTS:
            _preview_openers.pop(next(iter(_preview_openers)))
    return transport


def preview_response_allowed(frame: dict, transport: Any) -> bool:
    with _lock:
        return frame.get("id") not in _preview_pins or _preview_pins[frame["id"]] is transport


def remember_preview_response(frame: dict, transport: Any) -> None:
    """Capture only a successful open's opaque target and answering transport."""
    result = frame.get("result")
    if transport is None or not isinstance(result, dict):
        return
    value = result.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return
    if not isinstance(value, dict) or value.get("success") is not True or not isinstance(value.get("target"), str):
        return
    with _lock:
        sid = _preview_openers.pop(str(frame.get("id") or ""), None)
        if sid is not None:
            _preview_owners[(sid, value["target"])] = transport
            while len(_preview_owners) > _MAX_RECEIPTS:
                _preview_owners.pop(next(iter(_preview_owners)))


def forget_preview_request(rid: str) -> Any:
    with _lock:
        _preview_openers.pop(rid, None)
        return _preview_pins.pop(rid, None)


def can_replay_request(method: str, params: dict) -> bool:
    """Secure page scripts belong only to the original live request, never a resume; nor does any ``device.*``
    request (only the declaring socket may answer it, and its stdin can carry file content)."""
    return not ((method == "preview.act" and params.get("action") == "vault") or method.startswith("device."))

# Frame sinks, bound by ``bind_sinks`` from server.py at import time (like the method_ctx split
# modules): importing server back from here would pick a different module object under the test
# fixtures that patch ``sys.modules`` around the server import.
_write: Callable[[dict], Any] = lambda frame: None
_emit: Callable[[str, str, dict], Any] = lambda event, sid, payload: None
# ``answerable(sid)``: False only when every client attached to the session is a build that never
# advertised handling server→client requests (session_transports.py::_session_client_answers_requests).
_answerable: Callable[[str], bool] = lambda sid: True
# ``clients(sid)``: the attached client transports that answer server→client requests — the set whose
# unanimous NOT_SHOWN_CODE decline settles a window-owned request (session_transports.py).
_clients: Callable[[str], list] = lambda sid: []

# Error code a client answers when none of its windows shows the request's session, and the refusal the
# tool reports once every attached client said so. Mirrored in apps/desktop server-requests.ts.
NOT_SHOWN_CODE = 4404
NOT_SHOWN_MESSAGE = ("No Hermes Desktop window is showing this chat, so its preview, terminal and tour are out "
                     "of reach. Ask the user to open this chat in the Desktop app, then retry.")

# Client transports that sent ``client.capabilities {server_requests: true}`` (identity set: StdioTransport
# has __slots__ and cannot be weak-referenced; ws.py forgets a peer on disconnect).
_answering_clients: set = set()

# ``listener(sid)`` runs when an Inbox-kind request (approval, clarify, input) opens or settles: the
# session change cursor and the Inbox silent-push hint follow attention that the session table never
# shows. Called outside the lock; a failing listener is logged and skipped.
_attention_listeners: list[Callable[[str], None]] = []


def add_attention_listener(listener: Callable[[str], None]) -> None:
    with _lock:
        if listener not in _attention_listeners:
            _attention_listeners.append(listener)


def remove_attention_listener(listener: Callable[[str], None]) -> None:
    with _lock:
        if listener in _attention_listeners:
            _attention_listeners.remove(listener)


def _attention_changed(req: ServerRequest) -> None:
    if req.method not in _INBOX_KINDS:
        return
    notify_attention_changed(req.sid)


def notify_attention_changed(sid: str) -> None:
    """Local and mirrored requests share one publication barrier, outside registry locks."""
    from tui_gateway import inbox_summaries

    with _lock:
        global _attention_generation
        _attention_generation += 1
        listeners = tuple(_attention_listeners)
    try:
        inbox_summaries.attention_changed(sid)
    except Exception:
        logger.warning("attention publication failed", exc_info=True)
    for listener in listeners:
        try:
            listener(sid)
        except Exception:
            logger.debug("attention listener failed", exc_info=True)


def bind_sinks(write_json: Callable[[dict], Any], emit: Callable[[str, str, dict], Any],
               answerable: Callable[[str], bool], clients: Callable[[str], list] | None = None) -> None:
    global _write, _emit, _answerable, _clients
    _write, _emit, _answerable = write_json, emit, answerable
    if clients is not None:
        _clients = clients


def advertise(transport: Any, server_requests: bool) -> None:
    """Record whether *transport*'s client answers server→client requests (``client.capabilities``)."""
    with _lock:
        if server_requests:
            _answering_clients.add(transport)
        else:
            _answering_clients.discard(transport)


def forget(transport: Any) -> None:
    """Drop a disconnected transport's advertisement."""
    with _lock:
        _answering_clients.discard(transport)
        for key, owner in list(_preview_owners.items()):
            if owner is transport:
                _preview_owners.pop(key)


def answers_requests(transport: Any) -> bool:
    with _lock:
        return transport in _answering_clients


def _unanswerable(method: str, sid: str) -> bool:
    if _answerable(sid):
        return False
    logger.info("server request %s for %s not sent: the attached client predates server→client requests "
                "(update the Hermes app)", method, sid)
    return True


def _emit_cancel(req: ServerRequest, reason: str) -> None:
    forget_preview_request(req.id)
    payload = {"id": req.id, "method": req.method, "reason": reason}
    if req.transport is not None:
        req.transport.write({"jsonrpc": "2.0", "method": "event", "params": {
            "type": "request.cancel", "session_id": req.sid, "payload": payload}})
    else:
        _emit("request.cancel", req.sid, payload)


def _stored_ids_for_runtime_sid(sid: str) -> set[str]:
    """Return *sid* plus stored ``session_key`` / ``agent.session_id`` mapped from ``tui_gateway.server._sessions``."""
    target_ids = {sid}
    server_mod = sys.modules.get("tui_gateway.server")
    if server_mod is not None:
        sessions_map = getattr(server_mod, "_sessions", None)
        if isinstance(sessions_map, dict):
            sess = sessions_map.get(sid)
            if isinstance(sess, dict):
                if sk := sess.get("session_key"):
                    target_ids.add(str(sk))
                if agent_sid := getattr(sess.get("agent"), "session_id", None):
                    target_ids.add(str(agent_sid))
    return target_ids


def _disarm_settled_for_human_request(req: ServerRequest) -> None:
    """Clear ``settled`` and ``settle_after_run`` when a human-answered sidecar request opens (off ``_lock``)."""
    from .human_input import HUMAN_METHODS

    if req.method not in HUMAN_METHODS or not req.sid or not req.profile_home:
        return
    try:
        from pathlib import Path
        db_path = Path(req.profile_home) / "state.db"
        if not db_path.exists():
            return
        target_ids = _stored_ids_for_runtime_sid(req.sid)
        from persistence_assembly import open_persistence, profile_scope
        store = open_persistence(profile_scope(home=Path(req.profile_home)))
        try:
            for sid in target_ids:
                store.runtime.disarm_settled_for_ask(sid)
        finally:
            store.close()
    except Exception:  # health: allow BLE001 -- best-effort disarm never breaks a request
        logger.debug("sidecar settled disarm on %s failed for %s", req.method, req.sid, exc_info=True)


def _register(req: ServerRequest) -> None:
    from tui_gateway.contracts import registry as contracts

    contract = contracts.SERVER_REQUESTS.get(req.method)
    if contract is None:
        raise RuntimeError(f"server request {req.method!r} has no contract in tui_gateway/contracts")
    from pydantic import ValidationError

    try:
        contract.params.model_validate({"session_id": req.sid, **req.params})
    except ValidationError:
        # Producer input can contain secure values: never echo validation details.
        raise ValueError("Invalid server request params") from None
    frame = req.frame()
    req.transport = preview_request_transport(frame, req.transport)
    if not req.replayable:
        # Build the immediate wire frame first; pending state keeps only correlation
        # and cancellation metadata, never the secret-bearing expression.
        req.params = {}
    with _lock:
        req.writing = True
        _open[req.id] = req
    _attention_changed(req)
    _disarm_settled_for_human_request(req)
    try:
        (req.transport.write if req.transport is not None else _write)(frame)
    finally:
        with _lock:
            req.writing = False
            withdrawn = req.withdrawn
    if withdrawn is not None:
        # cancel() landed between publish and write: its request.cancel must follow the frame, not precede it.
        _emit_cancel(req, withdrawn)


def send(method: str, sid: str, params: dict, *, timeout: float | None,
         qids: list[str] | None = None, transport: Any = None,
         error_type: Callable[[int, str], Exception] | None = None) -> dict | None:
    """Send one request and block for the response ``result`` (a dict).

    Returns ``None`` when the renderer never answered (timeout, cancel, or an error response — e.g.
    a client without a handler for ``method``). ``timeout`` semantics: None → wait until answered or
    cancelled, 0 → return immediately, > 0 → bounded wait. A batch (``qids``) that settled returns
    ``{"answers": <locked so far>, "outcome"}`` (``submitted`` / ``cancelled`` / ``timed_out``).
    ``transport`` pins a session-less request to the client socket that asked for it (an RPC handler
    calling back into its own caller's window): the frame goes only there, only its response settles
    it, and any error from it (a decline included) is a refusal. Pass ``error_type`` to raise
    that refusal with its code and message instead of returning ``None``.
    """
    if transport is None and _unanswerable(method, sid):
        return None
    req = ServerRequest(sid, method, params, qids=qids, timeout=timeout)
    req.transport = transport
    _register(req)
    try:
        req.event.wait(None if req.deadline_monotonic is None else max(0, req.deadline_monotonic - time.monotonic()))
    except BaseException:
        # The wait itself died (KeyboardInterrupt, SystemExit, injected error): withdraw the request
        # or it stays in _open forever — replayed to every reconnecting client and reported by
        # pending_kind() as a human still being waited on.
        with _lock:
            still_open = _open.pop(req.id, None) is req
            if still_open:
                _remember_terminal(req, "cancelled")
        if still_open:
            _attention_changed(req)
            _emit_cancel(req, "interrupted")
        raise
    with _lock:
        # The verdict is the state committed under the lock, never wait()'s return value: a
        # response frame can land after the deadline expires and before this removal, and
        # settlement (resolve_response / lock_answer / cancel) already popped it (#112548).
        timed_out = _open.pop(req.id, None) is req
        if timed_out:
            _remember_terminal(req, "expired")
        answered, result, locked = req.answered, req.result, dict(req.locked)
    if answered:
        return result
    if error_type is not None and req.error is not None:
        code = req.error.get("code")
        raise error_type(code if isinstance(code, int) else 0, str(req.error.get("message") or "refused"))
    if timed_out:
        _attention_changed(req)
        _emit_cancel(req, "timeout")
        if req.qids is not None:
            return settle_batch(locked, ended="timed_out")
    return None


def send_async(method: str, sid: str, params: dict, on_result: Callable[[dict | None], None], *,
               timeout: float | None = None, deadline_monotonic: float | None = None,
               created_at: float | None = None) -> Callable[[str], None]:
    """Send one request whose wait is owned elsewhere (the approval queue's own timeout). ``on_result``
    runs on the dispatching thread when the response lands. Returns ``settle(reason)``: call it when
    the underlying wait ends; if the request is still open it is withdrawn with ``request.cancel``."""
    if _unanswerable(method, sid):
        on_result(None)
        return lambda reason: None
    req = ServerRequest(sid, method, params, on_result=on_result, timeout=timeout,
                        deadline_monotonic=deadline_monotonic, created_at=created_at)
    _register(req)

    def settle(reason: str) -> None:
        with _lock:
            still_open = _open.pop(req.id, None) is not None
            if still_open:
                _remember_terminal(req, "expired" if reason == "timeout" else
                                   "already_resolved" if reason == "resolved" else "cancelled")
        if still_open:
            _attention_changed(req)
            _emit_cancel(req, reason)

    return settle


def _is_not_shown(frame: dict) -> bool:
    error = frame.get("error")
    return isinstance(error, dict) and error.get("code") == NOT_SHOWN_CODE


def _decline(rid: str, transport: Any, *, expected_sid: str | None = None,
             expected_method: str | None = None) -> bool:
    """One client's "no window here shows this session". Settles only once every answering client
    attached to the session declined: a bystander window must not beat the owner (#113348), and with
    no owner at all the agent gets the refusal now rather than at the deadline (#119333). A decline
    from an unknown transport (relayed, proxied) is recorded nowhere and the wait goes on."""
    with _lock:
        req = _open.get(rid)
    if req is None:
        logger.debug("server request %s: decline dropped, request no longer open", rid)
        return False
    clients = set(_clients(req.sid)) if transport is not None else set()
    with _lock:
        if _open.get(rid) is not req:
            return True  # settled meanwhile
        _check_owner(req, expected_sid, expected_method)
        if transport is not None:
            req.declined.add(transport)
        if not clients or not clients <= req.declined:
            return True
        _open.pop(rid, None)
        req.result = {"value": json.dumps({"success": False, "error": NOT_SHOWN_MESSAGE})}
        req.answered = True
        _remember_terminal(req, "cancelled")
    _attention_changed(req)
    if req.on_result is not None:
        req.on_result(req.result)
    req.event.set()
    return True


def _remember_terminal(req: ServerRequest, status: str, *, source: str = "") -> None:
    _terminal[req.id] = {"status": status, "session_id": req.sid, "method": req.method,
                         "profile_home": req.profile_home, "request_epoch": inbox_epoch(),
                         "request_revision": req.revision, "source": source}
    while len(_terminal) > _MAX_RECEIPTS:
        _terminal.pop(next(iter(_terminal)))


def resolved_source(rid: str) -> str:
    """Return 'mobile', 'desktop', or '' for a settled request id (metadata only)."""
    with _lock:
        entry = _terminal.get(rid)
        return str(entry.get("source") or "") if isinstance(entry, dict) else ""


def _consume(req: ServerRequest, result: dict | None, status: str, *, source: str = "") -> None:
    # Caller owns _lock. No callback or external IO under the registry lock.
    _open.pop(req.id, None)
    if req.qids is not None and status in ("expired", "cancelled"):
        result = settle_batch(req.locked, ended="timed_out" if status == "expired" else "cancelled")
    req.result = result
    req.answered = status == "accepted" or (req.qids is not None and result is not None)
    _remember_terminal(req, "outcome_unknown" if status == "accepted" and req.on_result else status, source=source)


def _deliver(req: ServerRequest, status: str, *, source: str = "") -> str:
    _attention_changed(req)
    try:
        if req.on_result is not None:
            consumed = req.on_result(req.result)
            if status == "accepted" and consumed is False:
                status = "already_resolved"
    except Exception:  # health: allow BLE001 -- callback exceptions may contain entered credentials; log only the method
        # Even exception text can contain a secure answer. Never echo/log it.
        status = "outcome_unknown"
        logger.warning("human input callback outcome unknown (%s)", req.method)
    finally:
        req.event.set()
    with _lock:
        _remember_terminal(req, status, source=source)
    _emit_cancel(req, "resolved" if status in ("accepted", "already_resolved") else
                 "timeout" if status == "expired" else "interrupted")
    return status


def _answer_result(req: ServerRequest, result: dict) -> dict:
    from .human_input import validate_answer
    result = validate_answer(req.method, req.params, result)
    if req.qids is not None:
        result = settle_batch(req.locked, result)
    return result


def _answer_source(transport: Any, *, mobile: bool = False) -> str:
    """Attribute an accepted answer only when the caller or transport positively identifies it."""
    if mobile:
        return "mobile"
    if transport is None:
        return ""
    client = getattr(transport, "client", None)
    if client == "phone":
        return "mobile"
    if client == "desktop" or getattr(transport, "desktop_local", False) is True:
        return "desktop"
    identity = getattr(transport, "client_identity", None)
    if isinstance(identity, dict):
        kind = identity.get("kind")
        if kind == "mobile":
            return "mobile"
        if kind == "desktop":
            return "desktop"
    return ""


def resolve_response(frame: dict, transport: Any = None, *, expected_sid: str | None = None,
                     expected_method: str | None = None, mobile: bool = False) -> bool:
    """One validated settlement for Desktop, WS and scoped HTTP. Legacy frames need no new fields."""
    rid = frame.get("id")
    if not isinstance(rid, str):
        return False
    with _lock:
        pinned = _open.get(rid)
    if pinned is not None and pinned.transport is not None and pinned.transport is not transport:
        logger.debug("server request %s: response from a client it was not sent to dropped", rid)
        return False
    if _is_not_shown(frame) and (pinned is None or pinned.transport is None):
        return _decline(rid, transport, expected_sid=expected_sid, expected_method=expected_method)
    with _lock:
        req = _open.get(rid)
        if req is None:
            return False
        _check_owner(req, expected_sid, expected_method)
        if req.expired():
            status, result = "expired", None
        elif "error" in frame:
            req.error = frame["error"] if isinstance(frame["error"], dict) else {}
            status, result = "cancelled", None
        else:
            result = _answer_result(req, frame.get("result"))
            if mobile:
                if req.method == "approval" and result.get("choice") not in ("once", "deny"):
                    raise PermissionError("Approval choice is not offered to mobile")
                if req.qids is not None:
                    raise ValueError("question_id required for batch clarification")
            status = "accepted"
        answer_source = _answer_source(transport, mobile=mobile)
        _consume(req, result, status, source=answer_source if status == "accepted" else "")
    if "error" in frame:
        error = frame["error"] if isinstance(frame["error"], dict) else {}
        # Client exception text/data can echo entered credentials; correlation and numeric code suffice.
        code = error.get("code")
        logger.warning("server request %s (%s) answered with error code %s",
                       rid, req.method, code if type(code) is int else None)
    if status == "accepted":
        remember_preview_response(frame, transport)
    _deliver(req, status, source=answer_source if status == "accepted" else "")
    return status != "expired"


def _check_owner(req: ServerRequest, sid: str | None, method: str | None) -> None:
    if (sid is not None and req.sid != sid) or (method is not None and req.method != method):
        raise PermissionError("pending request does not belong to this runtime")


def _lock_question(req: ServerRequest, question_id: str, answer: str | None) -> list[str]:
    if req.qids is None or question_id not in req.qids:
        raise ValueError("Unknown clarification question")
    if answer is not None and (not isinstance(answer, str) or len(answer.encode()) > 65536):
        raise ValueError("Invalid clarification answer")
    if question_id not in req.locked or req.locked[question_id] != answer:
        req.locked[question_id] = answer
        req.revision += 1
    remaining = [qid for qid in req.qids if qid not in req.locked]
    if not remaining:
        _consume(req, settle_batch(req.locked, ended="submitted"), "accepted")
    return remaining


def lock_answer(request_id: str, question_id: str, answer: str | None, *,
                expected_sid: str | None = None) -> list[str] | None:
    with _lock:
        req = _open.get(request_id)
        if req is None:
            return None
        _check_owner(req, expected_sid, "clarify")
        if req.expired():
            _consume(req, None, "expired")
            remaining, status = None, "expired"
        else:
            remaining = _lock_question(req, question_id, answer)
            status = "accepted"
    if not remaining:
        _deliver(req, status)
    else:
        _attention_changed(req)
        _emit("request.updated", req.sid, {"id": req.id, "method": req.method,
            "request_epoch": inbox_epoch(), "request_revision": req.revision,
            "remaining_question_ids": [qid for qid in req.qids if qid not in req.locked]})
    return remaining


def cancel(sid: str | None = None, reason: str = "interrupted", *, method: str | None = None) -> int:
    """Withdraw open requests — only *sid*'s (session.interrupt must not touch other sessions'), or
    every one when *sid* is None (shutdown); *method* narrows it to one request kind. Blocked waits
    return None (a batch returns its locked answers with ``outcome: cancelled``); queue-backed requests
    run ``on_result(None)`` so their owner can settle. Returns the number withdrawn."""
    with _lock:
        targets = [req for req in _open.values()
                   if (sid is None or req.sid == sid) and (method is None or req.method == method)]
        for req in targets:
            _remember_terminal(req, "expired" if reason == "timeout" else "cancelled")
            _open.pop(req.id, None)
            if req.qids is not None:
                req.result, req.answered = settle_batch(req.locked, ended="cancelled"), True
            else:
                req.result, req.answered = None, False
            if req.writing:
                req.withdrawn = reason
        announced = {req.id for req in targets if not req.writing}
    for req in targets:
        _attention_changed(req)
        if req.on_result is not None:
            req.on_result(None)
        req.event.set()
        if req.id in announced:
            _emit_cancel(req, reason)
    return len(targets)


def open_requests(sid: str) -> list[dict]:
    """Unanswered requests for *sid*, oldest first."""
    with _lock:
        reqs = sorted((req for req in _open.values() if req.sid == sid and req.replayable), key=lambda r: r.created_at)
        return [req.snapshot() for req in reqs]


def has_pending_human(sid: str) -> bool:
    from .human_input import HUMAN_METHODS
    with _lock:
        return any(req.sid == sid and req.method in HUMAN_METHODS and not req.expired() for req in _open.values())


def has_pending_human_for_stored(stored_ids: Iterable[str]) -> bool:
    """Return True when any unexpired open human-input request belongs to a stored id in *stored_ids*.

    Sidecar requests are keyed by the 8-hex runtime handle ``req.sid``; resolves each open request
    via ``tui_gateway.server._sessions`` (``session_key`` / ``agent.session_id``) as well as direct
    ``req.sid`` matches.
    """
    wanted = {str(s) for s in stored_ids if s}
    if not wanted:
        return False
    from .human_input import HUMAN_METHODS
    with _lock:
        open_sids = {req.sid for req in _open.values() if req.method in HUMAN_METHODS and not req.expired()}
    if not open_sids:
        return False
    if wanted & open_sids:
        return True
    return any(bool(wanted & _stored_ids_for_runtime_sid(rsid)) for rsid in open_sids)


def scoped_pending(sid: str, *, profile_home: str) -> list[dict]:
    from .human_input import HUMAN_METHODS, safe_params
    with _lock:
        requests = sorted((req for req in _open.values() if req.sid == sid
                           and req.profile_home == profile_home and req.method in HUMAN_METHODS and req.replayable
                           and not req.expired()), key=lambda req: req.created_at)
        return [{**req.snapshot(), 'params': safe_params(req.method, req.snapshot()['params'])} for req in requests]


def _receipt_selector(body: dict) -> tuple:
    return tuple(body.get(key) for key in ('request_id', 'method', 'session_id', 'request_epoch',
                                         'request_revision', 'question_id'))


def _receipt(body: dict, status: str) -> dict:
    return {'protocol_version': 1, 'status': status, 'action_id': body['action_id'],
            'request_id': body['request_id'], 'method': body['method'],
            'request_epoch': body['request_epoch'], 'request_revision': body['request_revision'],
            'server_time': time.time()}


def remember_remote_receipt(body: dict, *, scope: tuple, receipt: dict) -> None:
    from .contracts.human_input import HumanInputReceipt
    from pydantic import ValidationError
    try:
        metadata = HumanInputReceipt.model_validate(receipt).model_dump(mode='json')
    except ValidationError:
        raise ValueError('Invalid action receipt') from None
    for field in ('action_id', 'request_id', 'method', 'request_epoch', 'request_revision'):
        if metadata[field] != body[field]:
            raise ValueError('Mismatched action receipt')
    if metadata['status'] not in ('accepted', 'already_resolved', 'expired', 'cancelled', 'conflict'):
        return
    with _lock:
        _receipts[(*scope, body['action_id'])] = {'selector': _receipt_selector(body), 'receipt': metadata}
        while len(_receipts) > _MAX_RECEIPTS:
            _receipts.pop(next(iter(_receipts)))


def action_status(body: dict, *, scope: tuple) -> dict:
    with _lock:
        entry = _receipts.get((*scope, body['action_id']))
        if entry is not None:
            if entry['selector'] != _receipt_selector(body):
                return _receipt(body, 'conflict')
            return dict(entry['receipt'])
    return _receipt(body, 'unknown')


def _scoped_state(req: ServerRequest | None, body: dict, scope: tuple) -> str:
    if req is not None:
        _check_owner(req, body['session_id'], body['method'])
        if req.profile_home != scope[-1]:
            raise PermissionError('Request profile mismatch')
        if body['request_epoch'] != inbox_epoch() or body['request_revision'] != req.revision:
            return 'conflict'
        return 'expired' if req.expired() else 'pending'
    terminal = _terminal.get(body['request_id'])
    if body['request_epoch'] != inbox_epoch():
        return 'conflict'
    if terminal is None:
        return 'unknown'
    if (terminal['profile_home'], terminal['session_id'], terminal['method']) != (scope[-1], body['session_id'], body['method']):
        raise PermissionError('Request ownership mismatch')
    return 'already_resolved' if terminal['status'] == 'accepted' else terminal['status']


def scoped_respond(body: dict, *, scope: tuple) -> dict:
    from .human_input import HUMAN_METHODS
    deliver = False
    with _lock:
        key = (*scope, body['action_id'])
        previous = _receipts.get(key)
        if previous is not None:
            return (dict(previous['receipt']) if previous['selector'] == _receipt_selector(body)
                    else _receipt(body, 'conflict'))
        req = _open.get(body['request_id'])
        status = _scoped_state(req, body, scope)
        if req is not None and status == 'pending':
            if req.method not in HUMAN_METHODS:
                raise PermissionError('Not a human input request')
            if body.get('question_id') is not None:
                if req.method != 'clarify' or not isinstance(body['result'], dict) or set(body['result']) != {'answer'}:
                    raise ValueError('Invalid question answer')
                remaining = _lock_question(req, body['question_id'], body['result']['answer'])
                deliver = not remaining
                if deliver:
                    _remember_terminal(req, 'outcome_unknown' if req.on_result else 'accepted', source='mobile')
            else:
                result = _answer_result(req, body['result'])
                if req.method == 'approval' and result.get('choice') == 'once':
                    from approval.gateway_wait import _consent_kind
                    if _consent_kind(req.params) == 'payment' and not result.get('auth'):
                        raise PermissionError('Payment approval requires recognized authentication metadata')
                _consume(req, result, 'accepted', source='mobile')
                deliver = True
            status = 'accepted'
        elif req is not None and status == 'expired':
            _consume(req, None, 'expired')
            deliver = True
        receipt = _receipt(body, 'outcome_unknown' if deliver and req.on_result else status)
        _receipts[key] = {'selector': _receipt_selector(body), 'receipt': receipt}
        while len(_receipts) > _MAX_RECEIPTS:
            _receipts.pop(next(iter(_receipts)))
    if deliver:
        status = _deliver(req, status, source='mobile' if status == 'accepted' else '')
        with _lock:
            receipt = _receipt(body, status)
            if key in _receipts:
                _receipts[key]['receipt'] = receipt
    elif req is not None and status == 'accepted':
        _attention_changed(req)
        _emit("request.updated", req.sid, {"id": req.id, "method": req.method,
            "request_epoch": inbox_epoch(), "request_revision": req.revision,
            "remaining_question_ids": [qid for qid in req.qids if qid not in req.locked]})
    return dict(receipt)


def open_request_count() -> int:
    """Unanswered server→client requests across every session: the process is waiting on a
    human (clarify, approval, sudo, secret, ...) and must not be treated as idle."""
    with _lock:
        return len(_open)


_INBOX_KINDS = {
    "approval": "approval", "clarify": "clarify", "sudo": "input", "secret": "input",
    "vault.unlock_prompt": "input", "vault.save_login": "input", "vault.code": "input",
    "display.install.sudo": "input",
}
_BOOT_ID = uuid.uuid4().hex
_INBOX_EPOCH = _BOOT_ID
_attention_generation = 0


def boot_id() -> str:
    """Process-lifetime boot identifier paired with :func:`attention_generation`."""
    return _BOOT_ID


def inbox_epoch() -> str:
    return _INBOX_EPOCH


def attention_generation() -> int:
    """Monotonic counter incremented on every pending Inbox attention state change."""
    with _lock:
        return _attention_generation


def attention_summaries(sids: list[str]) -> dict[str, dict]:
    """Metadata-only cut of local requests plus canonical connector/compute owners.

    Local requests are read atomically; GUI reads/tours are not human-input evidence.

    Revision is an opaque equality token for the supported request set, not an
    ordering watermark. Request ids keep it distinct across process restarts.
    """
    import hashlib
    admitted = set(sids)
    with _lock:
        grouped: dict[str, list] = {}
        for req in _open.values():
            if req.sid in admitted and req.method in _INBOX_KINDS and not req.expired():
                grouped.setdefault(req.sid, []).append((req.id, _INBOX_KINDS[req.method]))
    from .mobile_push_attention import external_attention
    for sid, entries in external_attention(admitted).items():
        existing = {ident for ident, _kind in grouped.get(sid, [])}
        grouped.setdefault(sid, []).extend((ident, kind) for ident, kind in entries if ident not in existing)
    priority = {"approval": 0, "clarify": 1, "input": 2}
    return {sid: {
        "kind": min((kind for _, kind in reqs), key=priority.__getitem__),
        "count": len(reqs),
        "revision": hashlib.sha256(json.dumps(sorted(reqs)).encode()).hexdigest(),
    } for sid, reqs in grouped.items()}


def pending_kind(sid: str) -> str:
    """Method of the oldest open request for *sid* ("" when none) — the session is waiting on a human."""
    with _lock:
        reqs = [req for req in _open.values() if req.sid == sid]
    return min(reqs, key=lambda r: r.created_at).method if reqs else ""


def resolve_pinned_response(frame: Any, transport: Any) -> bool:
    """Settle *frame* when it answers a request pinned to *transport* (``send(transport=...)``); False for
    anything else, which stays with its usual owner (a session authority's own registry, or the
    unpinned path of :func:`resolve_response`)."""
    if not is_response_frame(frame) or not isinstance(frame.get("id"), str):
        return False
    with _lock:
        req = _open.get(frame["id"])
    return req is not None and req.transport is not None and req.transport is transport and resolve_response(
        frame, transport)


def is_response_frame(obj: Any) -> bool:
    """A client response: has an ``id`` and a ``result``/``error`` member but no ``method``."""
    return isinstance(obj, dict) and "method" not in obj and "id" in obj and ("result" in obj or "error" in obj)


def reset_for_tests() -> None:
    with _lock:
        _open.clear()
        _terminal.clear()
        _receipts.clear()
        _preview_openers.clear()
        _preview_owners.clear()
        _preview_pins.clear()
        _answering_clients.clear()
