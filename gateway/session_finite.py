"""Admission-scoped finite consumers, independent of viewer or daemon lifetime, and what may still
reach a turn's chat after the turn ends (:class:`TurnContinuation`)."""
from collections import Counter
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from persistence.core.errors import AuthorityRefusal
from session_rules.launches import is_brief

_finite_turn = ContextVar('finite_turn', default=None)
class _FiniteHolds:
    """One finite turn's held process ids. ``closed`` once the turn ended: a tool worker the turn
    left running (the executor's grace period ran out) must not register a hold nothing releases."""
    __slots__ = ("closed", "ids")

    def __init__(self):
        self.ids: set[str] = set()
        self.closed = False


_finite_holds: ContextVar[_FiniteHolds | None] = ContextVar('finite_holds', default=None)
# Refcounted holds across all running finite scopes so nested/overlapping scopes never clear each other.
_held_process_ids: Counter[str] = Counter()
_holds_lock = threading.Lock()  # a registration and the turn's close never interleave
_unattended_turn = ContextVar('unattended_turn', default=False)
_hermes_launched_turn = ContextVar('hermes_launched_turn', default=False)


@dataclass(frozen=True)
class TurnContinuation:
    """What may start another turn for this one's work after it ends: nothing, the exit of a background
    process, or any detached work. Derived from the server's own rows, so no client can ask for it. A
    subagent inherits its parent's, because it runs in a copy of the parent's context."""

    mode: Literal['none', 'processes', 'all'] = 'none'
    #: The thread brief this turn works for: itself, or the one whose background result it reports.
    root_admission_id: str | None = None
    admission_id: str | None = None
    #: The chat's own route, for a process a subagent hands over.
    session_key: str = ''


_turn_continuation = ContextVar('turn_continuation', default=None)


def current_continuation() -> TurnContinuation:
    return _turn_continuation.get() or TurnContinuation()


@contextmanager
def continuation_scope(continuation):
    token = _turn_continuation.set(continuation)
    try:
        yield
    finally:
        _turn_continuation.reset(token)


def row_is_finite(row) -> bool:
    """Whether an admitted turn is finite: its sender said so, or it reports a background result to a
    thread brief, which was."""
    return row['payload'].get('finite') is True or row.get('root_admission_id') is not None


def turn_continuation(authority, ref, row) -> TurnContinuation:
    """The claimed *row*'s :class:`TurnContinuation`. Reads the owning profile's store and config, so
    call it off the event loop."""
    plain = TurnContinuation(admission_id=row['admission_id'])
    home = Path(str(authority.profile_id))
    root = row.get('root_admission_id')
    brief = is_brief(row.get('request_id'))
    if not row_is_finite(row) or not home.is_absolute() or not (root or brief or _is_thread_update(row)):
        return plain
    if root is None:
        in_thread = _is_thread(home, ref.session_id)
        if brief and in_thread:
            root = row['admission_id']
        elif brief or in_thread or not _outlives_its_turn(authority, ref):
            return plain
    mode = 'none' if not _waiting_enabled(home) else 'all' if root is None else 'processes'
    return TurnContinuation(mode, root, row['admission_id'], authority.sessions[ref.session_id].route)


def _is_thread_update(row):
    """The server's own notice that a thread finished. The id alone can be typed by any client; only
    ``thread_wake.admit_display`` grants the display kind."""
    from gateway.thread_wake import SUBMISSION_PREFIX
    return (str(row.get('request_id') or '').startswith(SUBMISSION_PREFIX)
            and (row['payload'].get('display_v1') or {}).get('kind') == 'internal_notification')


def _is_thread(home, session_id):
    """Whether another chat's ``thread`` tool opened this one. A compressed chat's launch names an
    earlier id, so the whole lineage is asked."""
    from tools import thread_state
    with thread_state.reader(home) as conn:
        return conn is not None and thread_state.launch_of(
            conn, thread_state.profile_of(home), thread_state.lineage(conn, session_id)) is not None


def _outlives_its_turn(authority, ref):
    """Whether this chat's agent is there for a later turn: not a one-shot, a scheduled run, a Kanban
    card or a session that executes out of process."""
    from gateway.session_managed_worker import policy_if_managed
    from gateway.session_policy import policy_for_source
    policy = policy_for_source(authority.runner, authority.sessions[ref.session_id].source)
    return policy is None or (policy.source not in {'oneshot', 'cron'} and policy_if_managed(policy) is None)


def _waiting_enabled(home):
    """``threads.waiting`` of the profile that owns the chat; its home is not bound yet here."""
    from gateway.run import _load_gateway_config
    from hermes_cli.config import cfg_get
    return cfg_get(_load_gateway_config(home / 'config.yaml'), 'threads', 'waiting', default=True) is not False


def finite_turn_required():
    # None preserves legacy standalone CLI's marker. A bound owner turn must
    # never inherit process launch flags from another viewer.
    return _finite_turn.get()


def is_finite_turn() -> bool:
    """Whether this turn ends its run (``chat -q``, ``-z``): the admission's finite flag, else (no
    admission bound it) the standalone one-shot CLI's ``HERMES_SINGLE_QUERY_SESSION`` marker."""
    finite = finite_turn_required()
    if finite is not None:
        return finite is True
    from gateway.session_context import get_session_env
    return get_session_env("HERMES_SINGLE_QUERY_SESSION") == "1"


FINITE_CLARIFY_NOTICE = (
    "single-query mode: no user available to answer. Pick the best choices using your own "
    "judgment, or make the most reasonable assumption you can, and continue.")


