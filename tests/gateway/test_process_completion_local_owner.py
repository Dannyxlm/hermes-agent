"""A background process started from a chat that a dashboard/Desktop backend runs reports to that chat.

Such a backend keys its processes by the bare session id, as the API server does, and the gateway's orphan
sweep offers every pending receipt. The gateway used to self-post those to the API server, whose surface guard
refused them, and settled the receipt ``terminal`` while the chat's own poller was still waiting for its turn to
end: the chat never heard that its process finished.
"""
import os
import time

import pytest

from gateway.config import Platform
from gateway.session_authorities import owner_scope
from hermes_cli.active_sessions import release_active_session
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from terminal_backends.process_registry_results import RESULT_RETENTION_SECONDS
from tests.fixtures.storage_seed import seed_session
from tests.gateway import test_process_completion_durability as durability
from tools.process_registry_delivery import legacy_notification_handoff, legacy_notification_submitted, result_path

gateway, recover, state = durability.gateway, durability.recover, durability.state


def finish(authority, sid, process='proc_pane'):
    """A process that a backend keyed by the bare *sid* ran to its end: only its receipt reaches the gateway."""
    registry = ProcessRegistry()
    session = ProcessSession(id=process, command='build', started_at=1.0, session_key=sid, parent_session_id=sid,
                             owner_task_id=sid, notify_on_complete=True, output_buffer='verified final output')
    with owner_scope(authority):
        registry._running[session.id] = session
        registry._finish_exited(session, 0)
    return registry.completion_queue.get_nowait()


def open_pane(authority, sid):
    """The lease a backend holds on the chat it runs, from its first turn until the pane is reaped."""
    from tui_gateway import server
    lease, refusal = server._claim_active_session_slot(
        sid, live_session_id='pane', profile_home=authority.persistence.scope.profile_dir)
    assert lease is not None, refusal
    return lease


@pytest.fixture
def api_posts(gateway, monkeypatch):
    """The API server's own admission behind the self-post, without the socket."""
    from gateway import wake
    from gateway.session_api_turn import admit_api_turn
    from persistence.core.errors import AuthorityRefusal
    posts = []

    class Api:
        supports_async_delivery = False
        gateway_runner = gateway.runner
        _ensure_store = staticmethod(lambda: gateway.primary.persistence)

    async def post(adapter, *, text, session_id, **_kwargs):
        posts.append(session_id)
        if gateway.primary.persistence.sessions.get(session_id) is None:
            raise wake.WakeNotAccepted('no such session', reason='not_found')
        if gateway.primary.persistence.sessions.get(session_id).source == 'api_server':
            return
        try:
            admit_api_turn(adapter, session_id=session_id, user_message=text, conversation_history=[])
        except AuthorityRefusal as exc:
            refused = wake.WakeNotAccepted(str(exc), reason=exc.reason)
            refused.permanent = exc.reason in wake.PERMANENT_SELF_POST_ERROR_CODES
            raise refused from exc

    monkeypatch.setattr(wake, '_self_post_chat_completion', post)
    gateway.runner.adapters[Platform.API_SERVER] = Api()
    return posts


@pytest.mark.asyncio
async def test_a_result_waits_for_the_chats_backend_then_wakes_the_chat_once(gateway, api_posts):
    authority, sid = gateway.primary, gateway.launch.session_id
    pane = open_pane(authority, sid)
    event = finish(authority, sid)

    offered = recover(authority)
    await gateway.runner._drain_watch_notifications(offered)
    assert state(authority, event)['status'] == 'pending', 'the notice was settled under the backend that owes it'
    assert (offered.qsize(), gateway.turns, api_posts) == (1, [], [])

    release_active_session(pane)
    for _ in range(2):
        await gateway.runner._drain_watch_notifications(recover(authority))
    await gateway.settled(authority, sid, 1)
    [turn] = gateway.turns
    assert (turn.chat, 'verified final output' in turn.text) == (sid, True)
    assert state(authority, event)['status'] == 'admitted'
    assert api_posts == []


@pytest.mark.asyncio
async def test_a_result_the_chats_backend_delivered_is_not_delivered_again(gateway, api_posts):
    authority, sid = gateway.primary, gateway.launch.session_id
    pane = open_pane(authority, sid)
    event = finish(authority, sid)
    offered = recover(authority)
    await gateway.runner._drain_watch_notifications(offered)

    with owner_scope(authority):  # the backend's poller, once its turn ended
        assert legacy_notification_handoff(event)
        legacy_notification_submitted(event, True)
    release_active_session(pane)
    waiting = offered.get_nowait()
    waiting.pop('_process_next_retry_at')
    offered.put(waiting)
    await gateway.runner._drain_watch_notifications(offered)
    assert (offered.qsize(), gateway.turns, api_posts) == (0, [], [])
    assert state(authority, event)['reason'] == 'legacy_submit_accepted'


