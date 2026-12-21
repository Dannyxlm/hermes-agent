"""Next-prompt suggestions for BOTH canonical session-authority AND legacy mobile sidecar sessions.

One shared warm-cache predictor (:mod:`agent.prompt_suggestion`) with two thin publication hooks:
1. Canonical session authority (:func:`retire_or_offer_at_idle`, :func:`offer_after_idle`, :func:`publish_suggestion`).
2. Legacy mobile/desktop sidecar in ``tui_gateway`` (:func:`offer_after_sidecar_idle`,
   :func:`publish_sidecar_suggestion`), ensuring Hermex Ava iOS receives both live ``prompt.suggestion``
   frames AND verified late-attach hydration on ``session.resume`` / ``session.stream.snapshot`` even when
   ``ws.scope["hermes.session_authority_disabled"] = True``.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from agent.prompt_suggestion import (
    is_direct_interactive_session,
    is_eligible_session_lineage,
    late_attach_store,
    note_published,
    predict_with_audit,
    take_capture,
)

logger = logging.getLogger(__name__)


def _receipt_rows(receipt: Any) -> tuple[Optional[int], Optional[int], bool]:
    """Return ``(user_row_id, final_assistant_row_id, restricted_context)`` from a persisted_turn receipt."""
    if not isinstance(receipt, dict) or not receipt.get("complete"):
        return None, None, bool(isinstance(receipt, dict) and receipt.get("restricted_context"))
    uid = receipt.get("user_row_id")
    aid = receipt.get("final_assistant_row_id")
    restricted = bool(receipt.get("restricted_context"))
    return (
        uid if type(uid) is int and uid > 0 else None,
        aid if type(aid) is int and aid > 0 else None,
        restricted,
    )


def retire_or_offer_at_idle(authority, ref, live) -> None:
    """The canonical drain's idle exit: retire when due, else offer the last turn's suggestion off-loop."""
    from gateway.session_retirement import retire_at_idle
    if not retire_at_idle(authority, ref, live) and getattr(live, "closed_stamp", None) is None:
        offer_after_idle(authority, ref, live)


def _canonical_session_eligible(authority, ref) -> bool:
    store = getattr(authority, "persistence", None) or getattr(authority, "store", None)
    if store is None:
        return True
    return is_eligible_session_lineage(store, ref.session_id)


def offer_after_idle(authority, ref, live) -> None:
    """Start an idle canonical session's prediction for its last turn, if eligible. Never blocks drain."""
    try:
        agent = authority.agent(ref)
    except Exception:  # health: allow BLE001 -- no resident agent here
        logger.debug("prompt suggestion: no agent for %s", ref.session_id, exc_info=True)
        return
    try:
        capture = take_capture(agent) if agent is not None else None
        if capture is None:
            return
        with live.event_stream.lock:
            anchor = live.event_stream.settled_turn
            receipt = getattr(live.event_stream, "settled_receipt", None)
        if anchor is None:
            return
        user_row_id, final_assistant_row_id, restricted = _receipt_rows(receipt)
        if restricted:
            return
        if not _canonical_session_eligible(authority, ref):
            return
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

        threading.Thread(  # health: allow HX012 -- request runs in turn's captured context
            target=run, name=f"prompt-suggestion-{ref.session_id[:12]}", daemon=True,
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
    if persistence is not None and session_key:
        return is_eligible_session_lineage(persistence, session_key)
    source = session.get("source")
    if source and not is_direct_interactive_session({"source": source, "created_source": source}):
        return False
    return True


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
        agent = session.get("agent")
        capture = take_capture(agent) if agent is not None else None
        if capture is None:
            return False
        user_row_id, final_assistant_row_id, restricted = _receipt_rows(persisted_turn)
        if restricted:
            return False
        if not _sidecar_session_eligible(session, persistence=persistence):
            return False
        with session["history_lock"]:
            if session.get("running") or session.get("_settled_turn_id") != turn_id:
                return False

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

        threading.Thread(  # health: allow HX012
            target=run, name=f"prompt-suggestion-sidecar-{sid[:12]}", daemon=True,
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
    """Publish ``prompt.suggestion`` on a legacy sidecar session only while still idle on ``turn_id``."""
    session_key = str(session.get("session_key") or sid)
    with session["history_lock"]:
        if session.get("running") or session.get("_closing") or session.get("_settled_turn_id") != turn_id:
            return False
        if final_assistant_row_id is not None:
            late_attach_store.put(
                session_key,
                text=text,
                turn_id=turn_id,
                final_assistant_row_id=final_assistant_row_id,
                user_row_id=user_row_id,
            )
            if sid != session_key:
                late_attach_store.put(
                    sid,
                    text=text,
                    turn_id=turn_id,
                    final_assistant_row_id=final_assistant_row_id,
                    user_row_id=user_row_id,
                )
        emit_fn("prompt.suggestion", sid, {"text": text, "turn_id": turn_id})
        if capture is not None:
            note_published(capture, text, turn_id=turn_id, shown_immediately=False, audit_info=audit_info)
        return True


def verified_late_attach_for_session(
    sid: str,
    session: Optional[dict],
    *,
    latest_row_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Return a verified late-attach ``prompt_suggestion`` dict for an idle session, else None.
    Fails closed when the session is running, closing, or ``latest_row_id`` does not match."""
    if not session or session.get("running") or session.get("_closing"):
        return None
    session_key = str(session.get("session_key") or sid)
    if latest_row_id is None:
        receipt = session.get("_settled_persisted_turn")
        if isinstance(receipt, dict) and receipt.get("complete"):
            rid = receipt.get("final_assistant_row_id")
            if type(rid) is int and rid > 0:
                latest_row_id = rid
    for key in (session_key, sid):
        if key:
            found = late_attach_store.get_verified(key, latest_row_id=latest_row_id, require_receipt=True)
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
    """Return a verified late-attach ``prompt_suggestion`` dict for an idle canonical session, else None."""
    if running or live is None or getattr(live, "closed_stamp", None) is not None:
        return None
    latest_row_id: Optional[int] = None
    store = getattr(authority, "persistence", None) or getattr(authority, "store", None)
    if store is not None:
        try:
            getter = getattr(store, "get_latest_message_row_id", None)
            if callable(getter):
                rid = getter(ref.session_id)
                if type(rid) is int and rid > 0:
                    latest_row_id = rid
        except Exception:  # health: allow BLE001 -- fall back to receipt row id
            latest_row_id = None
    if latest_row_id is None:
        with live.event_stream.lock:
            receipt = getattr(live.event_stream, "settled_receipt", None)
        _, aid, restricted = _receipt_rows(receipt)
        if restricted:
            return None
        latest_row_id = aid
    return late_attach_store.get_verified(
        ref.session_id,
        latest_row_id=latest_row_id,
        require_receipt=True,
    )
