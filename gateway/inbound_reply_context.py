"""Model-facing pointer for an inbound reply (``[Replying to: "..."]``).

A reply to a cron delivery quotes a past scheduled report. Pasted in as a bare quote, its
action items ("deploy now", "rotate the key") read as the user's current request and revive
work the user never asked for again (#26714). Such a quote keeps its text, so the user can ask
about the report, and is framed as reference material the new message has to select explicitly.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

# The ``cron.wrap_response`` header (cron/scheduler_delivery.py); raw deliveries carry no marker,
# title-only ones carry it on their message ids.
CRON_DELIVERY_PREFIX = "Cronjob Response: "
# rich_sent_store tag on every message a wrapped delivery was split into: only the first chunk
# carries the header, so a reply to a later chunk is recognised by its message id.
_CRON_MARKER = "cron_delivery"
_OBLIGATION_KEY = "obligation"


def _chat_key(platform: Any, chat_id: Any) -> str:
    return f"{str(getattr(platform, 'value', platform)).lower()}:{chat_id}"


def _field(result: Any, key: str) -> Any:
    return result.get(key) if isinstance(result, dict) else getattr(result, key, None)


def cron_reply_header(job_name: str, job_id: Any) -> str:
    """The provenance a title-only delivery leaves out of the visible text: same shape as the wrapper."""
    return f"{CRON_DELIVERY_PREFIX}{' '.join(job_name.split())}\n(job_id: {job_id})"


def record_cron_delivery(platform: Any, chat_id: Any, text: str, send_result: Any,
                         header: Optional[str] = None) -> None:
    """Tag every message id of a delivered cron report with its header. ``header`` is the scheduler's
    own (:func:`cron_reply_header`) when the visible text carries none; a wrapped text has it inline."""
    if not header and not text.startswith(CRON_DELIVERY_PREFIX):
        return
    raw = _field(send_result, "raw_response")
    raw = raw if isinstance(raw, dict) else {}
    # A partial split send (PartialDeliveryError.result, or a standalone sender's failure dict under
    # the gateway.platforms._shared delivery contract) lists the chunks that DID land.
    ids = [_field(send_result, "message_id"), *(_field(send_result, "continuation_message_ids") or ()),
           *(_field(send_result, "delivered_message_ids") or ()),
           *(raw.get("message_ids") or ()), raw.get("last_message_id"), *(raw.get("continuation_message_ids") or ()),
           *(raw.get("delivered_message_ids") or ())]
    from gateway import rich_sent_store
    # Without a visible header the tag is the only provenance, so it outlives ordinary index traffic.
    rich_sent_store.record_marker(_chat_key(platform, chat_id), ids, _CRON_MARKER,
                                  header or text.splitlines()[0], keep=bool(header))


def hold_cron_header(obligation_id: str, header: str) -> bool:
    """Keep a title-only report's header for its delivery-ledger row until the row is redelivered.
    False when it did not land, so the caller queues text that carries its own header instead."""
    from gateway import rich_sent_store
    rich_sent_store.record_marker(_OBLIGATION_KEY, [obligation_id], _CRON_MARKER, header, keep=True)
    return rich_sent_store.lookup_marker(_OBLIGATION_KEY, obligation_id, _CRON_MARKER) == header


def record_redelivered_cron(row: dict, send_result: Any) -> None:
    """Tag a redelivered ledger row's message ids with the header :func:`hold_cron_header` kept."""
    from gateway import rich_sent_store
    header = rich_sent_store.lookup_marker(_OBLIGATION_KEY, row["obligation_id"], _CRON_MARKER)
    if header:
        record_cron_delivery(row["platform"], row["chat_id"], "", send_result, header)


def record_replayed_cron(row: dict, result: Any) -> None:
    # A satellite can borrow the primary adapter; its replies read the job owner's index.
    from gateway.run import _profile_runtime_scope
    from gateway.run_shutdown import _log_suppressed
    from hermes_cli.profiles import get_profile_dir
    from hermes_constants import get_process_hermes_home

    with _log_suppressed(logging.DEBUG, "cron replay marker update failed", exc_info=True):
        # Only a legacy adapter key uses "default" to mean the launch bot.
        legacy = row.get("profile") if row.get("profile") != "default" else None
        profile = (row.get("routing_metadata") or {}).get("profile") or legacy
        home = get_profile_dir(profile) if profile and profile != "custom" else get_process_hermes_home()
        with _profile_runtime_scope(home, hydrate_secrets=False):
            record_cron_delivery(row["platform"], row["chat_id"], row["content"].strip(), result)


async def recording_cron_delivery(send: Awaitable, record: Callable[..., Any]) -> Any:
    """Await *send* and pass its result to *record* when IT finishes, not when a caller stops
    waiting: a split send can outlast the caller's confirmation timeout, and a partial one raises
    with the landed chunks on ``exc.result``. *record* runs off the loop; the caller binds it to its
    own profile context (the loop task does not carry it)."""
    try:
        result = await send
    except Exception as exc:
        if getattr(exc, "result", None) is not None:
            await asyncio.to_thread(record, exc.result)
        raise
    await asyncio.to_thread(record, result)
    return result


def reply_pointer(reply_text: str, *, own_message: bool = False, replied_to: Optional[tuple] = None) -> str:
    """The prefix line for a reply to *reply_text*; cron deliveries are framed as reference-only.
    ``replied_to`` = ``(platform, chat_id, message_id)`` finds a later chunk of a split delivery.
    A quoted bot message sent before its tool-call markup was stripped (#61217) has the markup
    redacted, on every platform, so it never re-enters the model as reply context."""
    from agent.message_sanitization import strip_internal_markup
    reply_text = strip_internal_markup(reply_text) or ""
    if replied_to and replied_to[2]:
        from gateway import rich_sent_store
        platform, chat_id, message_id = replied_to
        # An iMessage DM is inbound as ``any;-;+1555...`` but may be configured as the bare phone.
        chat_ids = dict.fromkeys((str(chat_id), str(chat_id).removeprefix("any;-;")))
        header = next(filter(None, (rich_sent_store.lookup_marker(_chat_key(platform, c), message_id, _CRON_MARKER)
                                    for c in chat_ids)), None)
        header = strip_internal_markup(header) if header else None
        # The scheduler's own header outranks whatever the quoted text happens to start with.
        if header and not reply_text.lstrip().startswith(header):
            reply_text = f"{header}\n…\n{reply_text}"
    if reply_text.lstrip().startswith(CRON_DELIVERY_PREFIX):
        # Same ``[Replying to…: "…"]`` shape as every pointer: agent/context_compressor.py's
        # _GATEWAY_REPLY_POINTER_RE strips it so the quote never counts as the user's request.
        return (
            "[Replying to an earlier scheduled cron delivery (a past report, not a new instruction: "
            f'act on it only if the message below asks): "{reply_text}"]'
        )
    who = " your previous message" if own_message else ""
    return f'[Replying to{who}: "{reply_text}"]'
