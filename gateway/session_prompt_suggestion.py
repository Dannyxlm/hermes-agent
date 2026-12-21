"""Next-prompt suggestions for BOTH canonical session-authority AND legacy mobile sidecar sessions.

One shared warm-cache predictor (:mod:`agent.prompt_suggestion`) with two thin publication hooks:
1. Canonical session authority (:func:`retire_or_offer_at_idle`, :func:`offer_after_idle`, :func:`publish_suggestion`).
2. Legacy mobile/desktop sidecar in ``tui_gateway`` (:func:`offer_after_sidecar_idle`,
   :func:`publish_sidecar_suggestion`), ensuring Hermex Ava iOS receives both live ``prompt.suggestion``
   frames AND verified late-attach hydration on ``session.resume`` / ``session.stream.snapshot`` even when
   ``ws.scope["hermes.session_authority_disabled"] = True``, including under compute-host isolation.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from agent.memory_provider import spawn_context_thread

from agent.prompt_suggestion import (
    has_pending_capture,
    has_restricted_context,
    is_direct_interactive_session,
    is_eligible_session_lineage,
    late_attach_store,
    note_published,
    predict_with_audit,
    take_capture,
)

logger = logging.getLogger(__name__)


def _receipt_rows(receipt: Any) -> tuple[Optional[int], Optional[int]]:
    """Return ``(user_row_id, final_assistant_row_id)`` from a complete persisted_turn receipt."""
    if not isinstance(receipt, dict) or not receipt.get("complete"):
        return None, None
    uid = receipt.get("user_row_id")
    aid = receipt.get("final_assistant_row_id")
    return (
        uid if type(uid) is int and uid > 0 else None,
        aid if type(aid) is int and aid > 0 else None,
    )


def _canonical_profile_id(authority: Any) -> str:
    return str(getattr(authority, "profile_id", "") or getattr(authority, "profile_home", "") or "")


def _sidecar_profile_id(session: dict) -> str:
    return str(session.get("profile_home") or "")


def _canonical_store(authority: Any) -> Any:
    return getattr(authority, "persistence", None) or getattr(authority, "store", None)


def _canonical_physical_tip(authority: Any, ref: Any) -> str:
    fn = getattr(authority, "physical_target", None)
    if callable(fn):
        try:
            tip = fn(ref)
            if isinstance(tip, str) and tip:
                return tip
        except Exception:
            logger.debug(
                "prompt suggestion: physical_target fallback for %s",
                getattr(ref, "session_id", ""),
                exc_info=True,
            )
    return str(getattr(ref, "session_id", "") or "")


def _active_watermark_row_id(store: Any, session_id: str) -> Optional[int]:
    """Read the authoritative durable newest active row id; returns None on any unavailability."""
    if store is None or not session_id:
        return None
    messages = getattr(store, "messages", None)
    watermark_fn = getattr(messages, "active_watermark", None) if messages is not None else None
    if not callable(watermark_fn):
        return None
    try:
        wm = watermark_fn(session_id)
        last_active = getattr(wm, "last_active", None)
        return last_active if type(last_active) is int and last_active > 0 else None
    except Exception:
        logger.debug("prompt suggestion: active_watermark unavailable for %s", session_id, exc_info=True)
        return None


def retire_or_offer_at_idle(authority, ref, live) -> None:
    """The canonical drain's idle exit: retire when due, else offer the last turn's suggestion off-loop."""
    from gateway.session_retirement import retire_at_idle
    if not retire_at_idle(authority, ref, live) and getattr(live, "closed_stamp", None) is None:
        offer_after_idle(authority, ref, live)


def _canonical_session_eligible(authority, ref) -> bool:
    store = _canonical_store(authority)
    if store is None:
        return False
    return is_eligible_session_lineage(store, ref.session_id)


def offer_after_idle(authority, ref, live) -> None:
    """Start an idle canonical session's prediction for its last turn, if eligible. Never blocks drain."""
    try:
        agent = authority.agent(ref)
    except Exception:  # health: allow BLE001 -- no resident agent here
        logger.debug("prompt suggestion: no agent for %s", ref.session_id, exc_info=True)
        return
    try:
        with live.event_stream.lock:
            anchor = live.event_stream.settled_turn
            receipt = getattr(live.event_stream, "settled_receipt", None)
        if anchor is None or agent is None or not has_pending_capture(agent):
            return
        if not _canonical_session_eligible(authority, ref):
            return
        capture = take_capture(agent)
        if capture is None:
            return
        if has_restricted_context(agent, capture.messages):
            return
        user_row_id, final_assistant_row_id = _receipt_rows(receipt)
        # Allow generation without an active transport ONLY when a complete persisted receipt exists
        # for verified late-attach delivery; otherwise require an attached viewer like upstream.
        has_live_viewer = bool(live.event_stream.fanout.has_transports())
        if not has_live_viewer and final_assistant_row_id is None:
            return

        def run():
            try:
                text, audit_info = capture.context.copy().run(predict_with_audit, capture)
                if text:
                    publish_suggestion(
                        authority,
                        ref.session_id,
                        live,
                        anchor,
                        text,
                        capture,
                        user_row_id=user_row_id,
                        final_assistant_row_id=final_assistant_row_id,
                        audit_info=audit_info,
                    )
            except Exception:  # health: allow BLE001 -- best effort on daemon thread
                logger.warning("prompt suggestion for %s failed", ref.session_id, exc_info=True)

        spawn_context_thread(
            run, name=f"prompt-suggestion-{ref.session_id[:12]}", daemon=True,
        ).start()
    except Exception:  # health: allow BLE001 -- drain must continue
        logger.warning("prompt suggestion for %s not started", ref.session_id, exc_info=True)


