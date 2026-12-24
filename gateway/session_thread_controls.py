"""Exact-admission thread controls; a stale tool observation never stops its successor.

Storage is read with no in-memory lock held, then ``live.event_stream.lock`` is taken for the in-memory part
only (``SessionEvents.read_then_lock``): a durable frame landing during the read (a claim, a settlement) makes
the read stale and it is taken again, so the fences still hold at the instant the latches are written.
"""
import asyncio
from dataclasses import asdict
from functools import partial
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


def _check_launch(authority, ref, control):
    """The caller's chat opened this thread. Returns every session id the thread has had."""
    from tools.thread_state import LAUNCH_PREFIX

    store = authority_persistence(authority)
    launch = store.sessions.thread_launch(control['launch_id'])
    lineage = store.lineage.lineage(ref.session_id) or (ref.session_id,)
    if (not control['launch_id'].startswith(LAUNCH_PREFIX) or launch is None
            or launch['child_session_id'] not in lineage
            or launch['launcher_profile'] != control['launcher_profile']
            or launch['launcher_session_id'] != control['launcher_session_id']):
        raise AuthorityRefusal('permission_denied')
    return lineage


def _check_thread(authority, ref, control):
    row = next((row for row in authority._pending_rows(ref)
                if row['admission_id'] == control['admission_id'] and row['status'] == 'started'), None)
    if row is None:
        raise AuthorityRefusal('stale_admission')
    if not (control['force'] or _lead_is_behind(authority, ref, row)):
        raise AuthorityRefusal('permission_denied')
    _check_launch(authority, ref, control)
    return row


def handlers(connection):
    return {'thread.release_waits': partial(release_waits, connection)}


async def release_waits(connection, ref, params):
    """``thread.release_waits``: the lead no longer wants what this thread waits for. One tracked task, so a caller
    that hangs up cannot leave results unwanted and their processes running."""
    from gateway.session_runtime_workers import track_mutation

    authority = connection.authority
    authority.authorize(connection.actor, ref, 'session:control')
    lineage = await asyncio.to_thread(_check_launch, authority, ref, params)
    return await asyncio.shield(track_mutation(authority, _release_waits(authority, ref, lineage)))


async def _release_waits(authority, ref, lineage):
    from gateway import thread_wake

    sessions = authority_persistence(authority).sessions
    async with authority.sessions[ref.session_id].claim_gate:  # no follow-up starts while they are taken back
        ended = await asyncio.to_thread(sessions.release_thread_waits, lineage, epoch=authority.epoch)
        for admission_id in ended.cancelled_follow_ups:
            authority._settle_cancelled(ref, admission_id)
    errors = await asyncio.gather(*(asyncio.to_thread(_kill, sessions, process) for process in ended.processes))
    thread_wake.hint(authority.profile_id, ref.session_id)
    return {'released': [{'id': process['process_id'], 'title': process['title'], 'killed': error is None, 'error': error}
                         for process, error in zip(ended.processes, errors, strict=True)],
            'cancelled_follow_ups': list(ended.cancelled_follow_ups), 'released_roots': list(ended.roots)}


def _kill(sessions, process):
    """End a process nobody waits for any more, or say why it still runs. It then runs on unwatched, and the next
    stop finds its launch unfinished and tries again."""
    from terminal_backends.process_registry import process_registry

    process_id = process['process_id']
    result = process_registry.kill_process(process_id, source='thread.stop', consume_output=True)
    if result['status'] == 'not_found':
        if process_id in process_registry.deferred_ids():
            return 'Hermes has not reattached to it since the restart'
        sessions.finish_launch(process['launch_id'], 'unknown')  # it ended while nobody was looking
        return None
    if unit := result.get('scope_stop_failed'):
        process_registry.stop_waiting(process_id)
        return f'systemd scope {unit} did not stop'
    if result['status'] == 'error':
        process_registry.stop_waiting(process_id)
        return result['error']
    return None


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
