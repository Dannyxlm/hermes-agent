"""A producer turn's Bot Chat reply alerts the phone only when it opens with [NEEDS YOU].

A real authority, ``SessionDB`` and ``PushService`` outbox drive the admission drain; only the model
(the turn's reply) and Apple (the sender) are stand-ins.
"""
import uuid
from types import SimpleNamespace

import pytest

from gateway import session_home_alert
from gateway.session_contract import SessionActor, Submission
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_provider import DeliveryResult

_REAL_PUSH_SERVICE = session_home_alert.push_service


class Sender:
    def __init__(self):
        self.jobs = []

    def send(self, job):
        self.jobs.append(job)
        return DeliveryResult("accepted")

    def close(self):
        pass


ACTOR = SessionActor('test-owner', 'default', frozenset({'session:create', 'session:submit', 'session:read'}), 'fixture')


async def _home(tmp_path, monkeypatch, *, categories=("attention",), title='Bot Chat', register_lease=True):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import SessionAuthority, initialize_session_authority
    from gateway.session_local import create_local_session
    from gateway.session_local_title import title_new_session
    from persistence_assembly import open_persistence, profile_scope
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(SessionAuthority, '_schedule', lambda self, ref: None)  # the test drains
    monkeypatch.setattr('gateway.session_bot._watch_reply', lambda *args: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    db = open_persistence(profile_scope(home=tmp_path))
    authority = await initialize_session_authority(
        runner, profile_id='default', instance_id='needs-you', persistence=db)
    ref = create_local_session(authority, ACTOR, dict(request_id='bot', source='gui', model='fixture', toolsets=[]))
    title_new_session(authority, ref, title)
    authority.sessions[ref.session_id].subscribers['viewer'] = ACTOR  # Home is open somewhere
    sender = Sender()
    service = PushService(tmp_path / 'outbox.sqlite3', sender)
    monkeypatch.setattr(session_home_alert, 'push_service', lambda: service)
    scope = Scope('native', 'default', ref.session_id)
    if register_lease:
        service.register('principal', scope, installation_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()),
                         token='aa' * 32, environment='production', categories=list(categories), preview_enabled=True)
    return SimpleNamespace(runner=runner, authority=authority, ref=ref, service=service, sender=sender, db=db)


def _reply_with(home, text):
    async def handle(event):
        return text
    home.runner._handle_message = handle


async def _producer_turn(home, text, *, message='[Cronjob "Box doctor"] report', **params):
    """A scheduled report delivered with deliver=bot-chat: a producer admission, then the drain."""
    from gateway.session_bot import deliver
    connection = SimpleNamespace(authority=home.authority, actor=ACTOR)
    await deliver(connection, dict(id=uuid.uuid4().hex, profile='default', message=message, **params))
    _reply_with(home, text)
    await home.authority._drain(home.ref)
    home.service.drain_once()
    return home.sender.jobs


# The admitted text of a heartbeat round that staged a decision (cron/scheduler_delivery.bot_chat_message).
DECISION = ('[Cronjob "Ava heartbeat" output — scheduled job, not the user. Review it, act on anything that '
            'needs action, and summarize for the chat.]\n\n[NEEDS YOU] Staged | ready for your decision\n'
            'A. Gmail reply saved, unsent.')


