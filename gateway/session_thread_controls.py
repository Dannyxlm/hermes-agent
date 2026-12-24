"""Exact-admission thread controls; a stale tool observation never stops its successor.

Storage is read with no in-memory lock held, then ``live.event_stream.lock`` is taken for the in-memory part
only (``SessionEvents.read_then_lock``): a durable frame landing during the read (a claim, a settlement) makes
the read stale and it is taken again, so the fences still hold at the instant the latches are written.
"""
import asyncio
from dataclasses import asdict
from pathlib import Path

from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal


def _lead_is_behind(authority, ref, row):
    """The lead's tool sent this turn, or it reports a background result to one the tool sent."""
    from tools import thread_state
    if thread_state.tool_sent(row):
        return True
    with thread_state.reader(Path(str(authority.profile_id))) as conn:
        return conn is not None and any(
            turn['admission_id'] == row['admission_id'] and thread_state.thread_owned(turn)
            for turn in thread_state.admissions(conn, (row['target_session_id'],)))


def _check_thread(authority, ref, control):
    from tools.thread_state import LAUNCH_PREFIX

    row = next((row for row in authority._pending_rows(ref)
                if row['admission_id'] == control['admission_id'] and row['status'] == 'started'), None)
    if row is None:
        raise AuthorityRefusal('stale_admission')
    if not (control['force'] or _lead_is_behind(authority, ref, row)):
        raise AuthorityRefusal('permission_denied')
    store = authority_persistence(authority)
    launch = store.sessions.thread_launch(control['launch_id'])
    lineage = store.lineage.lineage(ref.session_id) or (ref.session_id,)
    if (not control['launch_id'].startswith(LAUNCH_PREFIX) or launch is None
            or launch['child_session_id'] not in lineage
            or launch['launcher_profile'] != control['launcher_profile']
            or launch['launcher_session_id'] != control['launcher_session_id']):
        raise AuthorityRefusal('permission_denied')
    return row


def _still_live(authority, actor, ref, live):
    """Under the stream lock: *live* still serves *ref* (so ``authorize`` reads no storage) and *actor* may control it."""
    if authority.sessions.get(ref.session_id) is not live:
        raise AuthorityRefusal('not_found')
    authority.authorize(actor, ref, 'session:control')


def _managed_worker(authority, ref):
    return getattr(authority, '_managed_workers', {}).get(ref.session_id)


def _read_then_lock(live, read, apply):
    from gateway.session_events import Overtaken
    try:
        return live.event_stream.read_then_lock(read, apply)
    except Overtaken:
        raise AuthorityRefusal('storage_unavailable') from None


async def _read_then_lock_async(live, read, apply):
    from gateway.session_events import Overtaken
    try:
        return await live.event_stream.read_then_lock_async(read, apply)
    except Overtaken:
        raise AuthorityRefusal('storage_unavailable') from None


async def interrupt_thread(authority, actor, ref, generation, control):
    """Force relaxes the author check only, never the admission or generation fences."""
    authority.authorize(actor, ref, 'session:control')
    from pydantic import ValidationError
    from tui_gateway.contracts.canonical_sessions import CanonicalThreadControl
    try:
        control = CanonicalThreadControl.model_validate(control, strict=True).model_dump()
    except ValidationError as exc:
        raise AuthorityRefusal('invalid_params') from exc
    return asdict(await interrupt(authority, actor, ref, generation, control=control))


async def interrupt(authority, actor, ref, generation, *, control=None):
    """Exclude both FIFO claims and executor-thread adoption until the exact Stop effect returns.

    Caller cancellation cannot release the handoff while a provider cancellation still runs.
    The stream lock protects the identity/latches only, never the blocking agent call or a storage read.
    """
    authority.authorize(actor, ref, 'session:control')
    live = authority.sessions[ref.session_id]

    async def deliver():
        async with live.claim_gate:
            if control is not None:
                def read():
                    thread_generation = _check_thread(authority, ref, control)['generation']
                    if thread_generation == generation and _managed_worker(authority, ref) is not None:
                        authority.check_approval_generation(ref.session_id, generation)
                    return thread_generation

                def apply(thread_generation):
                    _still_live(authority, actor, ref, live)
                    if thread_generation != generation:
                        raise AuthorityRefusal('stale_generation')
                    worker = _managed_worker(authority, ref)
                    if worker is None:
                        return False
                    worker.control({'type': 'stop'})
                    return True

                if await _read_then_lock_async(live, read, apply):
                    return await asyncio.to_thread(authority._handle, ref)
            return await asyncio.to_thread(_interrupt, authority, actor, ref, generation, control)

    task = asyncio.create_task(deliver())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Retain the claim gate even when the RPC disappears. Observe any effect failure.
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        raise


def _interrupt(authority, actor, ref, generation, control):
    live = authority.sessions[ref.session_id]
    with live.control_handoff:
        def read():
            thread_generation = None if control is None else _check_thread(authority, ref, control)['generation']
            return thread_generation, authority._handle(ref)

        def apply(facts):
            thread_generation, handle = facts
            _still_live(authority, actor, ref, live)
            if control is not None and thread_generation != generation:
                raise AuthorityRefusal('stale_generation')
            if handle.execution_generation != generation:
                raise AuthorityRefusal('stale_generation')
            agent = None
            if handle.execution_state == 'running':
                adopted_generation, agent = authority.adopted.get(ref.session_id, (None, None))
                if adopted_generation != generation:
                    returned = (live.event_stream.execution.get('execution_generation') == generation
                                and authority.executing.get(ref.session_id) != generation)
                    agent = None if returned else authority.agent(ref)
                    if not returned and not authority._runs_own_agent(ref):
                        authority.pending_stops[ref.session_id] = generation
                if agent is not None:
                    authority.delivered_stops[ref.session_id] = generation
            return agent

        agent = _read_then_lock(live, read, apply)
        if agent is not None:
            from agent.interrupt_compat import request_hard_interrupt
            from agent.interrupt_compat import stamp_stop
            stamp_stop(agent, 'user_stop')
            request_hard_interrupt(agent)
        return authority._handle(ref)