def finite_clarify_reply():
    """clarify_tool's reply on a finite turn (``chat -q`` / ``-z``): main's headless answer."""
    return {"answers": {}, "outcome": "undelivered", "notice": FINITE_CLARIFY_NOTICE}


def unattended_turn():
    # `hermes -z`: nobody can answer a prompt, so the classic one-shot contract auto-approves
    # (legacy oneshot.py set HERMES_YOLO_MODE). `-q` stays single-query (approvals.single_query_mode).
    return _unattended_turn.get()


def hermes_launched_turn():
    """A finite turn a Hermes turn submitted (its ``chat -q`` ran under the terminal tool, or a Kanban
    worker): no person asked for it, so its remote repository writes are refused like the
    starting turn's (``approval.gate``). Admission only ever adds this, never clears it."""
    return _hermes_launched_turn.get()


def hold_for_finite_turn(session) -> bool:
    """Keep *session*'s gateway completion watcher from delivering while this finite turn runs: the
    turn's stop gate takes the completion itself. Released when the turn's scope ends, so a
    completion the turn did not take still reaches the session afterwards. True when this turn
    holds it (no finite scope, or one that already ended, holds nothing)."""
    holds = _finite_holds.get()
    if holds is None:
        return False
    with _holds_lock:
        if not holds.closed and session.id not in holds.ids:
            holds.ids.add(session.id)
            _held_process_ids[session.id] += 1
        return not holds.closed and session.id in holds.ids


def held_for_finite_turn(session_id: str) -> bool:
    """Whether a running finite turn takes this process's completion (see :func:`hold_for_finite_turn`)."""
    return _held_process_ids.get(session_id, 0) > 0


@contextmanager
def finite_turn_scope(finite, unattended=False, hermes_launched=False):
    token = _finite_turn.set(finite)
    unattended_token = _unattended_turn.set(bool(finite and unattended))
    launched_token = _hermes_launched_turn.set(bool(finite and hermes_launched))
    holds = _FiniteHolds() if finite is True else None
    holds_token = _finite_holds.set(holds)
    try:
        yield
    finally:
        if holds is not None:
            with _holds_lock:
                holds.closed = True
                for sid in holds.ids:
                    remaining = _held_process_ids.get(sid, 0) - 1
                    if remaining > 0:
                        _held_process_ids[sid] = remaining
                    else:
                        _held_process_ids.pop(sid, None)
        _finite_holds.reset(holds_token)
        _hermes_launched_turn.reset(launched_token)
        _unattended_turn.reset(unattended_token)
        _finite_turn.reset(token)


def admit_finite(params, *, submitter=None):
    """Validate a submission's finite flags. *submitter* ``(connection, ref)`` marks a wire client: it may
    ask for an unattended (auto-approving) turn only as the local CLI principal on its own CLI session."""
    if 'unattended' in params and (type(params['unattended']) is not bool
                                   or (params['unattended'] and params.get('finite') is not True)):
        raise AuthorityRefusal('invalid_params')
    if params.get('unattended') and submitter is not None and not _may_run_unattended(*submitter):
        raise AuthorityRefusal('invalid_params')
    # Any client may say a Hermes turn launched it: the flag only takes trust away, so it needs no
    # authority. ``false`` is its absence; ``true`` has a meaning only on a finite turn.
    if 'hermes_launched' in params and (type(params['hermes_launched']) is not bool
                                        or (params['hermes_launched'] and params.get('finite') is not True)):
        raise AuthorityRefusal('invalid_params')
    if 'finite' not in params:
        return {}
    if type(params['finite']) is not bool:
        raise AuthorityRefusal('invalid_params')
    return {'finite': params['finite'], **({'unattended': True} if params.get('unattended') else {}),
            **({'hermes_launched': True} if params.get('hermes_launched') else {})}


def _may_run_unattended(connection, ref):
    """``hermes -z`` parity: main auto-approved only inside the one-shot's own process. Over the wire that
    is the private local bootstrap ticket (no dashboard / remote identity), the session's creator (no
    operator attach) and a CLI-surface session (never a Desktop, TUI, ACP or Bot Chat others watch)."""
    from gateway.session_policy import policy_for_source
    source = connection.authority.sessions[ref.session_id].source
    if not connection.native_owner or source is None or source.user_id != connection.actor.subject:
        return False
    policy = policy_for_source(connection.authority.runner, source)
    return policy is not None and policy.platform == 'cli'


async def execute_finite_admission(authority, ref, row):
    from gateway.session_ingress import execute_admission
    from gateway.session_display import display_turn_scope, submission_turn_scope
    from gateway.session_surface import execution_surface_row, surface_turn_scope
    from gateway.session_cli_turn import cli_turn_scope
    import asyncio
    from agent.hosted_room_memory import hosted_room_memory_scope
    from gateway.hosted_room_memory import admission_memory_context
    row = await execution_surface_row(authority, ref, row)
    memory_context = await asyncio.to_thread(admission_memory_context, authority, ref, row)
    continuation = await asyncio.to_thread(turn_continuation, authority, ref, row)
    with hosted_room_memory_scope(ref.session_id, authority.profile_id, memory_context,
            resolve_session=lambda session_id: authority.logical_owner(session_id)), \
            finite_turn_scope(row_is_finite(row), row['payload'].get('unattended') is True,
                              row['payload'].get('hermes_launched') is True), \
            continuation_scope(continuation), \
            surface_turn_scope(row['payload'].get('surface_v1')), \
            display_turn_scope(row['admission_id'], row['payload'].get('display_v1')), \
            submission_turn_scope(row['admission_id'], row.get('request_id'), row.get('submission_ids')), \
            cli_turn_scope(row['admission_id'], row['payload'].get('cli_turn_v1')):
        return await execute_admission(authority, ref, row)
