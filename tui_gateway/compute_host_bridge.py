"""Compute-host (turn isolation) bridge: relay prompts/controls to the child process and
mirror its metadata/clarify/compress acks back into the session. Bodies are rebound onto
server.py's globals at install time (method_ctx.bind_module), so they use them bare."""

from __future__ import annotations

import contextlib
import threading

from tui_gateway import user_device_sidecar

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()

_compute_host_supervisor = None
_compute_host_supervisor_lock = threading.Lock()
_compute_host_prewarm_lock = threading.Lock()
_compute_host_prewarm_inflight = False
# Cap on how long session.compress blocks its RPC on the compute host. Must stay
# below the desktop's SESSION_COMPRESS_TIMEOUT_MS (660s) so the client gets the
# `pending` answer, not its own timeout; the late-ack path covers anything slower.
# See #97948.
_COMPUTE_HOST_COMPRESS_WAIT_CAP_SECS = 630.0


def _turn_isolation_enabled(cfg: dict | None = None) -> bool:
    if os.environ.get("HERMES_COMPUTE_HOST_CHILD") == "1":
        return False
    return bool((cfg or _load_dashboard_process_isolation_config()).get("turn_isolation"))


def _session_uses_compute_host(session: dict, cfg: dict | None = None) -> bool:
    # Routes lazy sessions whose AIAgent was never built in-process; already-built
    # sessions keep the in-process path unless a prior isolated turn marked host ownership.
    # A chat whose Desktop declared the user's computer stays in-process: the device route and its
    # declaring socket live here, and a compute worker could neither reach nor offer them.
    return _turn_isolation_enabled(cfg) and (
        bool(session.get("_compute_host_active"))
        or (session.get("agent") is None and session.get("agent_ready") is not None
            and not user_device_sidecar.declares_device(session.get("transport"))))


def _get_compute_host_supervisor(cfg: dict | None = None):
    global _compute_host_supervisor
    isolation_cfg = cfg or _load_dashboard_process_isolation_config()
    with _compute_host_supervisor_lock:
        if _compute_host_supervisor is None:
            from tui_gateway.host_supervisor import HostSupervisor
            _compute_host_supervisor = HostSupervisor(
                rpc_sink=_relay_compute_host_rpc,
                heartbeat_secs=int(isolation_cfg.get("compute_host_heartbeat_secs") or 15),
                respawn_max=int(isolation_cfg.get("compute_host_respawn_max") or 3))
        return _compute_host_supervisor


def _supervisor_should_skip_prewarm(supervisor) -> bool:
    """True when an existing supervisor is already running, closing, halted, or respawning."""
    if supervisor is None:
        return False
    if supervisor.is_running():
        return True
    return bool(
        getattr(supervisor, "closing", False)
        or getattr(supervisor, "stopped_respawning", False)
        or getattr(supervisor, "respawn_pending", False)
    )


def prewarm_compute_host(cfg: dict | None = None) -> bool:
    """Eagerly warm the server-bound ``HostSupervisor`` when ``dashboard.turn_isolation`` is enabled.

    Respects shutdown, crash-loop halt, and in-flight async crash respawn so prewarming never
    fights the supervisor's own recovery loop. Returns True when the child is running.
    """
    isolation_cfg = cfg or _load_dashboard_process_isolation_config()
    if not _turn_isolation_enabled(isolation_cfg):
        return False
    existing = _compute_host_supervisor
    if existing is not None:
        if existing.is_running():
            return True
        if _supervisor_should_skip_prewarm(existing):
            return False
    try:
        supervisor = _get_compute_host_supervisor(isolation_cfg)
        if supervisor.is_running():
            return True
        if _supervisor_should_skip_prewarm(supervisor):
            return False
        supervisor.start()
        return bool(supervisor.is_running())
    except Exception:  # health: allow BLE001 -- prewarm is best-effort; prompt.submit still handles startup errors
        logger.warning("compute host prewarm failed", exc_info=True)
        return False


def prewarm_compute_host_async(cfg: dict | None = None) -> threading.Thread | None:
    """Kick off off-loop prewarm of the server-bound ``HostSupervisor`` without blocking startup."""
    global _compute_host_prewarm_inflight
    isolation_cfg = cfg or _load_dashboard_process_isolation_config()
    if not _turn_isolation_enabled(isolation_cfg):
        return None
    if _supervisor_should_skip_prewarm(_compute_host_supervisor):
        return None
    with _compute_host_prewarm_lock:
        if _compute_host_prewarm_inflight or _supervisor_should_skip_prewarm(_compute_host_supervisor):
            return None
        _compute_host_prewarm_inflight = True

    def _run() -> None:
        global _compute_host_prewarm_inflight
        try:
            prewarm_compute_host(isolation_cfg)
        finally:
            with _compute_host_prewarm_lock:
                _compute_host_prewarm_inflight = False

    thread = threading.Thread(target=_run, name="compute-host-prewarm", daemon=True)
    thread.start()
    return thread


