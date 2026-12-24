"""A follow-up cancelled along with its thread brief settles its observers, once, however the brief ends."""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from gateway import session_finite, session_settlement_recovery
from tests.fixtures.thread_waits import ThreadLedger
from tests.gateway.test_prompt_queued_controls import _call, _completions, _connection, interactive
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


@pytest.fixture
def owner(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    schedule = authority._schedule
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    frames = []
    authority.sessions['s'].event_stream.observers.add(frames.append)
    with db:
        yield SimpleNamespace(authority=authority, frames=frames, schedule=schedule, monkeypatch=monkeypatch,
                              thread=ThreadLedger(authority.persistence, 's', epoch=authority.epoch))


def _watched(owner, admission_id):
    """An observer waiting on the queued follow-up, as an API or native producer does."""
    waiter = asyncio.get_running_loop().create_future()
    owner.authority.waiters[admission_id] = waiter
    return waiter


def _queued_brief_with_follow_up(owner):
    """A queued brief that took a wait over from a failed one, and that wait's queued completion."""
    thread = owner.thread
    thread.brief('zero')
    first = thread.claim()
    thread.arm('p1', first)
    brief = thread.admit('thread-send-root', payload={'text': 'root'})
    thread.settle(first, 'failed')
    follow_up = thread.completion('p1')
    return brief, follow_up


async def _run_failing_brief(owner):
    """Drain one brief whose turn starts a build, sees it end and then fails; ``(follow_up, waiter)``."""
    seen = {}

    async def execute(authority, ref, row):
        turn = SimpleNamespace(admission_id=row['admission_id'])
        owner.thread.arm('p1', turn)
        seen['follow_up'] = owner.thread.completion('p1')
        seen['waiter'] = _watched(owner, seen['follow_up'].admission_id)
        raise RuntimeError('the provider failed')

    owner.monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    owner.thread.brief('root')
    owner.schedule(REF)
    await asyncio.wait_for(owner.authority.sessions['s'].task, 30)
    return seen['follow_up'], seen['waiter']


def _assert_settled_once(owner, follow_up, waiter):
    assert waiter.done()
    assert _completions(owner.frames).count((follow_up.admission_id, 'cancelled')) == 1
    row = owner.thread.row(follow_up)
    assert (row.status, row.outcome) == ('terminal', 'cancelled')


@pytest.mark.asyncio
async def test_a_failed_turn_settles_them(owner):
    follow_up, waiter = await _run_failing_brief(owner)
    _assert_settled_once(owner, follow_up, waiter)


@pytest.mark.asyncio
@pytest.mark.parametrize('failures', [1, 99], ids=['retried', 'recovered'])
async def test_a_settlement_that_committed_but_reported_failure_settles_them(owner, failures):
    admissions = owner.authority.persistence.admissions
    settle, remaining = admissions.settle, [failures]

    def commits_then_fails(**call):
        settled = settle(**call)
        if remaining[0]:
            remaining[0] -= 1
            raise sqlite3.OperationalError('database is locked')
        return settled

    owner.monkeypatch.setattr(session_settlement_recovery, '_SETTLE_RETRY_DELAYS_S', (0, 0))
    owner.monkeypatch.setattr(admissions, 'settle', commits_then_fails, raising=False)
    follow_up, waiter = await _run_failing_brief(owner)
    assert remaining[0] < failures
    _assert_settled_once(owner, follow_up, waiter)


@pytest.mark.asyncio
async def test_discarding_an_uncertain_brief_settles_them_and_a_retry_adds_nothing(owner):
    thread, authority = owner.thread, owner.authority
    thread.brief('root')
    root = thread.claim()
    thread.arm('p1', root)
    follow_up = thread.completion('p1')
    authority.epoch = thread.epoch = authority.persistence.runtime.begin_epoch(instance_id='after-the-crash')
    authority.persistence.admissions.recover(epoch=authority.epoch)
    waiter = _watched(owner, follow_up.admission_id)
    for _ in range(2):
        await authority.resolve_unknown(ACTOR, REF, root.admission_id, root.generation)
        _assert_settled_once(owner, follow_up, waiter)


@pytest.mark.asyncio
async def test_cancelling_a_queued_brief_settles_them(owner):
    brief, follow_up = _queued_brief_with_follow_up(owner)
    waiter = _watched(owner, follow_up.admission_id)
    for _ in range(2):
        await owner.authority.cancel_queued(ACTOR, REF, brief.admission_id)
        _assert_settled_once(owner, follow_up, waiter)


@pytest.mark.asyncio
async def test_a_queued_brief_its_owner_refuses_settles_them(owner):
    brief, follow_up = _queued_brief_with_follow_up(owner)
    waiter = _watched(owner, follow_up.admission_id)
    assert await owner.authority._refuse_head(REF, brief.admission_id, 'permission_denied')
    _assert_settled_once(owner, follow_up, waiter)


@pytest.mark.asyncio
async def test_editing_a_queued_brief_settles_them(owner):
    interactive(owner.authority.persistence)
    brief, follow_up = _queued_brief_with_follow_up(owner)
    waiter = _watched(owner, follow_up.admission_id)
    reply = await _call(_connection(owner.authority), 'prompt.replace_queued', admission_id=brief.admission_id,
                        text='edited', submission_id='edit-1')
    assert 'error' not in reply, reply
    _assert_settled_once(owner, follow_up, waiter)
