"""Bounded active-turn-lease deferral for async delegation completion appends.

An active parent turn legitimately holds a session turn lease while a detached async delegation
finishes. Distinguishing that transient active-turn refusal from lost-holder or storage failures
translates it once per claim into the existing non-permanent ``defer`` path (single attempt refund,
no WARNING spam per poll), bounded by a wall-clock deferral ceiling so an indefinitely wedged lease
still converges to a visible terminal state.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

DEFAULT_LEASE_DEFER_CEILING_S: float = 7200.0
LEASE_DEFER_REASON = "active_turn_lease"
LEASE_CEILING_EXCEEDED_REASON = "lease_defer_ceiling_exceeded"


def is_active_turn_lease_refusal(exc: BaseException) -> bool:
    """True only when *exc* (or its causal chain) is an active-turn-lease refusal, NOT a lost-holder
    write failure or generic storage error."""
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cls_name = type(cur).__name__
        if cls_name in {"TurnLeaseLost", "SessionTurnLeaseLostError"}:
            msg = str(cur).lower()
            if "active turn lease" in msg:
                return True
            if "turn lease lost" in msg or "missing session turn lease holder" in msg:
                return False
        cur = cur.__cause__ or cur.__context__
    return False


def _defer_key(evt: dict[str, Any], raw_sid: str) -> tuple[str, str]:
    return (str(evt.get("delegation_id") or ""), str(raw_sid or ""))


def is_lease_deferred(runner: Any, evt: dict[str, Any], raw_sid: str) -> bool:
    """True when this delegation already deferred on an earlier poll (checks runner state, not just evt)."""
    if evt.get("_lease_defer_started_at"):
        return True
    state = runner.__dict__.get("_lease_defer_state")
    if not isinstance(state, dict):
        return False
    if _defer_key(evt, raw_sid) in state:
        return True
    delegation_id = str(evt.get("delegation_id") or "")
    return bool(delegation_id and any(k[0] == delegation_id for k in state))


def clear_lease_deferral(runner: Any, evt: dict[str, Any], raw_sid: str = "") -> None:
    """Clear wall-clock deferral tracking once the delegation delivers or terminates via any route."""
    state = runner.__dict__.get("_lease_defer_state")
    if isinstance(state, dict):
        state.pop(_defer_key(evt, raw_sid), None)
        delegation_id = str(evt.get("delegation_id") or "")
        if delegation_id:
            for key in [k for k in state if isinstance(k, tuple) and k and k[0] == delegation_id]:
                state.pop(key, None)
    evt.pop("_lease_defer_started_at", None)


def record_and_check_lease_deferral(
    runner: Any,
    evt: dict[str, Any],
    raw_sid: str,
    *,
    now: float | None = None,
    ceiling_s: float | None = None,
) -> tuple[bool, float, int]:
    """Track first-deferred wall-clock timestamp and poll count; return ``(exceeded, elapsed_s, polls)``."""
    ts = time.time() if now is None else float(now)
    ceiling = DEFAULT_LEASE_DEFER_CEILING_S if ceiling_s is None else float(ceiling_s)
    state = runner.__dict__.setdefault("_lease_defer_state", {})
    key = _defer_key(evt, raw_sid)
    prev = state.get(key)
    evt_started = evt.get("_lease_defer_started_at")
    candidates = [ts]
    if isinstance(prev, tuple) and len(prev) == 2 and isinstance(prev[0], (int, float)):
        candidates.append(float(prev[0]))
    if isinstance(evt_started, (int, float)):
        candidates.append(float(evt_started))
    started_at = min(candidates)
    polls = (int(prev[1]) if isinstance(prev, tuple) and len(prev) == 2 else 0) + 1
    state[key] = (started_at, polls)
    evt["_lease_defer_started_at"] = started_at
    elapsed = max(0.0, ts - started_at)
    return elapsed >= ceiling, elapsed, polls


def handle_append_lease_refusal(
    runner: Any,
    exc: BaseException,
    raw_sid: str,
    evt: dict[str, Any],
    *,
    queued: Optional[dict[str, Any]],
    raise_not_accepted: bool,
    log: logging.Logger,
    now: float | None = None,
    ceiling_s: float | None = None,
) -> tuple[bool, Optional[bool]]:
    """Handle an exception at the delegation append boundary.

    Returns ``(handled, result)`` (or raises ``WakeNotAccepted`` when ``raise_not_accepted=True``).
    Non-lease and lost-holder failures return ``(False, None)`` so the caller keeps normal bounded retries.
    """
    if evt.get("type") != "async_delegation" or not is_active_turn_lease_refusal(exc):
        return False, None
    from gateway.wake import WakeNotAccepted, handle_self_post_refusal

    delegation_id = str(evt.get("delegation_id") or "<unknown>")
    exceeded, elapsed, polls = record_and_check_lease_deferral(
        runner, evt, raw_sid, now=now, ceiling_s=ceiling_s,
    )
    if exceeded:
        clear_lease_deferral(runner, evt, raw_sid)
        log.warning(
            "Async delegation %s for session %s exceeded active-turn lease deferral ceiling "
            "(%.0fs across %d polls); transitioning to terminal dropped state",
            delegation_id, raw_sid, elapsed, polls,
        )
        terminal = WakeNotAccepted(
            f"active turn lease deferral ceiling exceeded after {elapsed:.0f}s: {exc}",
            reason=LEASE_CEILING_EXCEEDED_REASON,
        )
        terminal.permanent = True
        if raise_not_accepted:
            raise terminal from exc
        return True, None

    log_level = logging.INFO if polls == 1 else logging.DEBUG
    log.log(
        log_level,
        "Deferring async delegation %s for session %s: parent turn holds active lease (poll #%d, %.0fs elapsed)",
        delegation_id, raw_sid, polls, elapsed,
    )
    deferred = WakeNotAccepted(str(exc), reason=LEASE_DEFER_REASON)
    deferred.permanent = False
    return True, handle_self_post_refusal(
        deferred, raw_sid, queued=queued, raise_not_accepted=raise_not_accepted,
    )