@pytest.mark.asyncio
async def test_a_producer_reply_that_needs_you_alerts_as_attention_once(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)  # only "Someone needs you" is on
    try:
        jobs = await _producer_turn(home, '[NEEDS YOU] The lease renewal needs your signature by Friday.')
        assert len(jobs) == 1
        payload = jobs[0]['payload']
        assert payload['hermex.status'] == 'complete'
        assert payload['hermex.destination']['surface'] == 'native'
        assert payload['hermex.destination']['canonical_root_id'] == home.ref.session_id
        # The marker is the producer's signal, never the alert's words; the agent titles it, not "default".
        assert payload['aps']['alert']['body'] == 'The lease renewal needs your signature by Friday.'
        assert payload['aps']['alert']['title'] == 'Ava'
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('text', [
    "Box doctor's report checks out. Nothing here needs you tonight.",
    "Routine summary.\n[NEEDS YOU] quoted later is prose, not the marker.",
])
async def test_routine_producer_replies_only_stay_unread(tmp_path, monkeypatch, text):
    home = await _home(tmp_path, monkeypatch, categories=('attention', 'completion'))
    try:
        assert await _producer_turn(home, text) == []
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_a_viewer_turn_never_takes_the_producer_path(tmp_path, monkeypatch):
    """Danny's own prompt already alerts through its turn's push projection: no second alert here."""
    home = await _home(tmp_path, monkeypatch, categories=('attention', 'completion'))
    try:
        await home.authority.submit(ACTOR, Submission('r1', home.ref, {'text': 'what is left?'}, 'queue'))
        _reply_with(home, '[NEEDS YOU] Pick a date.')
        await home.authority._drain(home.ref)
        home.service.drain_once()
        assert home.sender.jobs == []
    finally:
        home.service.close()
        home.db.close()


def test_only_the_canonical_chats_current_tip_is_home(tmp_path):
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope(home=tmp_path)) as db:
        db.sessions.create(NewSession(session_id='root', source='tui'))
        db.sessions.set_title('root', 'Bot Chat')
        db.sessions.create(NewSession(session_id='other', source='tui'))
        assert session_home_alert._canonical_root(db, 'root') == 'root'
        assert session_home_alert._canonical_root(db, 'other') is None, 'another chat is not Home'
        db.sessions.set_archived('root', True)
        assert session_home_alert._canonical_root(db, 'root') is None, 'an archived Home alerts no one'


@pytest.mark.asyncio
async def test_a_broken_outbox_never_fails_the_turn(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        def broken():
            raise OSError('disk gone')
        monkeypatch.setattr(session_home_alert, 'push_service', broken)
        assert await _producer_turn(home, '[NEEDS YOU] still delivered') == []
        rows = home.db.admissions.list(session_id=home.ref.session_id, pending_only=False)
        assert [row.outcome for row in rows] == ['completed']
    finally:
        home.service.close()
        home.db.close()


def test_marker_is_read_case_insensitively_after_leading_whitespace():
    assert session_home_alert.needs_you_body('  [needs you]  Pick a date.') == 'Pick a date.'
    assert session_home_alert.needs_you_body('[NEEDS YOU]') == ''
    assert session_home_alert.needs_you_body('[NEEDS] YOU') is None
    assert session_home_alert.needs_you_body(None) is None


def test_an_explicit_category_overrides_the_status_and_is_validated(tmp_path):
    sender = Sender()
    service = PushService(tmp_path / 'outbox.sqlite3', sender)
    try:
        scope = Scope('native', 'default', 'root')
        service.register('principal', scope, installation_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()),
                         token='bb' * 32, environment='production', categories=['completion'], preview_enabled=False)
        run = service.start_run(scope)
        # Attention-only alerts never reach a device that asked only for finished replies.
        assert service.record(scope, run['run_id'], 'e1', 'complete', category='attention')
        service.drain_once()
        assert sender.jobs == []
        with pytest.raises(ValueError):
            service.record(scope, service.start_run(scope)['run_id'], 'e2', 'complete', category='loud')
    finally:
        service.close()


def test_bot_mode_protocol_version_bumped_for_needs_you_rule():
    from bots import roster_probe as bot_mode_probe
    assert bot_mode_probe._BOT_MODE_PROTOCOL_VERSION >= 4


@pytest.mark.asyncio
async def test_all_chats_policy_receives_needs_you_without_explicit_home_lease(tmp_path, monkeypatch):
    """A device on the 'all' alert policy materialises its Home lease via listed=True."""
    home = await _home(tmp_path, monkeypatch, register_lease=False)
    try:
        home.service.set_policy(
            'principal',
            installation_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            policy='all',
            token='cc' * 32,
            environment='production',
            categories=['attention'],
            preview_enabled=True,
        )
        jobs = await _producer_turn(home, '[NEEDS YOU] Urgent approval waiting.')
        assert len(jobs) == 1
        assert jobs[0]['payload']['aps']['alert']['body'] == 'Urgent approval waiting.'
    finally:
        home.service.close()
        home.db.close()