def _hosted_transcript(session: dict, sid: str) -> list | None:
    """A host-owned chat's live rows from the store, one message per row; None when they cannot be read.

    The host runs the turns, so ``history`` here stays what the chat held when it was opened. Only the routing
    fields are passed on: an agent this process pre-warmed never ran a turn and can name a rotated-away session."""
    owner = {key: session.get(key) for key in ("session_key", "profile_home")}
    return _load_durable_truncation_history(  # ty: ignore[unresolved-reference]  # server globals
        owner, sid, repair_alternation=False)


def _sync_hosted_history(rid, session: dict, cmd: str) -> dict | None:
    """Bring ``history`` of a host-owned chat up to the store before /undo or /retry picks a turn; an error when it
    cannot be read. Caller holds ``history_lock``. Repaired, as the store's own rewind counts turns."""
    if not session.get("_compute_host_active"):
        return None
    owner = {key: session.get(key) for key in ("session_key", "profile_home")}
    history = _load_durable_truncation_history(owner)  # ty: ignore[unresolved-reference]  # server globals
    if history is None:
        return _err(rid, 5008, f"{cmd}: the stored history could not be read, so nothing was changed")  # ty: ignore[unresolved-reference]
    session["history"] = history
    return None


def _compute_host_turn_frame(
    rid: str, sid: str, session: dict, text: Any, image_paths: list[str] | None = None,
    queued_prompt_generation: int | None = None, display_kind: str | None = None,
    display_metadata: dict | None = None, auto_continue: bool = True,
    interactive_submit: bool = False) -> dict:
    from tui_gateway.cards_capability import CLIENT_DRAWS_CARDS, session_draws_cards
    with session["history_lock"]:
        history = list(session.get("history", []))
        history_version = int(session.get("history_version", 0))
        history_cut = session.pop("_host_history_cut", False)
        attached_images = list(image_paths if image_paths is not None else session.get("attached_images", []))
        # Staged audio/video ride the same frame (a queued prompt's image_paths already carries its clips).
        attached_media = [] if image_paths is not None else list(session.get("attached_media") or [])
    return {
        "type": "turn.start", "sid": sid, "request_id": rid,
        "session_key": session.get("session_key") or sid, "text": text,
        **({"display_kind": display_kind} if display_kind else {}), "history": history,
        **({"display_metadata": display_metadata} if display_metadata else {}),
        **({"history_cut": True} if history_cut else {}),
        "history_version": history_version, "cols": int(session.get("cols", 80) or 80),
        "cwd": _session_cwd(session),
        # Workspace provenance rides with the cwd: a sandbox backend registers an unpicked host cwd as nothing.
        "explicit_cwd": bool(session.get("explicit_cwd")),
        "interactive_submit": bool(interactive_submit),
        "context_cwd_is_launch_artifact": _context_cwd_is_launch_artifact(session),
        "profile_home": session.get("profile_home") or "",
        "model_override": session.get("model_override"),
        # A model switch queued while the session was busy (config.set model ->
        # pending_model_switch) must cross the process boundary — the live agent is in
        # the compute host, and the server-side _apply_pending_model_switch would
        # pop-and-drop it against agent=None. COPIED (not popped): the stash is
        # cleared only after a successful isolated turn (_on_compute_host_turn_done),
        # so the fail-open in-process path can still apply it if the host dispatch fails.
        "pending_model_switch": session.get("pending_model_switch"),
        "reasoning_config_override": session.get("create_reasoning_override"),
        "service_tier_override": session.get("create_service_tier_override"),
        "source": _session_source(session), "attached_images": attached_images,
        "attached_media": attached_media,
        "auth_user_id": _session_auth_user_id(session),
        # The child never sees the client's socket: say whether the app attached here draws cards.
        CLIENT_DRAWS_CARDS: session_draws_cards(session),
        "legacy_mobile": _session_is_legacy_mobile(session),
        "queued_prompt_generation": queued_prompt_generation,
        **({"auto_continue": False} if not auto_continue else {}),
        # #101416: vouch that this process already holds the registry lease for this session, so
        # the child adopts it as an inert token instead of re-claiming and being fenced out by
        # our own entry ("Session ... already has a live owner"). No lease held = no vouch, and
        # the child keeps its legacy self-claim path (fail-closed refusal on conflict).
        "active_session_lease": _active_session_lease_vouch(session)}


def _active_session_lease_vouch(session: dict) -> dict | None:
    """``{lease_id, session_id}`` of the REAL registry lease this process holds for the session's
    current stored id, else None. Qualified, not a bare bool: after a compression rotation a lease
    still keyed on the old id must not let a (replacement) child borrow the continuation."""
    lease = session.get("active_session_lease")
    if lease is None or getattr(lease, "released", False) or not getattr(lease, "enabled", False):
        return None
    if str(lease.session_id) != str(session.get("session_key") or ""):
        return None
    return {"lease_id": str(lease.lease_id), "session_id": str(lease.session_id)}


def _metadata_mirror(session: dict | None) -> dict:
    mirror = (session or {}).get("_metadata_mirror")
    return mirror if isinstance(mirror, dict) else {}


def _compute_host_session_info(session: dict) -> dict:
    return _session_info(session.get("agent"), session)