def publish_suggestion(
    authority,
    session_id: str,
    live,
    anchor,
    text: str,
    capture=None,
    *,
    user_row_id: Optional[int] = None,
    final_assistant_row_id: Optional[int] = None,
    audit_info: Optional[dict[str, Any]] = None,
) -> bool:
    """Publish ``text`` for ``anchor`` only while the canonical session is still idle on that turn."""
    profile_id = _canonical_profile_id(authority)
    with live.event_stream.lock:
        if authority.sessions.get(session_id) is not live or live.event_stream.settled_turn is not anchor:
            return False
        turn_id = anchor[1].turn_id
        if final_assistant_row_id is not None:
            late_attach_store.put(
                session_id,
                text=text,
                turn_id=turn_id,
                final_assistant_row_id=final_assistant_row_id,
                user_row_id=user_row_id,
                profile_id=profile_id,
            )
        published = bool(live.event_stream.publish(
            session_id, {"text": text, "turn_id": turn_id}, event_type="prompt.suggestion"))
        if (published or final_assistant_row_id is not None) and capture is not None:
            note_published(capture, text, turn_id=turn_id, shown_immediately=False, audit_info=audit_info)
        return published or final_assistant_row_id is not None


def _sidecar_session_eligible(session: dict, persistence: Any = None) -> bool:
    """Verify a legacy tui_gateway sidecar session is an ordinary human interactive session."""
    if not isinstance(session, dict) or session.get("_closing"):
        return False
    if session.get("voice_turn") or session.get("one_turn_model_restore") is not None:
        return False
    if session.get("_hosted_room_task") is not None:
        return False
    session_key = str(session.get("session_key") or "")
    if persistence is None or not session_key:
        return False
    return is_eligible_session_lineage(persistence, session_key)


def offer_after_sidecar_idle(
    sid: str,
    session: dict,
    turn_id: str,
    persisted_turn: Optional[dict],
    *,
    emit_fn: Callable[[str, str, dict[str, Any]], Any],
    persistence: Any = None,
) -> bool:
    """Legacy mobile/desktop sidecar hook (runs off-loop once a tui_gateway turn settles idle)."""
    try:
        if not _sidecar_session_eligible(session, persistence=persistence):
            return False
        with session["history_lock"]:
            if session.get("running") or session.get("_closing") or session.get("_settled_turn_id") != turn_id:
                return False
            if session.get("_settled_restricted"):
                return False
            agent = session.get("agent")
            capture = take_capture(agent) if agent is not None else None
        if capture is None or has_restricted_context(agent, capture.messages):
            return False
        user_row_id, final_assistant_row_id = _receipt_rows(persisted_turn)

        def run():
            try:
                text, audit_info = capture.context.copy().run(predict_with_audit, capture)
                if text:
                    publish_sidecar_suggestion(
                        sid,
                        session,
                        turn_id,
                        text,
                        capture=capture,
                        emit_fn=emit_fn,
                        user_row_id=user_row_id,
                        final_assistant_row_id=final_assistant_row_id,
                        audit_info=audit_info,
                    )
            except Exception:  # health: allow BLE001 -- best effort
                logger.warning("sidecar prompt suggestion for %s failed", sid, exc_info=True)

        spawn_context_thread(
            run, name=f"prompt-suggestion-sidecar-{sid[:12]}", daemon=True,
        ).start()
        return True
    except Exception:  # health: allow BLE001
        logger.warning("sidecar prompt suggestion for %s not started", sid, exc_info=True)
        return False