# ── producer-marked decisions (cron bot-chat admitted as ``attention``) ──────────────────────────


@pytest.mark.asyncio
async def test_an_attention_admission_alerts_once_when_the_reply_drops_the_marker(tmp_path, monkeypatch):
    """The 2026-11-29 00:01 miss: Home Ava summarized the decision without the marker. The producer's
    trusted category alerts anyway, previewing the producer's own first line after the marker."""
    home = await _home(tmp_path, monkeypatch)
    try:
        jobs = await _producer_turn(home, 'The heartbeat has two replies ready for you.',
                                    message=DECISION, notification_category='attention')
        assert len(jobs) == 1
        assert jobs[0]['payload']['aps']['alert']['body'] == 'Staged | ready for your decision'
        assert jobs[0]['payload']['hermex.destination']['canonical_root_id'] == home.ref.session_id
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_an_attention_admission_whose_reply_keeps_the_marker_alerts_once_with_the_reply(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        jobs = await _producer_turn(home, '[NEEDS YOU] Two replies wait for your OK.',
                                    message=DECISION, notification_category='attention')
        assert len(jobs) == 1, 'one alert per turn, never one for the admission and one for the reply'
        assert jobs[0]['payload']['aps']['alert']['body'] == 'Two replies wait for your OK.'
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_an_attention_admission_alerts_even_when_the_reply_is_empty(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        jobs = await _producer_turn(home, '', message=DECISION, notification_category='attention')
        assert len(jobs) == 1
        assert jobs[0]['payload']['aps']['alert']['body'] == 'Staged | ready for your decision'
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('error', 'retried', 'flag'), [
    ('Error code: 503 overloaded', True, {'failed': True}),
    ('Error code: 401 invalid api key', False, {'failed': True}),
    ('partial answer that mentions the provider rate limit', None, {'partial': True}),  # error, no failed flag
])
async def test_a_failed_attention_turn_alerts_once_and_its_retry_never_again(tmp_path, monkeypatch, error, retried, flag):
    """A decision reaches the phone even when Home Ava's turn fails: the delivery's first attempt
    alerts whatever its outcome (previewing the producer's text, not the error), and the one automatic
    retry a transient failure gets (``session_bot._maybe_retry``) never alerts a second time."""
    from gateway.session_bot import deliver
    from gateway.session_results import execution_result
    home = await _home(tmp_path, monkeypatch)
    try:
        connection = SimpleNamespace(authority=home.authority, actor=ACTOR)
        params = dict(id=uuid.uuid4().hex, profile='default', message=DECISION, notification_category='attention')
        await deliver(connection, params)

        async def fail(event):
            execution_result.get()['result'] = {'final_response': error, 'messages': [], **flag,
                                                'completed': False, 'error': error}
            return error
        home.runner._handle_message = fail
        await home.authority._drain(home.ref)
        home.service.drain_once()
        assert len(home.sender.jobs) == 1
        assert home.sender.jobs[0]['payload']['aps']['alert']['body'] == 'Staged | ready for your decision'
        await deliver(connection, params)  # cron's same-id replay: admits the one retry when eligible
        _reply_with(home, '[NEEDS YOU] Two replies wait for your OK.')
        await home.authority._drain(home.ref)
        home.service.drain_once()
        rows = home.db.admissions.list(session_id=home.ref.session_id, pending_only=False)
        if retried is not None:
            assert [row.outcome for row in rows] == (['failed', 'completed'] if retried else ['failed'])
        assert len(home.sender.jobs) == 1, 'one decision, one alert'
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_an_unmarked_producer_keeps_the_reply_driven_alert(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        jobs = await _producer_turn(home, '[NEEDS YOU] Ava judged this one needs you.', message=DECISION.replace('[NEEDS YOU] ', ''))
        assert len(jobs) == 1
        assert jobs[0]['payload']['aps']['alert']['body'] == 'Ava judged this one needs you.'
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_a_marked_message_without_the_attention_category_never_alerts_on_its_text(tmp_path, monkeypatch):
    """The gateway never infers attention from message text: a producer's [NEEDS YOU] admitted as a
    plain result alerts only if Home Ava's own reply opens with the marker."""
    home = await _home(tmp_path, monkeypatch)
    try:
        assert await _producer_turn(home, 'Two replies are staged.', message=DECISION) == []
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_an_authored_delivery_can_never_be_attention(tmp_path, monkeypatch):
    """A teammate DM (an authored relay) asking for ``attention`` is refused before admission."""
    from gateway.session_bot import deliver
    from persistence.core.errors import AuthorityRefusal
    home = await _home(tmp_path, monkeypatch)
    try:
        with pytest.raises(AuthorityRefusal, match='invalid_params'):
            await deliver(SimpleNamespace(authority=home.authority, actor=ACTOR), dict(
                id=uuid.uuid4().hex, profile='default', message='[NEEDS YOU] buzz him',
                author={'id': 'bot:coder', 'name': 'coder', 'is_bot': True}, notification_category='attention'))
        assert home.db.admissions.list(session_id=home.ref.session_id, pending_only=False) == []
        await home.authority._drain(home.ref)
        home.service.drain_once()
        assert home.sender.jobs == []
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_attention_replay_returns_the_receipt_and_a_category_change_conflicts(tmp_path, monkeypatch):
    from gateway.session_bot import deliver
    from persistence.core.errors import AuthorityRefusal
    home = await _home(tmp_path, monkeypatch)
    try:
        connection = SimpleNamespace(authority=home.authority, actor=ACTOR)
        params = dict(id='c' * 32, profile='default', message=DECISION, notification_category='attention')
        first = await deliver(connection, params)
        assert (await deliver(connection, params))['admission_id'] == first['admission_id']
        for other in ('result', 'diagnostic'):
            with pytest.raises(AuthorityRefusal, match='admission_conflict'):
                await deliver(connection, {**params, 'notification_category': other})
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            await deliver(connection, {k: v for k, v in params.items() if k != 'notification_category'})
        assert len(home.db.admissions.list(session_id=home.ref.session_id, pending_only=False)) == 1
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_attention_outside_home_records_nothing(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(session_home_alert, '_canonical_root', lambda store, sid: None)
        assert await _producer_turn(home, 'summary', message=DECISION, notification_category='attention') == []
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_attention_in_a_compute_host_child_records_nothing(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        # The real push_service, resolving to this fixture's outbox: only the compute-host gate differs.
        monkeypatch.setattr(session_home_alert, 'push_service', _REAL_PUSH_SERVICE)
        monkeypatch.setattr('tui_gateway.mobile_push.service_for_home', lambda _home: home.service)
        monkeypatch.setenv('HERMES_COMPUTE_HOST_CHILD', '1')
        assert await _producer_turn(home, 'summary', message=DECISION, notification_category='attention') == []
        monkeypatch.delenv('HERMES_COMPUTE_HOST_CHILD')
        assert len(await _producer_turn(home, 'summary', message=DECISION, notification_category='attention')) == 1
    finally:
        home.service.close()
        home.db.close()


@pytest.mark.asyncio
async def test_a_broken_outbox_never_fails_an_attention_turn(tmp_path, monkeypatch):
    home = await _home(tmp_path, monkeypatch)
    try:
        def broken():
            raise OSError('disk gone')
        monkeypatch.setattr(session_home_alert, 'push_service', broken)
        assert await _producer_turn(home, 'summary', message=DECISION, notification_category='attention') == []
        rows = home.db.admissions.list(session_id=home.ref.session_id, pending_only=False)
        assert [row.outcome for row in rows] == ['completed']
    finally:
        home.service.close()
        home.db.close()


def test_the_producer_preview_is_the_text_after_the_marker():
    assert session_home_alert.producer_needs_you_body(DECISION).startswith('Staged | ready for your decision')
    assert session_home_alert.producer_needs_you_body('[NEEDS YOU] bare') == 'bare'
    assert session_home_alert.producer_needs_you_body('[Cronjob "x" output]\n\nno marker') == ''
