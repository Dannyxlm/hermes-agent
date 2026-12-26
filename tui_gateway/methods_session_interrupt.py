"""Interrupt / steer / redirect session handlers (``methods_session`` split).

Moved verbatim from ``tui_gateway/methods_session.py`` (file-line ratchet #68779): the
bodies close over server.py globals through ``method_ctx.bind_module`` exactly as before —
``@method`` registration, ``_session_arg`` wrapping and module publication all still run
from the parent's ``register()`` via ``HandlerRegistry``.
"""

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

def _resume_wake_after_interrupt() -> None:
    """Re-arm a wake lease held by the interrupt caller or a voice capture.

    ``_wake_resume_if_owner`` no-ops unless that object holds the lease, so an
    in-progress capture owned by someone else is not stolen. Interrupt already
    silenced TTS before it can return an error; this matches that cut. A
    ``not_interrupted`` hosted-task mismatch must not call it.
    """
    with _voice_sid_lock:
        voice_owner = _voice_wake_owner
    seen = []
    for owner in (_caller_transport(), voice_owner):
        if owner is None or any(owner is item for item in seen):
            continue
        seen.append(owner)
        _wake_resume_if_owner(owner)


# ── interrupt / steer / redirect ─────────────────────────────────────
def _note_user_input(session: dict) -> None:
    """Mark the running turn as touched by the user (also covers compute-host turns, whose agent
    flag never reaches this process); popped by the turn's own finally."""
    with session["history_lock"]:
        if session.get("running"):
            session["_turn_user_input"] = True


def _note_turn_pause(session: dict, resume: bool) -> None:
    """``resume``: the caller pauses the running turn and continues it itself, so its completion says ``paused``
    (``prompt_turn._complete_turn_payload``). A plain interrupt (the user's Stop) for the same turn wins. Kept on
    the turn's inflight record (``_pause``; never in ``_inflight_snapshot``): a copy of the record (an accepted
    steer or redirect) carries it, and a mark the turn never consumed cannot reach a later turn."""
    with session["history_lock"]:
        turn = session.get("inflight_turn") if session.get("running") else None
        if isinstance(turn, dict) and not (resume and "_pause" in turn):
            turn["_pause"] = resume


def _recover_unreachable_compute_host_turn(sid: str, session: dict, inflight_at_interrupt) -> None:
    """Stop on a compute host that is gone (broken pipe, respawn exhausted, #82603).

    The failed dial raised before ``_interrupt_session_turn`` purged the queue, and no ``turn.end`` will ever
    clear ``running``, so every later submit would queue forever. Clear the turn only when the supervisor owes
    no completion for it and the inflight dict is still the one this Stop saw (a successor turn keeps its own).
    The probe runs outside ``history_lock``: compute-host calls never run under it.
    """
    try:
        pending = _get_compute_host_supervisor().has_pending_turn(sid)
    except Exception as exc:  # health: allow BLE001 -- an unreadable supervisor is not proof the turn ended; fail closed
        logger.warning("session.interrupt: compute-host pending-turn probe failed for %s: %s", sid, exc)
        pending = True
    with session["history_lock"]:
        session["_turn_cancel_requested"] = True
        cancelled = ([session["queued_prompt"]] if session.get("queued_prompt") else []) + list(session.get("queued_prompts") or [])
        session["queued_prompt"] = None
        session.pop("queued_prompts", None)
        session["_queued_prompt_generation"] = int(session.get("_queued_prompt_generation", 0)) + 1
        inflight_now = session.get("inflight_turn")
        if not pending and session.get("running") and inflight_now is not None and inflight_now is inflight_at_interrupt:
            session["running"] = False
            _clear_inflight_turn(session)
    _dispose_local_queue(session, cancelled, "cancelled")
    for envelope in cancelled:
        _restore_refused_queued_attachments(envelope, sid)
    _clear_pending(sid)
    with contextlib.suppress(Exception):
        _announce_cancelled_gateway_approvals(session, "interrupt", session_id=sid)
        from approval.gate import resolve_gateway_approval
        resolve_gateway_approval(session["session_key"], "deny", resolve_all=True)


