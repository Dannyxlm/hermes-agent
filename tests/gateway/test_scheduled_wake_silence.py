"""A scheduled wake the model ends with a bare silence marker stays quiet in the chat it woke.

The wake arrives through ``prompt.submit`` like a typed message, so its marker used to be answered with
"The model returned only a silence marker for a message that needed a reply". Only the scheduler's own saved
record proves a wake: a person's message that borrows a wake's request id still gets that warning, and so does
a person who writes into a running wake.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, StreamingConfig
from gateway.run import GatewayRunner
from gateway.session_authority import initialize_session_authority
from gateway.session_busy_controls import correct
from gateway.session_contract import SessionActor, Submission
from gateway.session_local import create_local_session
from persistence.conversation.messages import ConversationRequest, TranscriptView
from tests.fakes.fake_llm_provider import MODEL_ID, FakeLLMServer, Text, ToolCall, write_hermes_home
from tests.fixtures.storage_read import conversation
from tests.waiting import async_wait_until

SILENT = '[SILENT]'
ANSWER = 'The build passed.'
WARNING = 'needed a reply'
CAPABILITIES = frozenset({'session:create', 'session:submit', 'session:read', 'session:control'})


def _saved_wake(home, session_id):
    """What the scheduler saves (``bot_chat_legacy.defer``, then the claim) before it submits a wake."""
    from cron.bot_chat_legacy import _pending_path, defer
    from cron.session_delivery import WAKE_REQUEST_PREFIX, _delivery_key, wake_message
    job = {'id': 'job', 'name': 'build check', 'execution_id': 'run-1'}
    key = _delivery_key(home, job, session_id, False)
    record = defer(key, job, 'Check the build.', home, for_failure=False, session_id=session_id)
    record.update(status='claimed', target_session_id=session_id)
    _pending_path(key).write_text(json.dumps(record), encoding='utf-8')
    return WAKE_REQUEST_PREFIX + key, wake_message(job, 'Check the build.')


@pytest.mark.asyncio
@pytest.mark.parametrize('sender, reply', [
    ('wake', SILENT), ('wake', ANSWER), ('wake_a_person_joined', SILENT), ('wake_a_person_joined', ANSWER),
    ('wake_a_person_joined_before_its_agent', ANSWER), ('wake_a_person_joined_after_its_agent', ANSWER), ('person', SILENT),
    ('person_with_a_wakes_id', SILENT)])
async def test_only_a_scheduled_wake_may_end_in_silence(sender, reply, tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr('gateway.run._hermes_home', tmp_path)
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-fake-e2e')
    loop = asyncio.get_running_loop()
    steers = []
    answered = []

    def steer(generation):
        params = {'session_id': ref.session_id, 'text': 'Did it pass?', 'execution_generation': generation}
        sent = correct(SimpleNamespace(authority=authority, actor=actor), ref, params, verb='steer')
        steers.append(asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=10)['status'])

    def respond(_request):
        if steers and reply == ANSWER and not answered:
            answered.append(True)
            return ToolCall('todo_list', {}, text=ANSWER)  # the answer, then only a marker to close the turn
        if sender == 'wake_a_person_joined' and not steers:
            steer(authority.executing[ref.session_id])
            return ToolCall('todo_list', {})  # his words join this turn after the tool, before its last reply
        return Text(SILENT if answered else reply, chunk_chars=4)

    with FakeLLMServer(respond) as model:
        write_hermes_home(tmp_path, model.base_url, extra_config=(
            'platform_toolsets: {tui: [todo]}\ntools: {tool_search: {enabled: "off"}}\n'
            'skills: {creation_nudge_interval: 0}\nmemory: {nudge_interval: 0}\n'))
        runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions', streaming=StreamingConfig()))
        runner._running = True
        runner._gateway_loop = loop
        authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
        try:
            actor = SessionActor('fixture', authority.profile_id, CAPABILITIES, 'fixture')
            ref = create_local_session(authority, actor, {
                'request_id': 'create', 'source': 'tui', 'cwd': str(tmp_path), 'model': MODEL_ID, 'toolsets': ['todo']})
            live = authority.sessions[ref.session_id]
            frames = []
            live.event_stream.observers.add(lambda frame: frames.append(frame['params']))
            request_id, text = _saved_wake(authority.persistence.scope.profile_dir, ref.session_id)
            adopt = authority.adopt_agent

            def adopt_around_a_steer(session_id, generation, agent):
                if sender.endswith('before_its_agent'):
                    steer(generation)
                adopt(session_id, generation, agent)
                if sender.endswith('after_its_agent'):
                    steer(generation)

            monkeypatch.setattr(authority, 'adopt_agent', adopt_around_a_steer)
            if sender == 'person':
                request_id = 'typed'
            if sender.startswith('person'):
                text = 'Did the build pass?'
            await authority.submit(actor, Submission(request_id, ref, {'text': text, 'finite': True}, 'queue'))
            await async_wait_until(lambda: any(f['type'] == 'message.complete' for f in frames),
                                   timeout=15, what="the viewer's completion")
            await asyncio.wait_for(asyncio.shield(live.task), timeout=10)

            complete, = [f['payload'] for f in frames if f['type'] == 'message.complete']
            deltas = ''.join(f['payload'].get('text') or '' for f in frames if f['type'] == 'message.delta')
            target = authority.persistence.bindings.receipt(ref.session_id).current_target
            rows = conversation(authority.persistence, target, ConversationRequest(view=TranscriptView.ALL))
            final = next(r for r in reversed(rows) if r['role'] == 'assistant')
            assert complete['outcome'] == 'completed'
            assert steers == (['queued'] if sender.startswith('wake_a_person_joined') else [])
            if sender != 'wake' and reply == SILENT:
                assert WARNING in complete['text']
            elif reply == SILENT:
                assert complete['text'] == deltas == ''
                assert final['display_kind'] == 'hidden'
            else:
                assert complete['text'] == ANSWER
                assert final['content'] == ANSWER and final.get('display_kind') != 'hidden'
        finally:
            runner.session_store.close_all_db_handles()