def _compute_host_adopt_frame_meta(
    session: dict, frame: dict, *, between_turns_publication: bool = False,
) -> bool:
    """Adopt a host frame's session_key / history_version. Caller holds history_lock.

    A rotated ``session_key`` means the child compressed A->B. The child only holds an inert
    borrowed token (``_install_borrowed_lease``), so the REAL registry lease is re-anchored here,
    by its owner — never claimed from the child pid (authority stays singular, #103737 review)."""
    boot = str(frame.get("boot_id") or "")
    # A frame without a boot id predates boot fencing: keep base's legacy adoption
    # instead of letting it retire the live child's boot.
    if frame.get("history_version") is not None and boot:
        # Parent-local edits and a respawned child's counter are not one clock.
        # Compare only this incarnation's own publications, not the parent's max.
        # A generation still draining after a handoff publishes for the sessions it kept.
        active_boot = getattr(_compute_host_supervisor, "boot_id", "")
        known_boots = getattr(_compute_host_supervisor, "known_boot_ids", None)
        if active_boot and boot != active_boot and not (callable(known_boots) and boot in known_boots()):
            return False  # Includes an ack queued before respawn but adopted later.
        previous_boot = session.get("_compute_host_metadata_boot")
        retired = session.setdefault("_compute_host_retired_metadata_boots", set())
        if boot in retired:
            return False
        if previous_boot != boot:
            if previous_boot is not None:
                retired.add(previous_boot)
            session["_compute_host_metadata_boot"] = boot
            session["_compute_host_metadata_version"] = -1
        version = int(frame["history_version"])
        if version < session.get("_compute_host_metadata_version", -1):
            return False  # A compaction publication overtook an older turn.end.
        # Only the new publication path may establish a version fence. Without
        # it, ordinary/late acks retain base's unconditional version adoption.
        if between_turns_publication or session.get("_compute_host_metadata_version", -1) >= 0:
            session["_compute_host_metadata_version"] = version
    new_key = str(frame.get("session_key") or "")
    if new_key and new_key != str(session.get("session_key") or ""):
        if not _transfer_active_session_slot(str(frame.get("sid") or ""), session, new_session_id=new_key):
            logger.warning("Compression session lease did not re-anchor: sid=%s old_session_id=%s new_session_id=%s",
                           frame.get("sid"), session.get("session_key"), new_key)
        session["session_key"] = new_key
    if frame.get("history_version") is not None:
        with contextlib.suppress(Exception):
            session["history_version"] = max(int(session.get("history_version", 0)),
                                             int(frame.get("history_version") or 0))
    return True


def _mirror_compute_host_prompt_suggestion(params: object) -> None:
    """Mirror a compute-host child's verified late-attach suggestion into the parent LRU store."""
    if not isinstance(params, dict):
        return
    sid = str(params.get("session_id") or "")
    session = _sessions.get(sid)
    if session is None:
        return
    text = str(params.get("text") or "")
    turn_id = str(params.get("turn_id") or "")
    aid = params.get("final_assistant_row_id")
    uid = params.get("user_row_id")
    if not (text and turn_id and type(aid) is int and aid > 0):
        return
    from agent.prompt_suggestion import late_attach_store
    user_row_id = uid if type(uid) is int and uid > 0 else None
    with _history_lock(session):
        if session.get("running") or session.get("_closing"):
            return
        profile_id = str(session.get("profile_home") or params.get("profile_id") or "")
        skey = str(session.get("session_key") or params.get("session_key") or sid)
        late_attach_store.put(
            skey, text=text, turn_id=turn_id,
            final_assistant_row_id=aid, user_row_id=user_row_id, profile_id=profile_id,
        )
        if sid != skey:
            late_attach_store.put(
                sid, text=text, turn_id=turn_id,
                final_assistant_row_id=aid, user_row_id=user_row_id, profile_id=profile_id,
            )