@method("session.interrupt")
def _(rid, params: dict) -> dict:
    if params.get("_mobile_expected_record") is not None:
        try:
            scoped = _mobile_scope(params["_mobile_scope_params"])[3]
            if scoped is not params["_mobile_expected_record"]:
                raise ValueError("runtime changed")
        except (ValueError, FileNotFoundError, KeyError):
            return _err(rid, 4400, "mobile runtime changed; reopen canonical Bot Chat")
    if params.get("_mobile_expected_record") is None:
        _tts_stream_stop()  # Desktop keypress barge-in silences process-global voice.
    resume_wake = True
    try:
        session, err = _sess_nowait(params, rid)
        if err:
            return err
        if expected := _str_param(params, "expected_hosted_task_id"):
            with session["history_lock"]:
                task = session.get("_hosted_room_task")
                if not (session.get("running") and isinstance(task, dict) and task.get("task_id") == expected):
                    resume_wake = False
                    return _ok(rid, {"status": "not_interrupted", "interrupted": False})
        sid = str(params.get("session_id") or "")
        # A relay never owns the local running slot. Its stale pending cache must not
        # divert Stop away from a later local turn after the owner/relay has gone.
        if params.get("admission_id") is not None or (not session.get("running") and any(
                not r.get('observed_only') and r["receipt"].get("status") != "terminal"
                for r in session.get("_forwarded_admissions", {}).values())):
            return _interrupt_forwarded(rid, sid, session, params)
        _note_user_input(session)
        _note_turn_pause(session, params.get("resume") is True)
        if _session_uses_compute_host(session):
            with session["history_lock"]:
                inflight_at_interrupt = session.get("inflight_turn")
            try:
                _interrupt_session_turn(sid, session, request_id=f"interrupt-{rid}")
            except Exception as exc:  # health: allow BLE001 -- the bridge raises transport-specific errors unknown here; logged, and Stop recovers the session instead of failing
                logger.warning("session.interrupt: compute-host interrupt failed for %s: %s", sid, exc)
                _recover_unreachable_compute_host_turn(sid, session, inflight_at_interrupt)
            return _ok(rid, {"status": "interrupted", "turn_isolation": True})
        # No agent wait: a turn parked on the deferred build already honors _turn_cancel_requested. Waiting here
        # failed Stop with 5032 once the build failed or outlived 30s (and started a build for a lazy session), so
        # the Desktop, which interrupts before session.close, could not delete such a session (#133262).
        _interrupt_session_turn(sid, session)
        # Retire the crash-recovery marker NOW: until the run thread's finally, a backend exit looks like a crash
        # and session.resume auto-continues the turn the user just stopped (the extra key covers compression
        # rotating session_key mid-turn).
        with session["history_lock"]:
            active_marker_key = str(session.pop("_active_turn_marker_key", "") or "")
        _retire_turn_marker(session, active_marker_key)
        return _ok(rid, {"status": "interrupted"})
    finally:
        if resume_wake:
            try:
                _resume_wake_after_interrupt()
            except Exception:
                logger.debug("session.interrupt wake resume failed", exc_info=True)


def _forwarded_control(rid, sid, session, verb, admission_id, generation=None, *, stop=False):
    from tui_gateway.owner_forward import cached_blocking_unknown, control_forwarded, pending_submissions
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError
    from websockets.exceptions import WebSocketException
    try:
        result = control_forwarded(session, verb, admission_id, generation, stop=stop)
    except AuthorityRefusal as exc:
        return _err(rid, 4090, exc.reason, data={"reason": exc.reason})
    except GatewayRPCError as exc:
        return _err(rid, 4090, str(exc), data=exc.data)
    except (GatewayClientError, OSError, RuntimeError, TimeoutError, WebSocketException) as exc:
        with session['history_lock']:
            record = session.get('_forwarded_admissions', {}).get(admission_id)
            if record is not None and record.get('observed_only'):
                record['receipt'] = {**record['receipt'], 'controls': []}
        return _err(rid, 4090, str(exc), data={"reason": "SESSION_OWNER_UNCONFIRMED"})
    finally:
        _emit("session.info", sid, {"stored_session_id": session.get("session_key"),
                                    "pending_submissions": pending_submissions(session),
                                    "blocking_unknown": cached_blocking_unknown(session)})
    return _ok(rid, result)


