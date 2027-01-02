"""The order a session's queued input runs in: a person is never kept waiting by an automatic alert.

Arrival order, except that an automatic alert (a finished job's wake, a T3 watch, a background result, a
``/loop`` or ``/goal`` tick) yields to everything that is not one. Only alerts move, and only back: what people,
teammates, rooms and API callers send keeps its arrival order, and so do the alerts among themselves. An input
this module cannot place is not an alert, so a new producer waits its turn as before.

The claim, the owner's view of the queue and every list a client shows sort by ``queue_key``. It reads only what
the admission row stores, so a restarted owner derives the same order. Standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from session_rules.automation import automation_descriptor
from session_rules.display_kinds import INTERNAL_NOTIFICATION_DISPLAY_KIND, NOTICE_PRESENTATION, PRESENTATION_KEY, identity_producer

#: What each alert producer reports, by the first element of its admission identity. A ``cron`` result and a plugin
#: card are left out: they are written into the chat without a turn, so nobody waits for them.
ALERT_SOURCES = {
    "completion": "background process", "watch_match": "background process", "watch_disabled": "background process",
    "heartbeat": "heartbeat", "async_delegation": "subagent", "hook_wake": "hook", "kanban-wake": "Kanban card",
    "loop-tick": "loop", "goal-continuation": "goal",
}
#: The alerts that report finished or changed work. The others carry an instruction of their own, so each keeps its turn.
_REPORTS = frozenset({"completion", "watch_match", "watch_disabled", "async_delegation"})

_JOB_WAKE_ID = re.compile(r"cron-session:[0-9a-f]{64}")
_JOB_WAKE_TEXT = '[Scheduled wake from cron job "'
_T3_WATCH_ID = re.compile(r"t3-bridge:t3-watch:[0-9a-f]{40}")
_T3_BRIDGE_AUTHOR = "bot:t3-bridge"
JOB_WAKE, T3_WATCH = "scheduled job", "T3 watch"


def wake_source(request_id: object, payload: Mapping[str, Any]) -> str | None:
    """What sent a wake that reached the chat as an ordinary ``prompt.submit``, or None for any other input.

    Those wakes carry the chat owner's own login, so the login says nothing. The id and the producer's wording must
    both match: a person's words under a borrowed id stay a person's. A sender that fakes both only puts itself last."""
    if not isinstance(request_id, str) or payload.get("finite") is not True:
        return None
    if set(payload) - {"text", "finite", "cli_turn_v1", "local_operator_v1"}:
        return None
    turn = payload.get("cli_turn_v1")
    if turn is None:
        text = payload.get("text")
        wake = _JOB_WAKE_ID.fullmatch(request_id) and isinstance(text, str) and text.startswith(_JOB_WAKE_TEXT)
        return JOB_WAKE if wake else None
    author = turn.get("turn_author") if isinstance(turn, Mapping) and set(turn) == {"turn_author"} else None
    from_bridge = isinstance(author, Mapping) and author.get("is_bot") is True and author.get("id") == _T3_BRIDGE_AUTHOR
    return T3_WATCH if from_bridge and _T3_WATCH_ID.fullmatch(request_id) else None


def alert_source(request_id: object, payload: object) -> str | None:
    """What an automatic alert reports (``"subagent"``, ``"T3 watch"``, ...), or None for any other input."""
    if not isinstance(payload, Mapping):
        return None
    descriptor = automation_descriptor(payload)
    if isinstance(descriptor, Mapping) and descriptor:
        if source := ALERT_SOURCES.get(identity_producer(descriptor.get("identity")) or ""):
            return source
        # A scheduled result delivered to a Bot Chat. A teammate's message there declares no notice.
        return JOB_WAKE if descriptor.get(PRESENTATION_KEY) == NOTICE_PRESENTATION else None
    display = payload.get("display_v1")
    if isinstance(display, Mapping) and display.get("kind") == INTERNAL_NOTIFICATION_DISPLAY_KIND:
        return "thread"  # only the server's own thread update is granted this kind
    return wake_source(request_id, payload)


def is_report(request_id: object, payload: object) -> bool:
    """Whether an alert only reports work that ended or changed, so several can share one turn."""
    if not isinstance(payload, Mapping):
        return False
    descriptor = automation_descriptor(payload)
    if isinstance(descriptor, Mapping) and descriptor:
        return identity_producer(descriptor.get("identity")) in _REPORTS
    return wake_source(request_id, payload) is not None


def quote_alert(text: str) -> str:
    """An alert's own words inside a turn it shares: every line is quoted, so none can pass for the server's header
    of another alert or for a person's message. ``splitlines`` also ends a line at a bare CR, U+2028 and the like."""
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def queue_key(*, seq: int, intent: str | None, request_id: object, payload: object) -> tuple[bool, bool, int]:
    """Sort key of a queued row: a correction first, then everything that is not an alert, then the alerts."""
    return intent != "redirect", intent != "redirect" and alert_source(request_id, payload) is not None, seq