@pytest.mark.asyncio
async def test_a_watch_match_follows_the_same_rule(gateway, api_posts):
    authority, sid = gateway.primary, gateway.launch.session_id
    await gateway.watch(authority, sid)  # with nobody attached a match is only noted, on any route
    pane = open_pane(authority, sid)
    match = gateway.process_event(authority, sid, 'watch_match', session_key=sid, event_id='watch-1', pattern='ready',
                                  output='server ready')
    [waiting] = await gateway.drain(match)
    assert (gateway.turns, api_posts) == ([], [])
    release_active_session(pane)
    waiting.pop('_watch_next_retry_at')
    assert await gateway.drain(waiting) == []
    await gateway.settled(authority, sid, 1)
    assert ['server ready' in turn.text for turn in gateway.turns] == [True]


@pytest.mark.asyncio
async def test_a_closed_chat_is_mounted_for_its_result(gateway, api_posts):
    """The backend is gone and a restart left the ended chat unmounted: nobody but the gateway can tell it."""
    sid = gateway.create(gateway.primary, gateway.connect(gateway.primary), 'pane', 'cli').session_id
    event = finish(gateway.primary, sid)
    gateway.primary.persistence.sessions.end(sid, 'ws_orphan_reap')
    await gateway.stop()
    await gateway.start()
    assert sid not in gateway.primary.sessions
    await gateway.runner._drain_watch_notifications(recover(gateway.primary))
    await gateway.settled(gateway.primary, sid, 1)
    assert [turn.chat for turn in gateway.turns] == [sid]
    assert state(gateway.primary, event)['status'] == 'admitted'


def finish_never_adopted(authority, *, age):
    """A result, filed *age* seconds ago, of a backend's chat that this gateway holds no receipt for."""
    event = finish(authority, seed_session(authority.persistence, 'never-adopted', 'tui'))
    with owner_scope(authority):
        filed = time.time() - age
        os.utime(result_path(event['session_id']), (filed, filed))
    return event


@pytest.mark.asyncio
async def test_a_result_nobody_can_deliver_is_given_up_after_the_retention_time(gateway, api_posts, monkeypatch):
    import gateway.process_completion_delivery as delivery
    authority, ended = gateway.primary, []
    monkeypatch.setattr(delivery, 'end_wait', lambda _home, launch, reason: ended.append((launch, reason)))
    event = finish_never_adopted(authority, age=RESULT_RETENTION_SECONDS + 60)
    offered = recover(authority)
    offered.queue[0]['awaited'] = True
    await gateway.runner._drain_watch_notifications(offered)
    assert (state(authority, event)['status'], state(authority, event)['reason']) == ('terminal', 'owner_gone')
    assert ended == [('process:proc_pane', 'undeliverable')]
    assert offered.empty() and recover(authority).empty()
    assert (gateway.turns, api_posts) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(('age', 'leased'),
                         [(RESULT_RETENTION_SECONDS - 3600, False), (RESULT_RETENTION_SECONDS + 60, True)],
                         ids=['younger', 'older-but-open-in-a-backend'])
async def test_a_result_somebody_may_still_deliver_stays_pending(gateway, api_posts, age, leased):
    authority = gateway.primary
    event = finish_never_adopted(authority, age=age)
    if leased:
        open_pane(authority, 'never-adopted')
    offered = recover(authority)
    await gateway.runner._drain_watch_notifications(offered)
    assert state(authority, event)['status'] == 'pending'
    assert (offered.qsize(), gateway.turns, api_posts) == (1, [], [])


@pytest.mark.asyncio
async def test_an_admission_whose_ack_was_lost_is_reconciled_not_repeated(gateway, api_posts, monkeypatch):
    import gateway.process_completion_delivery as delivery
    authority, sid = gateway.primary, gateway.launch.session_id
    event = finish(authority, sid)

    def crash(*_args):
        raise durability.Crash()
    with monkeypatch.context() as patch:
        patch.setattr(delivery, 'acknowledge_process_admission', crash)
        with pytest.raises(durability.Crash):
            await gateway.runner._deliver_completion_notification('[finished]', event)
    assert state(authority, event)['status'] == 'unknown'
    await gateway.runner._drain_watch_notifications(recover(authority))
    assert state(authority, event)['status'] == 'admitted'
    await gateway.settled(authority, sid, 1)
    assert len(gateway.turns) == 1


@pytest.mark.asyncio
async def test_api_foreign_and_unknown_sessions_keep_the_api_route(gateway, api_posts):
    """Only this profile's stored local chat leaves the API route: another profile's id is not one here."""
    primary, secondary = gateway.primary, gateway.secondary
    seed_session(primary.persistence, 'api-chat', 'api_server')
    seed_session(primary.persistence, 'slack-chat', 'slack')
    other = gateway.create(secondary, gateway.connect(secondary), 'other', 'gui').session_id
    for index, (sid, status) in enumerate((('api-chat', 'pending'), ('slack-chat', 'terminal'), (other, 'terminal'))):
        event = finish(primary, sid, process=f'proc_{index}')
        await gateway.runner._drain_watch_notifications(recover(primary))
        assert (sid, state(primary, event)['status']) == (sid, status)
    assert set(api_posts) <= {'api-chat', 'slack-chat'}
    assert 'api-chat' in api_posts
    assert gateway.rows(secondary, other) == gateway.turns == []
