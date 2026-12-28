"""A Stop for a finishing turn reaches only that turn, never the next one on the cached agent."""
import asyncio

import pytest

from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit, _wire_turn_agent


class Agent:
    """The session's cached agent: one interrupt flag shared by every turn that reuses it."""

    def __init__(self):
        self.interrupted = False

    def interrupt(self, *args, **kwargs):
        self.interrupted = True

    def clear_interrupt(self, *args, **kwargs):
        self.interrupted = False


@pytest.mark.asyncio
async def test_a_stop_after_the_turn_finished_does_not_cancel_the_next_turn(tmp_path, monkeypatch):
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    agent = Agent()
    authority.runner._cached_agent_for = lambda route: agent
    finished, settle, ready, wired = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = {}

    async def execute(authority, ref, row):
        if row['request_id'] == 'stopped-early':
            ready.set()
            await asyncio.wait_for(wired.wait(), 5)  # Stop lands before this turn wires its agent.
        _wire_turn_agent(authority, row['generation'], agent)
        started[row['request_id']] = agent.interrupted
        if row['request_id'] == 'finishing':
            agent.clear_interrupt()  # The turn's finalizer.
            finished.set()
            await asyncio.wait_for(settle.wait(), 5)  # Its tail, before the claim is settled.
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)

    with db:
        await _submit(authority, 'finishing')
        await asyncio.wait_for(finished.wait(), 5)
        # A repeated Stop for that turn arrives while it is still settling.
        await authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation)
        assert agent.interrupted
        settle.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)

        await _submit(authority, 'next')
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        assert started['next'] is False, 'the late Stop must not start the next turn interrupted'

        # A Stop for a turn that has not wired the cached agent yet still reaches it.
        await _submit(authority, 'stopped-early')
        await asyncio.wait_for(ready.wait(), 5)
        await authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation)
        wired.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        assert started['stopped-early'] is True


@pytest.mark.asyncio
async def test_a_stop_of_a_running_turn_does_not_wait_for_whoever_holds_the_claim_gate(tmp_path, monkeypatch):
    """A compression can hold ``claim_gate`` for a whole summary: the Stop reaches the running agent at once."""
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    agent, running, finish = Agent(), asyncio.Event(), asyncio.Event()

    async def execute(authority, ref, row):
        _wire_turn_agent(authority, row['generation'], agent)
        running.set()
        await asyncio.wait_for(finish.wait(), 10)
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)

    with db:
        await _submit(authority, 'running')
        await asyncio.wait_for(running.wait(), 5)
        live = authority.sessions['s']
        try:
            async with live.claim_gate:
                stop = asyncio.create_task(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation))
                done, _ = await asyncio.wait({stop}, timeout=5)
            handle = await stop
        finally:
            finish.set()
            await asyncio.wait_for(live.task, 5)
        assert done, 'the Stop waited for the claim gate'
        assert agent.interrupted and handle.execution_state == 'running'


@pytest.mark.asyncio
async def test_a_stop_fired_at_adoption_does_not_cancel_the_next_turn(tmp_path, monkeypatch):
    """A turn that dies before its finalizer leaves the Stop its adoption fired on the cached agent."""
    db, authority = _authority(tmp_path, monkeypatch)
    agent = Agent()
    with db:
        authority.pending_stops['s'] = 1
        authority.adopt_agent('s', 1, agent)
        assert agent.interrupted and not authority.pending_stops
        authority.adopt_agent('s', 2, agent)
        assert not agent.interrupted


@pytest.mark.asyncio
async def test_a_stop_delivered_late_does_not_cancel_a_turn_still_preparing(tmp_path, monkeypatch):
    """The Stop was decided for turn 1, but its delivery runs once turn 2 is claimed and not adopted yet."""
    from gateway.session_thread_controls import _deliver_stop

    db, authority = _authority(tmp_path, monkeypatch)
    agent = Agent()
    with db:
        await _submit(authority, 'first')
        live = authority.sessions['s']
        await asyncio.wait_for(live.task, 5)
        authority.adopted['s'] = (1, agent)
        live.event_stream.execution = {'execution_generation': 1}
        _deliver_stop(authority, REF, live, 1, agent, None)
        assert agent.interrupted, 'the turn the Stop named is reached'
        agent.clear_interrupt()
        live.event_stream.execution = {'execution_generation': 2}
        _deliver_stop(authority, REF, live, 1, agent, None)
        assert not agent.interrupted, 'the next turn is already preparing on this agent'