def _interrupt_forwarded(rid, sid, session, params):
    """Stop only this window's forwarded admissions, never the unrelated owner turn ahead of them."""
    with session["history_lock"]:
        records = list(session.get("_forwarded_admissions", {}).items())
    selected = params.get("admission_id")
    if selected is None:
        records = [(aid, row) for aid, row in records if not row.get('observed_only')]
    if selected is not None:
        records = [(aid, row) for aid, row in records if aid == selected]
        if not records:
            return _err(rid, 4090, "not_found", data={"reason": "not_found"})
    first_error = None
    for aid, record in records:
        status = record["receipt"].get("status")
        if status == "terminal":
            continue
        # Select cancel vs interrupt only after refreshing this exact admission. An
        # unknown/stale predecessor must not starve controls for the remaining FIFO.
        reply = _forwarded_control(rid, sid, session, "session.interrupt", aid,
                                   params.get("execution_generation"), stop=True)
        if "error" in reply and first_error is None:
            first_error = reply
    return first_error or _ok(rid, {"status": "interrupted"})


def _forwarded_method(name):
    @method(name)
    def _(rid, params):
        session, err = _sess_nowait(params, rid)
        if err:
            return err
        if not isinstance(params.get("admission_id"), str) or not params["admission_id"]:
            return _err(rid, 4002, "admission_id is required")
        if name == "prompt.resolve_unknown" and not isinstance(params.get("execution_generation"), int):
            return _err(rid, 4002, "execution_generation is required")
        return _forwarded_control(rid, str(params["session_id"]), session, name,
                                  params["admission_id"], params.get("execution_generation"))


for _forwarded_verb in ("prompt.cancel", "prompt.resolve_unknown", "prompt.receipt"):
    _forwarded_method(_forwarded_verb)


def _apply_correction(rid, session: dict, verb: str, text: str, accepted_status: str,
                      voice: str | None = None) -> dict:
    """``agent.<verb>(text)``; on acceptance record it on the live turn (mid-turn resume rebuilds the bubble)
    and purge queued self-copies so post-turn drain cannot re-fire the old prompt. ``voice``: the client
    heard it said aloud (``params.voice_aside``, agent/voice_turn_route.py)."""
    try:
        accepted = getattr(session["agent"], verb)(text, **({"voice": voice} if voice else {}))
    except Exception as exc:
        return _err(rid, 5000, f"{verb} failed: {exc}")
    if accepted:
        with session["history_lock"]:
            _record_inflight_correction(session, text)
            # #84417: steer does not cancel the live original, but a server queue self-copy of that original
            # must still not re-fire after settle (same class as redirect).
            # #84417: purge server-queue self-duplicates of the live original so post-turn drain cannot
            # restart the pre-correction prompt.
            _drop_queued_duplicates_of_inflight_user(session)
            session["last_active"] = time.time()
    return _ok(rid, {"status": accepted_status if accepted else "rejected", "text": text})



