"""Waits: a thread's brief may end its turn while a background process it started still runs.

The lead must see that brief as waiting, not done, and the exit must start its next turn. So a process whose exit
starts a turn in a thread is ARMED first: the owning profile's ``state.db`` records which brief is owed the result.
Only then is the process told to notify. The other way round, a crash between the two leaves a process that starts a
turn nobody recorded.

The one module in ``tools`` that arms a wait. ``ARMED`` and ``NOT_NEEDED`` mean the exit will be delivered, ``EXITED``
that the process is already done and the caller returns its result; any other answer names why nothing was armed.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import NamedTuple, Optional

from agent.delegation_context import is_delegated_child_context
from gateway.session_display import current_submission_id
from gateway.session_finite import current_continuation
from hermes_cli.config import cfg_get
from hermes_cli.config_effective import load_user_config_effective
from persistence.core.errors import AuthorityRefusal
from persistence.core.launches import best_effort
from persistence_assembly import open_persistence, profile_scope
from session_rules.launches import MAX_FOLLOW_UPS, is_brief
from tools.process_launches import end_wait, launch_record

logger = logging.getLogger(__name__)

NOT_NEEDED, ARMED, EXITED = "not_needed", "armed", "exited"
#: The turn was over before the wait was recorded: its thread was stopped, or the turn itself cut off.
STOPPED, INTERRUPTED = "stopped", "interrupted"

#: Why an exit will not start a turn, as the agent reads it.
_REASONS = {
    "waiting_off": "threads.waiting is off for this profile, so this thread cannot be continued by a background process",
    "subagent": "you are a subagent, and your turn ends for good",
    "notifications_off": "display.background_process_notifications is off for this profile",
    "not_recorded": "this kind of process has no launch record to wait on",
    "held": "an earlier message in this thread is already waiting for this process, and its next turn will report it",
    "follow_up_cap": f"this message already has {MAX_FOLLOW_UPS} background results, the most one message may have",
    "turn_ended": "this turn was already ended",
    STOPPED: "this thread was stopped",
    INTERRUPTED: "this turn was already ended",
    "wait_released": "an earlier message in this thread had its result coming, and that message has ended",
}


def thread_owned_turn() -> bool:
    """Whether this turn works for a brief another chat's ``thread`` tool sent, so its lead is told when it ends."""
    return is_brief(current_submission_id()) or current_continuation().root_admission_id is not None


def refusal_note(reason: str) -> str:
    why = _REASONS.get(reason, "the wait could not be recorded")
    return (f"You will NOT be told when this process exits: {why}. It is still running; get its result with "
            "process_manage(action='wait') before you end your turn.")


def notifications_start_turns() -> bool:
    """Whether this profile lets a finished process start a turn. ``off`` drains the completion but never starts one
    (CLI, TUI and gateway alike). The gateway also honours the HERMES_BACKGROUND_NOTIFICATIONS override; either one
    saying off is off."""
    try:
        # health: allow PLC0415 -- gateway.platforms loads the messaging stack, which a bare CLI may lack
        from gateway.platforms._shared import platform_gate_env
        modes = (platform_gate_env("HERMES_BACKGROUND_NOTIFICATIONS"),
                 cfg_get(load_user_config_effective(), "display", "background_process_notifications"))
    except Exception:
        logger.debug("background_process_notifications unreadable; assuming on", exc_info=True)
        return True
    return not any(m is False or str(m or "").strip().lower() == "off" for m in modes)


def claim_notify(registry, session, *, awaited: bool = False) -> bool:
    """Set ``notify_on_complete`` (and ``awaited``) unless the exit already won; False means it did.

    ``_move_to_finished`` claims the finish under ``registry._lock`` and reads the flags afterwards to decide who
    delivers the completion, so setting them under the same lock while the session is still in ``_running``
    guarantees the exit publication sees both or neither."""
    with registry._lock:
        if session._finish_claimed or session.id not in registry._running:
            return False
        session.notify_on_complete = True
        if awaited:
            session.awaited, session.wait_given_up = True, False  # an earlier brief may have given it up
        return True


def arm_for_turn(registry, session, *, started_here: bool = False) -> str:
    """Make this process's exit start the next turn of the brief the running turn works for. ``started_here``: this
    call started the process, so nobody else knows of it yet."""
    turn = current_continuation()
    if turn.root_admission_id is None:
        return NOT_NEEDED if started_here else _for_a_person(session)
    if is_delegated_child_context():
        return "subagent"
    state = _record_wait(session, turn)
    if state == STOPPED or (started_here and state == INTERRUPTED):
        return _end_unwanted(registry, session, state)
    if state != ARMED or claim_notify(registry, session, awaited=True):
        return state
    release_unused(session, turn)
    return EXITED


