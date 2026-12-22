"""A Bot Chat reply that needs the user alerts their phone; every other reply only marks it unread.

Replies to a viewer's own prompt already reach the phone through the turn's push projection
(``tui_gateway/methods_mobile_push.py``). Turns the gateway runs for a producer (a scheduled job's
report, a teammate's DM, a background completion) have no such projection, so the phone only sees
them as new messages. Two producer turns are the exception, and each records exactly one completed
run on the Bot Chat's canonical push scope, alerting as *attention* every device holding that chat's
alert lease, under the device's own preview choice:

- a turn admitted as ``attention``: a trusted producer's decision (cron bot-chat output that opens
  with ``NEEDS_YOU``, ``cron/scheduler_delivery.bot_chat_notification_category``). It alerts whether
  or not the reply keeps the marker, previewing the reply when it does and the producer's own text
  after the marker otherwise;
- any other producer turn whose final reply opens with ``NEEDS_YOU`` (the reply's own judgment).
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

NEEDS_YOU = "[NEEDS YOU]"


def needs_you_body(content) -> str | None:
    """The reply without its leading ``[NEEDS YOU]`` marker, or None when it carries none.

    Only a marker that opens the reply counts (case-insensitive); one quoted later is prose."""
    if not isinstance(content, str):
        return None
    text = content.lstrip()
    if text[:len(NEEDS_YOU)].upper() != NEEDS_YOU:
        return None
    return text[len(NEEDS_YOU):].strip()


def producer_needs_you_body(text) -> str:
    """The preview of an ``attention`` admission's own text: what follows its ``NEEDS_YOU`` marker.

    The admitted text is cron's scrubbed wrapper (``bot_chat_message``): a one-line attribution, a
    blank line, then the job's output, which opens with the marker. Preview only; the category, never
    this text, decides that the turn alerts. Empty when the text carries no marker where expected."""
    if not isinstance(text, str):
        return ''
    _attribution, separator, output = text.partition('\n\n')
    body = needs_you_body(output) if separator else None
    if body is None:
        body = needs_you_body(text)
    return body or ''


def admitted_attention(row) -> bool:
    """Whether the admission row was committed as a producer's ``attention`` decision."""
    payload = row.get('payload') if isinstance(row, dict) else None
    if not isinstance(payload, dict):
        return False
    descriptor = payload.get('local_automation_v1') or (payload.get('native_text_v1') or {}).get('automation') or {}
    return isinstance(descriptor, dict) and descriptor.get('notification_category') == 'attention'


def _canonical_root(store, session_id) -> str | None:
    """The canonical Bot Chat's root when ``session_id`` is that chat's current tip.

    The identity the mobile roster and push scope use (``methods_mobile._mobile_canonical_identity``):
    one titled, unarchived root whose compression chain ends at an unarchived tip. A reset, branched
    or retitled session is not Home, and an ambiguous title is no one's."""
    from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE

    root = store.sessions.get_by_title(CANONICAL_BOT_CHAT_TITLE)
    if root is None or root.archived:
        return None
    root_id = root.session_id
    if store.sessions.title_holder(CANONICAL_BOT_CHAT_TITLE, excluding=root_id) is not None:
        return None
    chain = store.lineage.lineage(root_id)
    if not chain or chain[0] != root_id or chain[-1] != session_id:
        return None
    tip = store.sessions.get(chain[-1])
    return root_id if tip is not None and not tip.archived else None


def _profile(home: Path):
    from hermes_cli.profiles import list_profiles
    home = home.resolve()
    return next((p for p in list_profiles(lazy_skill_count=True) if Path(p.path).resolve() == home), None)


def push_service():
    """The process's one outbox, as the mobile RPCs use it: the launch home's, for every profile."""
    import os
    import gateway.run
    from tui_gateway import mobile_push
    if os.environ.get("HERMES_COMPUTE_HOST_CHILD") == "1":
        return None  # the supervisor owns delivery, as in methods_mobile_push._mobile_push_service
    return mobile_push.service_for_home(gateway.run._hermes_home)