def _relay_compute_host_rpc(message: dict) -> bool:
    """Relay host frames to the client while mirroring the server→client request the host has open, so a
    reconnecting client gets it back through ``open_requests``."""
    from tui_gateway import server_requests
    pinned = None
    params = message.get("params") if isinstance(message, dict) else None
    if isinstance(message, dict) and message.get("method") == "compute_host.session_meta":
        if isinstance(params, dict):
            session = _sessions.get(str(params.get("sid") or ""))
            if session is not None:
                _apply_compute_host_metadata_mirror(session, params, between_turns_publication=True)
        return True  # Internal publication, never a client event or replay entry.
    if isinstance(message, dict) and message.get("method") == "compute_host.prompt_suggestion":
        _mirror_compute_host_prompt_suggestion(params)
        return True  # Internal mirror, never a client event or replay entry.
    if isinstance(message, dict) and message.get("method") == "compute_host.activity":
        if isinstance(params, dict):
            session = _sessions.get(str(params.get("session_id") or ""))
            if session is not None:
                with _history_lock(session):
                    if (session.get("running") and params.get("turn_id")
                            and session.get("_compute_host_turn_id") == params["turn_id"]):
                        session["_compute_host_activity_ns"] = params.get("activity_ns")
        return True  # Internal observation, not a client event or replay entry.
    if (isinstance(message, dict) and message.get("method") == "event" and isinstance(params, dict)
            and not params.get("session_id")):
        # A session-less (global) event the child could not deliver itself: ``write_json`` would drop it
        # on this process's stdio; fan it out to every connected client like a local broadcast.
        _broadcast_global_event(str(params.get("type") or ""), params.get("payload"))
        return True
    if isinstance(message, dict) and isinstance(message.get("id"), str) and message.get("method") not in (None, "event"):
        # A server request minted by the child: remember it against its session until it is answered/withdrawn.
        session = _sessions.get(str((params or {}).get("session_id") or "")) if isinstance(params, dict) else None
        try:
            pinned = server_requests.preview_request_transport(message)
        except ValueError:
            # The owning window disappeared. Let the child time out: answering synchronously
            # here would wait for an acknowledgement on this same stdout reader thread.
            return False
        if session is not None and isinstance(params, dict):
            replayable = server_requests.can_replay_request(message["method"], params)
            with _history_lock(session):
                mirrored = {
                    "id": message["id"], "method": message["method"],
                    **({"params": dict(params)} if replayable else {"replayable": False})}
                session.setdefault("_compute_host_open_requests", {})[message["id"]] = mirrored
                session["_compute_host_open_request"] = mirrored
            server_requests.notify_attention_changed(str(params["session_id"]))
            if message["method"] == "approval":
                from approval.schedule_card import is_optional_card
                if is_optional_card(params) and _has_queued_person_input(session):
                    # Off the stdout reader thread: responding synchronously here would deadlock its own ack.
                    threading.Thread(
                        target=_dismiss_optional_job_cards,
                        args=(str(params["session_id"]), session),
                        daemon=True,
                        name="tui-dismiss-optional-card",
                    ).start()
    elif isinstance(params, dict) and params.get("type") == "request.cancel":
        session = _sessions.get(str(params.get("session_id") or ""))
        payload = params.get("payload")
        if session is not None and isinstance(payload, dict):
            pinned = server_requests.forget_preview_request(payload.get("id"))
            _forget_compute_request(session, payload.get("id"), sid=str(params["session_id"]))
    return pinned.write(message) if pinned is not None else write_json(message)


def _history_lock(session: dict):
    return session.get("history_lock", threading.Lock())


def _forget_compute_request(session: dict, request_id, *, sid: str) -> None:
    from tui_gateway import server_requests
    with _history_lock(session):
        removed = _forget_compute_request_locked(session, request_id)
    if removed:
        server_requests.notify_attention_changed(sid)


def _forget_compute_request_locked(session: dict, request_id) -> bool:
    mirrors = session.get("_compute_host_open_requests", {})
    removed = mirrors.pop(request_id, None) is not None
    if (session.get("_compute_host_open_request") or {}).get("id") == request_id:
        session.pop("_compute_host_open_request", None)
        removed = True
        if mirrors:
            session["_compute_host_open_request"] = next(iter(mirrors.values()))
    return removed


def _open_request_matches(session: dict, request_id) -> bool:
    """Whether ``session``'s mirrored open request is ``request_id``. Caller holds history_lock."""
    mirrored = session.get("_compute_host_open_request")
    return request_id in session.get("_compute_host_open_requests", {}) or (isinstance(mirrored, dict) and mirrored.get("id") == request_id)


def _compute_host_request_session(request_id: str) -> tuple[str, dict] | None:
    """Find the parent mirror for one host-owned server request."""
    for sid, session in list(_sessions.items()) if request_id else ():
        with _history_lock(session):
            if _open_request_matches(session, request_id):
                return sid, session
    return None


def _relay_compute_host_response(frame: dict) -> bool:
    """Forward a client's response frame to the compute-host child that owns the request. False when no
    child owns that id."""
    located = _compute_host_request_session(str(frame.get("id") or ""))
    if located is None or not _session_uses_compute_host(located[1]):
        return False
    sid, session = located
    from tui_gateway import server_requests
    from tui_gateway.transport import current_transport
    transport = current_transport()
    if not server_requests.preview_response_allowed(frame, transport):
        return True  # Owned request, but not this client's response to settle.
    # Record before forwarding: the child can issue its follow-up before respond.ack.
    server_requests.remember_preview_response(frame, transport)
    with _history_lock(session):
        mirrored = session.get("_compute_host_open_requests", {}).get(frame.get("id"))
        if mirrored is None:
            mirrored = session.get("_compute_host_open_request")
        method = mirrored.get("method") if isinstance(mirrored, dict) else None
    # Vault-secret egress across the process boundary (#150283): a UI key-button fill registers the
    # filled password in THIS (parent) process's redaction registry, keyed by the owning profile; the
    # compute-host child has a separate registry, so a preview read/action it runs would forward an
    # echoed password unredacted. Scrub the window's reply here, in the owning profile's scope, before it
    # reaches the child — the same vault-secret boundary every browser result crosses.
    forwarded = _scrub_preview_vault_reply(session, method, frame)
    try:
        ack = _get_compute_host_supervisor().respond(sid, {"frame": dict(forwarded)}, start_if_missing=False)
        if ack.get("type") == "respond.ack" and (ack.get("response") or {}).get("result", {}).get("status") in ("ok", "expired"):
            _forget_compute_request(session, frame.get("id"), sid=sid)
    except Exception:
        logger.debug("compute-host response relay failed sid=%s", sid, exc_info=True)
    return True