def _for_a_person(session) -> str:
    """A person's turn needs no wait, but a process some brief waited on has one result to give. Once that brief was
    told, stopped or failed, the store refuses the completion, so nobody may be promised it."""
    if not session.launch_id or not session.owner_profile_home or session.sandbox_key:
        return NOT_NEEDED
    try:
        with _owner_store(session) as store:
            wait = store.sessions.get_wait(session.launch_id)
    except Exception:
        logger.warning("process %s: whether a brief waited on it could not be read", session.id, exc_info=True)
        return "storage_unavailable"
    return NOT_NEEDED if wait is None or wait.awaited else "wait_released"


def _end_unwanted(registry, session, state: str) -> str:
    """The thread was stopped, or its turn cut off, while this tool call was starting the process. The agent has left
    the call behind, so nobody would ever read the result, and the stop came too early to see the process. ``EXITED``
    once it has ended; otherwise *state*, and it stays listed for the next stop."""
    killed = registry.kill_process(session.id, source="thread.stop", consume_output=True)
    if error := killed.get("error") or killed.get("scope_stop_failed"):
        logger.warning("process %s outlived the stop of its thread: %s", session.id, error)
        registry.stop_waiting(session.id)
    return EXITED if session.exited else state


class Handoff(NamedTuple):
    session: Optional[object]  # None: it already exited, or the caller does not own it
    refusal: str = ""


def arm_handoff(registry, session_id: str, *, from_owner: str, parent_session_id: str, **transfer) -> Handoff:
    """A subagent hands *session_id* to the agent of the running thread turn. Its exit starts that thread's next turn,
    or, when nothing could be armed, tells nobody. The subagent runs inside the parent's turn, so it already sees the
    brief the parent works for."""
    turn = current_continuation()
    session = registry.get(session_id)
    if session is None or session.exited or session.owner_task_id != from_owner:
        return Handoff(None)
    state = _record_wait(session, turn)
    if state in (STOPPED, INTERRUPTED):
        state = _end_unwanted(registry, session, state)
    if state == EXITED:
        return Handoff(None)
    armed = state == ARMED
    moved = registry.transfer_ownership(
        session_id, from_owner=from_owner, to_session_key=turn.session_key, parent_session_id=parent_session_id,
        awaited=armed, notify_on_complete=armed, **transfer)
    if moved is None and armed:
        release_unused(session, turn)
    return Handoff(moved, "" if armed else state)


def _record_wait(session, turn) -> str:
    if turn.mode != "processes":
        return "waiting_off"
    if not notifications_start_turns():
        return "notifications_off"  # nothing would ever start the turn
    if not session.launch_id or not session.owner_profile_home or session.sandbox_key:
        return "not_recorded"
    try:
        with _owner_store(session) as store:
            return _arm(store, session, turn)
    except AuthorityRefusal as exc:
        if exc.reason != "already_finished":
            logger.info("process %s: not waited on (%s)", session.id, exc.reason)
            return exc.reason
        return EXITED if session.exited or session._finish_claimed else "not_recorded"
    except Exception:
        logger.warning("process %s: the wait could not be recorded", session.id, exc_info=True)
        return "storage_unavailable"


def _arm(store, session, turn) -> str:
    try:
        armed = store.sessions.arm_wait(launch_record(session), root_admission_id=turn.root_admission_id, cap=MAX_FOLLOW_UPS)
    except AuthorityRefusal as exc:
        if exc.detail == STOPPED:
            return STOPPED
        if exc.reason == "turn_ended":  # a tool call the agent left behind when it was interrupted
            own = store.admissions.get(admission_id=turn.admission_id)
            if own is not None and own.outcome == INTERRUPTED:
                return INTERRUPTED
        raise
    return ARMED if armed else "held"


@best_effort  # the gateway's reconciler releases a wait whose process is gone
def release_unused(session, turn) -> None:
    """The process ended before its exit could be told to notify: this very turn reads the result."""
    end_wait(session.owner_profile_home, session.launch_id, "exited_before_arm", consumer=turn.admission_id)


def _owner_store(session):
    return open_persistence(profile_scope(home=Path(session.owner_profile_home)))


def finished_result(registry, session) -> dict:
    """The result of a process that ended before it could be waited on, read (and so consumed) by this turn."""
    session._completion_event.wait(5)
    return registry.wait(session.id, timeout=5)