def _committed_reply_row_id(result) -> int | None:
    """Exact committed assistant row id from ``persisted_turn``; never guessed from storage."""
    if not isinstance(result, dict):
        return None
    persisted = result.get("persisted_turn")
    if not isinstance(persisted, dict):
        return None
    row_id = persisted.get("final_assistant_row_id")
    return row_id if type(row_id) is int and row_id > 0 else None


def record_needs_you(authority, ref, body, *, reply_row_id: int | None = None) -> bool:
    """Record the alert run for the reply the turn on ``ref`` gave; False when nothing was recorded."""
    from gateway.session_persistence import authority_persistence
    from tui_gateway.mobile_push_payloads import AlertPreview, Scope, agent_name

    store = authority_persistence(authority)
    # The physical session the turn ended in: its compression tip, after any mid-turn compression.
    tip_id = authority.physical_target(ref)
    root = _canonical_root(store, tip_id)
    if root is None:
        return False
    service = push_service()
    profile = _profile(store.scope.profile_dir) if service is not None else None
    if profile is None:
        return False
    # A profile with no presentation name is titled by its agent ("default" is Ava), never its id.
    title = profile.bot_title or profile.display_name or agent_name(profile.name)
    valid_row_id = reply_row_id if type(reply_row_id) is int and reply_row_id > 0 else None
    stored_session_id = str(tip_id) if isinstance(tip_id, str) and tip_id else ""
    preview = AlertPreview(
        title=title,
        reply=body,
        reply_row_id=valid_row_id,
        stored_session_id=stored_session_id,
    )
    scope = Scope("native", profile.name, root)
    run = service.start_run(scope, preview=preview, listed=True)
    return service.record(scope, run["run_id"], "needs-you", "complete", preview=preview, category="attention")


def _bot_retry_attempt(row) -> bool:
    """Whether the row is a Bot Chat delivery's one automatic retry (``session_bot._retry_identity``)."""
    request_id = row.get('request_id') if isinstance(row, dict) else None
    return isinstance(request_id, str) and request_id.startswith('bot:') and request_id.endswith(':retry')


async def alert_for_producer_turn(authority, ref, row, response, result) -> None:
    """The one alert a finished producer turn may record (none for a viewer's or API turn; the caller
    filters those).

    - Admitted as ``attention`` (a trusted producer's decision): alerts on the delivery's FIRST attempt
      whatever its outcome, with or without a reply, so a decision always reaches the phone exactly
      once. A failed attempt previews the producer's own text (its reply is an error); the delivery's
      automatic retry (``session_bot._maybe_retry``) never alerts again.
    - Otherwise: a settled, non-failed reply that opens with the marker alerts (the reply's judgment).
    """
    failed = bool(result.get('failed') or result.get('error'))  # the settlement predicate (session_results)
    committed_row_id = None if failed else _committed_reply_row_id(result)
    if admitted_attention(row):
        if _bot_retry_attempt(row):
            return
        text = row['payload'].get('text', '') if isinstance(row.get('payload'), dict) else ''
        await notify_if_needed(
            authority, ref, None if failed else response,
            attention_text=text, reply_row_id=committed_row_id,
        )
    elif response and not result.get('failed'):
        await notify_if_needed(authority, ref, response, reply_row_id=committed_row_id)


async def notify_if_needed(
    authority, ref, content, *, attention_text=None, reply_row_id: int | None = None,
) -> None:
    """Best effort, for a producer turn's final reply: a failed projection never fails the turn.

    ``attention_text`` is the admitted text of an ``attention`` turn: it alerts even when the reply
    lacks the marker (or is empty), and still exactly once when the reply has it too.
    ``reply_row_id`` is attached ONLY when the alert body came from a genuinely committed assistant
    reply (never when emitting fallback ``attention_text``)."""
    body = needs_you_body(content)
    effective_row_id = reply_row_id
    if body is None and attention_text is not None:
        body = producer_needs_you_body(attention_text)
        effective_row_id = None
    if body is None or getattr(authority, "persistence", None) is None:
        return
    try:
        await asyncio.to_thread(record_needs_you, authority, ref, body, reply_row_id=effective_row_id)
    except Exception as error:  # health: allow BLE001 -- projection only; exception text can carry private paths
        logger.warning("Bot Chat needs-you alert unavailable (%s)", type(error).__name__)