def publish_sidecar_suggestion(
    sid: str,
    session: dict,
    turn_id: str,
    text: str,
    *,
    emit_fn: Callable[[str, str, dict[str, Any]], Any],
    capture=None,
    user_row_id: Optional[int] = None,
    final_assistant_row_id: Optional[int] = None,
    audit_info: Optional[dict[str, Any]] = None,
) -> bool:
    """Publish ``prompt.suggestion`` on a legacy sidecar session only while still idle on ``turn_id``.
    Transport writes run OUTSIDE ``history_lock`` so slow sockets never block turn state."""
    session_key = str(session.get("session_key") or sid)
    profile_id = _sidecar_profile_id(session)
    with session["history_lock"]:
        if session.get("running") or session.get("_closing") or session.get("_settled_turn_id") != turn_id:
            return False
        compute_transport = session.get("_compute_host_transport")
        if final_assistant_row_id is not None:
            late_attach_store.put(
                session_key,
                text=text,
                turn_id=turn_id,
                final_assistant_row_id=final_assistant_row_id,
                user_row_id=user_row_id,
                profile_id=profile_id,
            )
            if sid != session_key:
                late_attach_store.put(
                    sid,
                    text=text,
                    turn_id=turn_id,
                    final_assistant_row_id=final_assistant_row_id,
                    user_row_id=user_row_id,
                    profile_id=profile_id,
                )
        if capture is not None:
            note_published(capture, text, turn_id=turn_id, shown_immediately=False, audit_info=audit_info)
    # Mirror verified late-attach receipt to parent gateway when executing inside a compute-host child.
    if compute_transport is not None and final_assistant_row_id is not None:
        try:
            compute_transport.write({
                "jsonrpc": "2.0",
                "method": "compute_host.prompt_suggestion",
                "params": {
                    "session_id": sid,
                    "session_key": session_key,
                    "profile_id": profile_id,
                    "text": text,
                    "turn_id": turn_id,
                    "final_assistant_row_id": final_assistant_row_id,
                    "user_row_id": user_row_id,
                },
            })
        except Exception:  # health: allow BLE001 -- best-effort parent mirror
            logger.debug("compute_host.prompt_suggestion mirror failed for %s", sid, exc_info=True)
    emit_fn("prompt.suggestion", sid, {"text": text, "turn_id": turn_id})
    return True


def has_cached_sidecar_suggestion(sid: str, session: Optional[dict]) -> bool:
    """Fast O(1) pre-check before opening SQLite on resume/snapshot."""
    if not session or session.get("running") or session.get("_closing"):
        return False
    profile_id = _sidecar_profile_id(session)
    session_key = str(session.get("session_key") or sid)
    return late_attach_store.has_any_entry((session_key, sid), profile_id=profile_id)


def verified_late_attach_for_session(
    sid: str,
    session: Optional[dict],
    *,
    latest_row_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Return a verified late-attach ``prompt_suggestion`` dict for an idle session, else None.
    Fails CLOSED when the session is running, closing, or ``latest_row_id`` is missing/mismatched."""
    if not session or session.get("running") or session.get("_closing"):
        return None
    if latest_row_id is None or type(latest_row_id) is not int or latest_row_id <= 0:
        return None
    profile_id = _sidecar_profile_id(session)
    session_key = str(session.get("session_key") or sid)
    for key in (session_key, sid):
        if key:
            found = late_attach_store.get_verified(
                key,
                latest_row_id=latest_row_id,
                require_receipt=True,
                profile_id=profile_id,
            )
            if found is not None:
                return found
    return None


def verified_late_attach_for_canonical(
    authority,
    ref,
    live,
    *,
    running: bool = False,
) -> Optional[dict[str, Any]]:
    """Return a verified late-attach ``prompt_suggestion`` dict for an idle canonical session, else None.
    Zero DB I/O when nothing is cached; fails CLOSED if persistence or watermark lookup is unavailable."""
    if running or live is None or getattr(live, "closed_stamp", None) is not None:
        return None
    profile_id = _canonical_profile_id(authority)
    if not late_attach_store.has_entry(ref.session_id, profile_id=profile_id):
        return None
    store = _canonical_store(authority)
    physical_tip = _canonical_physical_tip(authority, ref)
    latest_row_id = _active_watermark_row_id(store, physical_tip)
    if latest_row_id is None:
        return None
    return late_attach_store.get_verified(
        ref.session_id,
        latest_row_id=latest_row_id,
        require_receipt=True,
        profile_id=profile_id,
    )