def _scrub_preview_vault_reply(session: dict, method: str | None, frame: dict) -> dict:
    """Redact registered vault secrets from a ``preview.read`` / ``preview.act`` reply before it is
    forwarded to the compute-host child, under the request-owning profile's scope. Any other method, or a
    frame with no scrubbable ``result.value``, is returned unchanged."""
    if method not in ("preview.read", "preview.act"):
        return frame
    result = frame.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("value"), str):
        return frame
    from tools.browser_vault_preview import redact_preview_result
    with _session_profile_runtime_scope(session):
        scrubbed = redact_preview_result(result["value"])
    if scrubbed == result["value"]:
        return frame
    return {**frame, "result": {**result, "value": scrubbed}}


def _session_is_legacy_mobile(session: dict | None) -> bool:
    """True when *session* is served for a legacy mobile WebSocket client (e.g. Hermex iOS)."""
    if not isinstance(session, dict):
        return False
    if session.get("_legacy_mobile_client") is True:
        return True
    transport = session.get("transport")
    if transport is None:
        return False
    peers = transport.transports() if hasattr(transport, "transports") else [transport]
    return any(
        getattr(peer, "legacy_mobile", False) is True
        and not getattr(peer, "schedule_job_selection", False)
        for peer in peers
    )


def _has_queued_person_input(session: dict | None) -> bool:
    """True when a non-automatic, non-bot person prompt is already queued on *session*."""
    if not isinstance(session, dict):
        return False
    with _history_lock(session):
        queued = ([session["queued_prompt"]] if session.get("queued_prompt") else []) + list(
            session.get("queued_prompts") or []
        )
    return any(isinstance(e, dict) and not e.get("automatic") and not e.get("turn_author") for e in queued)


def _has_optional_compute_host_card(session: dict | None) -> bool:
    """True when *session* currently mirrors an open optional job-suggestion card from its compute host."""
    if not isinstance(session, dict):
        return False
    from approval.schedule_card import is_optional_card
    with _history_lock(session):
        mirrors = list((session.get("_compute_host_open_requests") or {}).values())
        single = session.get("_compute_host_open_request")
        if isinstance(single, dict):
            mirrors.append(single)
    return any(
        isinstance(m, dict) and m.get("method") == "approval"
        and isinstance(m.get("params"), dict) and is_optional_card(m["params"])
        for m in mirrors
    )


def _dismiss_optional_job_cards(sid: str, session: dict) -> int:
    """Withdraw waiting optional schedule-suggestion cards (never required approvals) in-process
    and, for isolated turns, inside the owning compute-host child."""
    from approval.schedule_card import dismiss_optional_cards
    key = str(session.get("session_key") or "")
    dismissed = dismiss_optional_cards(key) if key else 0
    if not _session_uses_compute_host(session) or not _has_optional_compute_host_card(session):
        return dismissed
    try:
        ack = _get_compute_host_supervisor().respond(
            sid, {"dismiss_optional_cards": {"session_key": key}}, start_if_missing=False
        )
        remote = int(((ack.get("response") or {}).get("result") or {}).get("dismissed") or 0)
        return dismissed + remote
    except Exception:  # health: allow BLE001 -- bridge error is non-fatal; child timeout still ends the wait
        logger.debug("compute-host optional card dismiss failed sid=%s", sid, exc_info=True)
        return dismissed


def _cancel_session_requests(sid: str, reason: str, *, method: str) -> None:
    """Withdraw *sid*'s open *method* requests wherever they wait: in this process, or in the compute-host
    child that minted them (the parent holds only a mirror, so a local cancel never reaches that wait).
    The child's ``request.cancel`` comes back through ``_relay_compute_host_rpc``, which drops the mirror."""
    from tui_gateway import server_requests
    server_requests.cancel(sid, reason, method=method)
    session = _sessions.get(sid)
    if session is None:
        return
    with _history_lock(session):
        mirrored = session.get("_compute_host_open_request")
        hosted = isinstance(mirrored, dict) and mirrored.get("method") == method
    if not hosted or not _session_uses_compute_host(session):
        return
    try:
        _get_compute_host_supervisor().respond(sid, {"cancel": {"method": method, "reason": reason}})
    except Exception:  # health: allow BLE001 -- the bridge raises transport-specific errors unknown here; the child's own deadline still ends the wait
        logger.warning("compute-host request cancel failed sid=%s method=%s", sid, method, exc_info=True)


