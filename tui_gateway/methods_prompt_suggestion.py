"""Prompt-suggestion late-attach hydration and impression receipt handlers (``methods_session`` split).

Bound onto ``tui_gateway.server`` via ``method_ctx.bind_module`` from ``methods_session.register(server)``.
"""

import logging

from .method_ctx import HandlerRegistry, bind_module

logger = logging.getLogger(__name__)
_registry = HandlerRegistry()
method = _registry.method


def _attach_sidecar_prompt_suggestion(sid: str, session: dict, target: dict) -> None:
    """Attach a verified late-attach ``prompt_suggestion`` onto ``target`` when cached & idle."""
    from gateway.session_prompt_suggestion import (
        has_cached_sidecar_suggestion,
        verified_late_attach_for_session,
    )

    if not has_cached_sidecar_suggestion(sid, session):
        return
    latest_row_id = None
    try:
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is not None and session.get("session_key"):
                latest_row_id = persistence.messages.active_watermark(
                    str(session["session_key"])
                ).last_active
    except Exception:
        logger.debug("prompt suggestion watermark lookup failed for %s", sid, exc_info=True)
        latest_row_id = None
    if (late_ps := verified_late_attach_for_session(sid, session, latest_row_id=latest_row_id)) is not None:
        target["prompt_suggestion"] = late_ps


@method("prompt.suggestion.shown")
def _(rid, params: dict) -> dict:
    """Client impression receipt: mark a published suggestion as actually rendered so unshown
    late-attach drafts never poison the 20-miss backoff. Requires an attached live session and
    a matching pending offer."""
    from agent.prompt_suggestion import note_shown, note_shown_for_session

    sid = str(params.get("session_id") or "")
    turn_id_raw = params.get("turn_id")
    turn_id = turn_id_raw if isinstance(turn_id_raw, str) and turn_id_raw else None
    session = _sessions.get(sid) if sid else None
    if not isinstance(session, dict) or not turn_id:
        return _ok(rid, {"recorded": False})
    transport = current_transport()
    if transport is not None and not _session_transport_contains(session, transport):
        return _ok(rid, {"recorded": False})
    profile_id = str(session.get("profile_home") or "")
    recorded = note_shown(session.get("agent"), turn_id)
    session_key = str(session.get("session_key") or "")
    if session_key:
        recorded = note_shown_for_session(
            session_key, turn_id, profile_id=profile_id, require_pending=not recorded
        ) or recorded
    if sid != session_key:
        recorded = note_shown_for_session(
            sid, turn_id, profile_id=profile_id, require_pending=not recorded
        ) or recorded
    if session.get("_compute_host_active"):
        try:
            _send_compute_host_control(
                sid, route_name="prompt.suggestion.shown", payload={"turn_id": turn_id}, wait=False
            )
        except Exception:
            logger.debug("compute-host prompt.suggestion.shown forward failed for %s", sid, exc_info=True)
    return _ok(rid, {"recorded": bool(recorded)})


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