def _correction_method(name: str, verb: str, accepted_status: str, supported, unsupported: str):
    """steer/redirect RPC: ``params.text`` (4002, checked before the session) into a live session;
    ``supported(agent)`` gates 4010."""
    @method(name)
    def _(rid, params: dict) -> dict:
        text = (params.get("text") or "").strip()
        attachments = params.get("attachments")
        if attachments is not None and verb != "steer":
            return _err(rid, 4002, "attachments are only accepted by session.steer")  # ty: ignore[unresolved-reference]  # method_ctx binds server globals
        if not text and not attachments:
            return _err(rid, 4002, "text is required")
        from agent.voice_turn_route import voice_aside_mode  # bodies run on server.py's globals
        voice = voice_aside_mode(params.get("voice_aside"))
        session, err = _sess_nowait(params, rid)
        if err:
            return err
        _note_user_input(session)
        agent = session.get("agent")
        # Redirect during the turn-build window (running=True, agent None): queue for the next turn instead of
        # a misleading 4010 the client swallows into a lost follow-up.
        if verb == "redirect" and agent is None and session.get("running"):
            return _queue_correction(rid, params["session_id"], session, text)
        # Compression in flight: queue instead of steering/redirecting. A correction that
        # reaches the provider mid-compression aborts the compression (explicit_interrupt)
        # — the follow-up kills the turn that would answer it (#61042). Queued here, it
        # drains when compression finishes (the Discord-gateway contract; mirrors the
        # interrupt→queue demotion in gateway/run_busy.py for the channel busy path).
        if _session_compression_in_flight(session):
            return _queue_correction(rid, params["session_id"], session, text)
        # Turn-end job suggestion card settling (in-process or compute host): nothing reads a
        # steer/redirect anymore; queue durably and dismiss the optional card so the follow-up runs now.
        if (getattr(agent, "_job_card_settling", False) is True
                or (agent is None and session.get("running") and _has_optional_compute_host_card(session))):
            return _queue_correction(rid, params["session_id"], session, text)
        if not supported(agent):
            return _err(rid, 4010, unsupported)
        # An idle agent accepts steer() but only the next turn drains it, spliced after an old tool
        # row (#64578). 'rejected' makes the client queue it as a normal next prompt.
        if verb == "steer" and not session.get("running"):
            return _ok(rid, {"status": "rejected", "text": text})
        if attachments is not None:
            # Same validation and immutable capture as the owner's session.steer (prompt.submit's shape).
            from gateway.session_busy_controls import steer_media_text
            from gateway.session_ingress_media import admit_attachments
            from persistence.core.errors import AuthorityRefusal
            try:
                committed = admit_attachments(attachments)["attachments_v1"]
            except AuthorityRefusal:
                return _err(rid, 4002, "invalid attachments")  # ty: ignore[unresolved-reference]  # method_ctx binds server globals
            delivered = steer_media_text(text, [ref["path"] for ref in committed["media"]], committed["media_types"])
            response = _apply_correction(rid, session, verb, delivered, accepted_status, voice)
            if isinstance(response.get("result"), dict):
                response["result"]["text"] = text  # the ack echoes what the client sent
            return response
        return _apply_correction(rid, session, verb, text, accepted_status, voice)


def _queue_correction(rid, sid, session, text):
    reply = _handle_busy_submit(rid, sid, session, text, current_transport() or _stdio_transport,
                               queued=True, image_paths=[])
    # "streaming": the live turn's own words, so nothing was queued and the client keeps them.
    if reply is None or reply.get("result", {}).get("status") == "streaming":
        return _ok(rid, {"status": "rejected", "text": text})
    if "result" in reply:
        reply["result"]["text"] = text
    return reply


# Inject text into the next tool result without interrupting (AIAgent.steer(): no new user turn, no role
# alternation violation).
_correction_method("session.steer", "steer", "queued", lambda agent: hasattr(agent, "steer"),
                   "agent does not support steer")
# Redirect the active model turn while preserving valid work/context.
_correction_method("session.redirect", "redirect", "redirected",
                   lambda agent: getattr(agent, "_supports_active_turn_redirect", False) is True
                   and hasattr(agent, "redirect"), "agent does not support active-turn redirect")


def register(server) -> None:
    """Publish this module's helpers onto ``server`` (rebound to its globals) and install handlers."""
    bind_module(globals(), server, skip=("_",))