def _lock_compute_host_clarify(rid: str, request_id: str, question_id: str, answer: str | None) -> dict | None:
    """Proxy a batch-clarify lock into the child that owns the request; keeps the parent mirror's locked
    answers current for reconnect snapshots. None when the request is not host-owned."""
    located = _compute_host_request_session(request_id)
    if located is None or not _session_uses_compute_host(located[1]):
        return None
    sid, session = located
    try:
        ack = _get_compute_host_supervisor().respond(
            sid, {"lock": {"request_id": request_id, "question_id": question_id, "answer": answer}})
    except Exception as exc:
        return _err(rid, 5019, f"compute-host clarify lock failed: {exc}")
    if ack.get("type") == "respond.error":
        return _err(rid, 5019, str(ack.get("message") or "compute-host clarify lock failed"))
    response = ack.get("response")
    if not isinstance(response, dict):
        return _err(rid, 5019, "compute-host clarify lock returned an invalid response")
    if "error" in response:
        error = response["error"] if isinstance(response["error"], dict) else {}
        return _err(rid, int(error.get("code") or 5000), str(error.get("message") or "clarify lock failed"))
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    removed = False
    with _history_lock(session):
        if _open_request_matches(session, request_id):
            mirrored = session.get("_compute_host_open_requests", {}).get(request_id) or session["_compute_host_open_request"]
            if result.get("status") == "expired" or result.get("remaining") == []:
                removed = _forget_compute_request_locked(session, request_id)
            else:
                mirrored["params"]["answers"] = {**(mirrored["params"].get("answers") or {}), question_id: answer}
    if removed:
        from tui_gateway import server_requests
        server_requests.notify_attention_changed(sid)
    return _ok(rid, result)


def _apply_compute_host_metadata_mirror(
    session: dict, frame: dict | None, *, between_turns_publication: bool = False,
) -> None:
    """Mirror host-owned session metadata: under turn isolation the host is the only
    writer of live agent/history state, and UI reads must not build a second agent."""
    if not isinstance(frame, dict):
        return
    with _history_lock(session):
        _apply_compute_host_metadata_mirror_locked(session, frame, between_turns_publication=between_turns_publication)


def _apply_compute_host_metadata_mirror_locked(session, frame, *, between_turns_publication=False):
    if not _compute_host_adopt_frame_meta(session, frame, between_turns_publication=between_turns_publication):
        return
    if isinstance(frame.get('history'), list):
        session['history'] = frame['history']
    if frame.get('message_count') is not None:
        with contextlib.suppress(Exception):
            session['_metadata_message_count'] = int(frame.get('message_count') or 0)
    info = frame.get('session_info')
    if isinstance(info, dict):
        session['_metadata_mirror'] = {**_metadata_mirror(session), **info}
        session['_metadata_mirror_updated_at'] = time.time()


def _on_compute_host_turn_done(rid: str, sid: str, session: dict, frame: dict, *, turn_id=None) -> None:
    import sqlite3
    with session["history_lock"]:
        if turn_id is not None:
            if session.get('_compute_host_turn_id') != turn_id:
                return
            session.pop('_compute_host_turn_id', None)
            session.pop('_compute_host_completing', None)
            session.pop('_compute_host_activity_ns', None)
        _apply_compute_host_metadata_mirror_locked(session, frame)
        session["running"] = False
        session["last_active"] = time.time()
        _clear_inflight_turn(session)
        had_open_request = session.pop("_compute_host_open_request", None)
        had_open_requests = session.pop("_compute_host_open_requests", None)
        if frame.get("type") != "turn.error":
            session.pop("pending_model_switch", None)
    if had_open_request or had_open_requests:
        from tui_gateway import server_requests
        server_requests.notify_attention_changed(sid)
    if frame.get("type") == "turn.error":
        message = str(frame.get("message") or "compute host turn failed")
        _emit("message.complete", sid, {"text": f"Error: {message}", "status": "error"})
    # The real lease outlives a session closed mid-flight, but never this completed turn.
    _release_deferred_active_session_lease(session)
    try:
        if not frame.get("session_info_emitted"):
            _emit("session.info", sid, _compute_host_session_info(session))
    except (OSError, RuntimeError, sqlite3.Error):
        logger.warning('Compute-host completion projection unavailable', exc_info=True)
    finally:
        _drain_queued_prompt(rid, sid, session)


def _settle_compute_host_queue(session: dict, queued_prompt: dict | list[dict] | None, done: dict) -> None:
    """The exact turn's callback owns settlement; a supervisor crash proves no outcome."""
    if not queued_prompt:
        return
    envelopes = queued_prompt if isinstance(queued_prompt, list) else [queued_prompt]
    if done.get("dispatch_refused") is True:
        outcome = "cancelled"
    elif done.get("reason") == "crash":
        outcome = "unknown"
    elif done.get("type") == "turn.error" or done.get("terminal_status") == "failed":
        outcome = "failed"
    else:
        outcome = "interrupted" if done.get("interrupted") or done.get("terminal_status") == "cancelled" else "completed"
    _dispose_local_queue(session, envelopes, outcome)


def _submit_prompt_to_compute_host(
    rid: str, sid: str, session: dict, text: Any, image_paths: list[str] | None = None,
    queued_prompt_generation: int | None = None, display_kind: str | None = None,
    display_metadata: dict | None = None, auto_continue: bool = True,
    queued_prompt: dict | list[dict] | None = None, interactive_submit: bool = False,
    goal_reply=None) -> dict:
    cfg = _load_dashboard_process_isolation_config()
    frame = _compute_host_turn_frame(rid, sid, session, text, image_paths=image_paths,
                                     queued_prompt_generation=queued_prompt_generation,
                                     display_kind=display_kind, display_metadata=display_metadata,
                                     auto_continue=auto_continue,
                                     interactive_submit=interactive_submit)
    queued_envelopes = queued_prompt if isinstance(queued_prompt, list) else ([queued_prompt] if queued_prompt else [])
    if receipt := next((e.get("_queue_receipt") for e in queued_envelopes if e.get("_queue_receipt")), None):
        frame["queue_input_id"] = receipt["input_id"]
    if goal_reply is not None:
        frame["goal_reply"] = goal_reply
    # Caller JSON-RPC ids may repeat across sockets and turns. Use an opaque
    # dispatch lifetime token, installed before a fast child can send activity.
    turn_id = frame["turn_id"] = frame["request_id"] = uuid.uuid4().hex
    with session["history_lock"]:
        was_active = session.get("_compute_host_active", False)
        session["_compute_host_turn_id"] = turn_id
        session["_compute_host_active"] = True
        session.pop("_compute_host_activity_ns", None)

    def _finish(done: dict) -> None:
        import sqlite3
        with session['history_lock']:
            if session.get('_compute_host_turn_id') != turn_id:
                return
        try:
            _settle_compute_host_queue(session, queued_prompt, done)
            if queued_prompt is not None and done.get('dispatch_refused') is True:
                _restore_refused_queued_attachments(queued_prompt, sid)
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            logger.warning('Compute-host terminal receipt requires reconciliation', exc_info=True)
        finally:
            try:
                _on_compute_host_turn_done(rid, sid, session, done, turn_id=turn_id)
            finally:
                if queued_prompt is not None:
                    try:
                        _emit('session.info', sid, _session_control_info(session))
                    except (OSError, RuntimeError, sqlite3.Error):
                        logger.warning('Compute-host receipt projection unavailable', exc_info=True)

    def _complete(done: dict) -> threading.Thread | None:
        with session['history_lock']:
            if (session.get('_compute_host_turn_id') != turn_id
                    or done.get('request_id') != turn_id or done.get('sid') != sid
                    or session.get('_compute_host_completing') == turn_id):
                return None
            session['_compute_host_completing'] = turn_id
        # This callback runs on the supervisor's sole frame reader. Terminal storage and
        # owner metadata must not stop it from reading controls, answers or other sessions.
        from agent.memory_provider import spawn_context_thread

        def finish_scoped():
            try:
                with _session_profile_runtime_scope(session):
                    _finish(done)
            finally:
                with session['history_lock']:
                    if session.get('_compute_host_completing') == turn_id:
                        session.pop('_compute_host_completing', None)

        worker = spawn_context_thread(target=finish_scoped, name=f'compute-host-complete-{sid}')
        worker.start()
        return worker  # The supervisor keeps a draining child known until this has adopted its frame.
    from tui_gateway.host_supervisor import TurnDispatchRefused
    try:
        try:
            supervisor = _get_compute_host_supervisor(cfg)
        except Exception as exc:
            logger.debug("compute-host acquisition refused before turn dispatch", exc_info=True)
            raise TurnDispatchRefused(str(exc)) from exc
        supervisor.submit_turn(frame, on_complete=_complete)
    except Exception as exc:
        logger.debug("compute-host turn dispatch failed", exc_info=True)
        refused = isinstance(exc, TurnDispatchRefused)
        if refused:
            with session["history_lock"]:
                if session.get("_compute_host_turn_id") == turn_id:
                    session.pop("_compute_host_turn_id", None)
                    session.pop("_compute_host_activity_ns", None)
                    if not was_active:
                        session.pop("_compute_host_active", None)
                    if not auto_continue:
                        session["running"] = False
                        _clear_inflight_turn(session)
                        _release_active_session_slot(session)
        return _err(rid, 5019, f"compute-host dispatch failed: {exc}",
                    data={"dispatch_refused": refused, "delivery_uncertain": not refused})
    with session["history_lock"]:
        session["_compute_host_active"] = True
        if image_paths is None:
            # Only what this frame carried: a paste staged while it dispatched waits for the next turn.
            for key in ("attached_images", "attached_media"):
                sent = set(frame.get(key) or ())
                session[key] = [p for p in session.get(key) or () if p not in sent]
    return _ok(rid, {"status": "streaming", "turn_isolation": True})


def _send_compute_host_control(
    sid: str, *, route_name: str, command: str = "", payload: dict | None = None,
    wait: bool = True, timeout: float = 30.0, on_late_ack=None) -> dict:
    frame = dict(payload or {})
    frame.setdefault("type", "control")
    frame.setdefault("command", command)
    if wait and (session := _sessions.get(sid)) is not None:  # ty: ignore[unresolved-reference]
        # /compress or a save can follow an /undo with no turn between.
        with _history_lock(session):
            if session.pop("_host_history_cut", False):
                frame.update(history_cut=True, history=list(session["history"]))
    return _get_compute_host_supervisor().control(
        sid, route_name=route_name, payload=frame, wait=wait, timeout=timeout,
        on_late_ack=on_late_ack)


def _compute_host_ack_error(rid, ack: dict, code: int, default: str):
    """``_err`` for a ``control.error``/``error`` ack, else None."""
    if ack.get("type") in {"control.error", "error"}:
        return _err(rid, code, str(ack.get("message") or default))
    return None


def _compute_host_compress_wait_seconds(cfg: dict | None = None) -> float:
    """RPC wait budget for a compute-host compress control: the configured compression
    ceiling plus slack, capped below the desktop's RPC timeout (a fixed waiter reported
    false timeouts while the host kept working); slower acks land via the late-ack path.

    See #97948.
    """
    from agent.conversation_compression import resolve_context_compression_timeouts
    try:
        compression_cfg = (cfg if cfg is not None else _load_cfg()).get("compression", {})
    except Exception:
        compression_cfg = {}
    if not isinstance(compression_cfg, dict):
        compression_cfg = {}
    _idle, ceiling = resolve_context_compression_timeouts(compression_cfg)
    return float(min(max(ceiling + 30.0, 120.0), _COMPUTE_HOST_COMPRESS_WAIT_CAP_SECS))


def _adopt_late_compute_host_compress_ack(sid: str, session: dict, ack: dict, *, route_name: str) -> None:
    """Adopt a compress ack that arrived after its RPC waiter answered ``pending``: the only place
    the rotated session_key / history_version / mirror can land and the client's only signal
    (the same ``session.info`` + ``compacted`` edges the in-process /compress path emits). A late
    ``control.error`` goes out via ``error``."""
    with _sessions_lock:
        if _sessions.get(sid) is not session:
            return
    if not isinstance(ack, dict) or ack.get("type") in {"control.error", "error"}:
        message = str((ack or {}).get("message") or f"compute-host {route_name} failed")
        _emit("error", sid, {"message": f"compression failed: {message}"})
        _status_update(sid, "ready")
        return
    _apply_compute_host_metadata_mirror(session, ack)
    _emit("session.info", sid, _compute_host_session_info(session))
    _status_update(sid, "compacted", "✓ Context compression complete")


def _send_claimed_compute_host_control(sid: str, session: dict, *, route_name: str, command: str, compress: bool):
    """A transcript-writing control (``/compress``, ``/model``) sent under a parent-side transcript claim: the host
    works under a borrowed token while ``running`` stays False here, so without the claim the idle reaper could
    release the real lease mid-compression. Released when the ack lands; on ``queue.Empty`` (a compress waiter
    giving up) the late-ack adopter releases it instead, since the host is still writing."""
    release = _hold_transcript_claim(session)  # raises SessionNotOwned when another surface took the chat
    handed_to_late_ack = False

    def _on_late_ack(late: dict, _sid=sid) -> None:
        try:
            _adopt_late_compute_host_compress_ack(_sid, session, late, route_name=route_name)
        finally:
            release()
    try:
        return _send_compute_host_control(
            sid, route_name=route_name, command=command, wait=True,
            # compression.context_total_ceiling_seconds: the host legitimately runs that long.
            **({"timeout": _compute_host_compress_wait_seconds(), "on_late_ack": _on_late_ack} if compress else {}))
    except queue.Empty:
        handed_to_late_ack = compress
        raise
    finally:
        if not handed_to_late_ack:
            release()


def _compress_via_compute_host(rid, params: dict, session: dict) -> dict:
    """``session.compress`` for a turn-isolated session: forward ``/compress`` to the host."""
    sid = str(params.get("session_id") or "")
    focus_topic = _str_param(params, "focus_topic")
    try:
        ack = _send_claimed_compute_host_control(
            sid, session, route_name="session.compress",
            command="/compress" + (f" {focus_topic}" if focus_topic else ""), compress=True)
    except queue.Empty:
        # Waiter gave up, host still compressing; the late-ack handler adopts the rotated session when it
        # lands. Not an error (a 5019 here reported timeouts that later succeeded).
        return _ok(rid, {"status": "pending", "turn_isolation": True,
                         "message": ("compression still running in the background; "
                                     "the transcript will refresh when it finishes")})
    except SessionNotOwned:
        raise  # refused before the host was contacted: the dispatcher answers 4090, not a host failure
    except Exception as exc:
        return _err(rid, 5019, f"compute-host compress failed: {exc}")
    if (resp := _compute_host_ack_error(rid, ack, 4009, "compute-host compress failed")) is not None:
        return resp
    _apply_compute_host_metadata_mirror(session, ack)
    if isinstance(host_result := ack.get("result"), dict):
        # Host-owned result verbatim (carries `status: aborted` / `summary.aborted`).
        return _ok(rid, {**host_result, "turn_isolation": True})
    host_info = ack.get("session_info") if isinstance(ack.get("session_info"), dict) else {}
    return _ok(rid, {
        "status": "compressed", "turn_isolation": True,
        # `messages` goes top-level for the transcript replacement; don't duplicate it in the ack.
        "host_ack": {key: value for key, value in ack.items() if key != "messages"}, "info": host_info,
        "messages": _history_to_messages(ack.get("messages"), profile_home=session.get("profile_home")) if isinstance(ack.get("messages"), list) else [],
        "usage": host_info.get("usage") if isinstance(host_info.get("usage"), dict) else {}})


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
