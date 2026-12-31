"""A message typed in an app, cut off when the gateway dies, never freezes its chat and never runs twice.

Desktop, web, phone, TUI and CLI chats submit through ``prompt.submit``. The next owner cannot know which of
the lost turn's actions ran, so it is never run again; the chat says so, and what was queued behind it runs.
"""
import asyncio
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from agent.turn_failure_copy import FAILED_TURN_NOTICE
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_contract import SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket
from tests.gateway.test_unknown_automation_settles import (
    Peer, _automation_head, _lost_head_then_restart, _person_head, _runner, _statuses,
)
from tests.waiting import async_wait_until

NOTICE = 'interrupted before Hermes finished it'


def _rows(home):
    with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
        return {rid: (status, outcome) for rid, status, outcome in db.execute(
            'SELECT request_id,status,outcome FROM session_admissions')}


def _marked_by_shutdown(home):
    """A reboot sends SIGTERM first: shutdown marks every running chat for the startup auto-resume before it
    drains, then the kill lands mid-drain."""
    from datetime import datetime
    with closing(sqlite3.connect(home / 'state.db')) as db, db:
        for rowid, raw in db.execute('SELECT rowid,entry_json FROM gateway_routing').fetchall():
            entry = {**json.loads(raw), 'resume_pending': True, 'resume_reason': 'shutdown_timeout',
                     'last_resume_marked_at': datetime.now().isoformat()}
            db.execute('UPDATE gateway_routing SET entry_json=? WHERE rowid=?', (json.dumps(entry), rowid))


def _last_user_texts(peer):
    return [str(next((m.get('content') for m in reversed(r['messages']) if m['role'] == 'user'), '')) for r in peer.requests]


@pytest.mark.platforms('linux')
def test_a_killed_gateway_reports_the_lost_turn_once_and_runs_the_queue_behind_it(tmp_path):
    """Two kills in a row through the real daemon boot. ``busy`` has messages queued behind the lost turn;
    ``alone`` has none, so nothing canonical is left pending there and the legacy startup auto-resume must
    not take the lost turn for its own and continue it."""
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.requests, peer.blocked, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False}, 'model': {'provider': 'custom', 'default': 'm', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}}, 'platform_toolsets': {'cli': []}}), encoding='utf-8')
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1')
    sids = {}

    async def send(ws, name, input_id, text):
        reply = await rpc(ws, 'prompt.submit', session_id=sids[name], input_id=input_id, text=text)
        assert 'result' in reply, reply
        return reply['result']

    async def cut_off(desc, proc, turn):
        """Start a turn in both chats, queue one more message in ``busy``, then kill the gateway."""
        async with websocket(home, desc) as ws:
            for name in ('busy', 'alone'):
                if name in sids:
                    await rpc(ws, 'session.resume', session_id=sids[name])
                else:
                    made = await rpc(ws, 'session.create', request_id=name, source='gui', cwd=str(home), model='m', toolsets=[])
                    sids[name] = made['result']['session_id']
                peer.blocked.clear()
                await send(ws, name, f'{name}-lost-{turn}', 'BLOCK_STARTED')
                assert await asyncio.to_thread(peer.blocked.wait, 20)
            await send(ws, 'busy', f'queued-{turn}', f'QUEUED_{turn}')
            proc.kill()
            await asyncio.to_thread(proc.wait, 10)

    async def recovered(desc, turn):
        await async_wait_until(lambda: _rows(home)[f'queued-{turn}'] == ('terminal', 'completed'), timeout=30,
                               what='the message queued behind the lost turn to run on its own')
        async with websocket(home, desc) as ws:
            for name in ('busy', 'alone'):
                view = (await rpc(ws, 'session.resume', session_id=sids[name]))['result']
                # The app retries a send whose answer it never got: same id, so it reads the ending.
                again = await send(ws, name, f'{name}-lost-{turn}', 'BLOCK_STARTED')
                assert (again['status'], again['outcome']) == ('terminal', 'interrupted'), again
                assert not view['pending'], view['pending']
                kinds = [(m['role'], m.get('display_kind')) for m in view['messages']]
                lost = [i for i, m in enumerate(view['messages']) if m.get('content') == 'BLOCK_STARTED']
                assert len(lost) == turn, view['messages']
                assert kinds[lost[-1] + 1] == ('assistant', 'failed_turn'), view['messages']
                assert NOTICE in view['messages'][lost[-1] + 1]['content']
            await send(ws, 'alone', f'later-{turn}', f'LATER_{turn}')
            await async_wait_until(lambda: _rows(home)[f'later-{turn}'] == ('terminal', 'completed'), timeout=30,
                                   what='a later message to run')
    try:
        with daemon(root, home, env, barrier=False) as (proc, desc):
            asyncio.run(cut_off(desc, proc, 1))
        _marked_by_shutdown(home)
        peer.release.set()
        with daemon(root, home, env, barrier=False) as (proc, desc):
            asyncio.run(recovered(desc, 1))
            peer.release.clear()
            asyncio.run(cut_off(desc, proc, 2))
        peer.release.set()
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            asyncio.run(recovered(desc, 2))
        texts = [text.rpartition('\n')[2] for text in _last_user_texts(peer)]
        # One model request per message: nothing replayed, and no synthetic "continue the interrupted task" turn.
        assert sorted(texts) == sorted(['BLOCK_STARTED'] * 4 + ['QUEUED_1', 'QUEUED_2', 'LATER_1', 'LATER_2']), texts
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()


async def _drained(authority):
    authority._schedule(SessionRef('p', 's'))
    live = authority.sessions['s']
    await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain finished')


def _user_and_notices(authority):
    rows = transcript_rows(authority.persistence, 's')
    return [(m['role'], m['content']) for m in rows if m['role'] == 'user' or m.get('display_kind') == 'failed_turn']


def _without_lost_rows(authority):
    """The owner died between the claim's commit and the turn's first transcript write."""
    raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute("DELETE FROM messages"))


async def _boot_again(authority, runner, instance):
    booted = await initialize_session_authority(runner, profile_id='p', instance_id=instance)
    booted.sessions['s'] = authority.sessions['s']
    return booted


async def _lost_without_settlement(tmp_path, monkeypatch, executed, admit_head=_person_head, *, prepare=None):
    """``_lost_head_then_restart``, except that owner 2 dies after it fenced the turn ``unknown`` and before it
    settled anything (or is an older version, which left it so). Owner 3 is the one returned."""
    from gateway import session_unattended_unknown
    with monkeypatch.context() as crash:
        crash.setattr(session_unattended_unknown, 'settle_recovered_unattended', lambda store, epoch: 0)
        store, second, head_id, follower_id = await _lost_head_then_restart(tmp_path, monkeypatch, executed, admit_head)
    assert _statuses(second.persistence)[head_id] == ('unknown', None)
    if prepare is not None:
        prepare(second)
    third = await _boot_again(second, second.runner, 'owner-3')
    return store, third, head_id, follower_id


@pytest.mark.asyncio
@pytest.mark.parametrize('written', [True, False], ids=['after_its_first_write', 'before_its_first_write'])
async def test_the_chat_shows_the_lost_message_even_when_the_turn_never_wrote_it(tmp_path, monkeypatch, written):
    """Also the double restart: owner 2 dies between fencing the turn and settling it."""
    executed = []
    store, authority, head_id, follower_id = await _lost_without_settlement(
        tmp_path, monkeypatch, executed, prepare=None if written else _without_lost_rows)
    try:
        assert _statuses(authority.persistence)[head_id] == ('terminal', 'interrupted')
        (role, text), (_, notice) = _user_and_notices(authority)
        assert (role, text) == ('user', 'HEAD') and NOTICE in notice and 'not be run again' in notice
        await _drained(authority)
        assert executed == ['FOLLOWER'] and _statuses(authority.persistence)[follower_id] == ('terminal', 'completed')
        # Every later boot finds it settled: one notice, nothing more to run.
        again = await _boot_again(authority, authority.runner, 'owner-4')
        await _drained(again)
        assert executed == ['FOLLOWER'] and len(_user_and_notices(again)) == 2
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_reply_that_was_saved_before_the_crash_is_not_called_interrupted(tmp_path, monkeypatch):
    """Only its receipt was lost. A notice under a finished answer would invite sending the request again."""
    def answered(authority):
        seed_messages(authority.persistence, 's', {'role': 'assistant', 'content': 'ALL DONE', 'finish_reason': 'stop'})
    executed = []
    store, authority, head_id, _ = await _lost_without_settlement(tmp_path, monkeypatch, executed, prepare=answered)
    try:
        assert _statuses(authority.persistence)[head_id] == ('terminal', 'interrupted')
        assert _user_and_notices(authority) == [('user', 'HEAD')]
        await _drained(authority)
        assert executed == ['FOLLOWER']
    finally:
        store.close_all_db_handles()


async def _batch_with_a_note_then_restart(tmp_path, monkeypatch, *, written=()):
    """A message and a background result claimed together, then the owner dies having written *written*."""
    store, runner = _runner(tmp_path, monkeypatch, [])
    db, source = store.persistence, SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    seed_session(db, 's', 'telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    first._schedule = lambda ref: None
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    note_id = await _automation_head(first, actor, SessionRef('p', 's'))
    head_id = await _person_head(first, actor, SessionRef('p', 's'))
    db.admissions.claim(epoch=first.epoch, session_id='s', head=note_id, batch=(head_id,))
    if written:
        seed_messages(db, 's', *written)
    return store, await _boot_again(first, runner, 'owner-2'), {note_id, head_id}


@pytest.mark.asyncio
@pytest.mark.parametrize('replied', [False, True], ids=['before_its_first_write', 'after_its_reply'])
async def test_a_lost_message_batched_with_a_background_result_stays_in_the_chat(tmp_path, monkeypatch, replied):
    """The note has no words of the person's to keep; the message beside it does."""
    joined = '[Internal notification, not user input]\nHEAD\n\n[User message]\nHEAD'
    store, authority, batch = await _batch_with_a_note_then_restart(tmp_path, monkeypatch, written=(
        {'role': 'user', 'content': joined, 'display_metadata': {'submission_id': 'head', 'submission_ids': ['head']}},
        {'role': 'assistant', 'content': 'ALL DONE', 'finish_reason': 'stop'}) if replied else ())
    try:
        assert _statuses(authority.persistence) == dict.fromkeys(batch, ('terminal', 'interrupted'))
        shown = _user_and_notices(authority)
        if replied:
            assert shown == [('user', joined)]  # one turn answered both
        else:
            assert shown[0] == ('user', 'HEAD') and len(shown) == 2 and NOTICE in shown[1][1]
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_turn_that_already_said_it_failed_gets_no_second_notice(tmp_path, monkeypatch):
    """Shutdown let the turn close itself; the kill came before its receipt was saved."""
    closed = {'role': 'assistant', 'content': FAILED_TURN_NOTICE, 'display_kind': 'failed_turn',
              'display_metadata': {'error': 'provider down'}}
    store, authority, head_id, _ = await _lost_without_settlement(
        tmp_path, monkeypatch, [], prepare=lambda a: seed_messages(a.persistence, 's', closed))
    try:
        assert _statuses(authority.persistence)[head_id] == ('terminal', 'interrupted')
        assert _user_and_notices(authority) == [('user', 'HEAD'), ('assistant', FAILED_TURN_NOTICE)]
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', [
    {'role': 'assistant', 'content': 'half an ans', 'finish_reason': 'interrupted'},
    {'role': 'assistant', 'content': 'Sending it now.', 'finish_reason': 'tool_calls',
     'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'send', 'arguments': '{}'}}]}],
    ids=['partial_reply', 'open_tool_call'])
async def test_a_turn_lost_mid_reply_or_mid_action_is_called_interrupted(tmp_path, monkeypatch, tail):
    executed = []
    store, authority, _, _ = await _lost_without_settlement(
        tmp_path, monkeypatch, executed, prepare=lambda a: seed_messages(a.persistence, 's', tail))
    try:
        assert [NOTICE in text for _, text in _user_and_notices(authority)] == [False, True]
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_messages_left_for_days_behind_a_lost_turn_wait_for_the_person(tmp_path, monkeypatch):
    """An older version paused chats for good. The first start of this one must not run their old queue."""
    def silent_for_days(authority):
        old = time.time() - 3 * 86400
        raw_holder(authority.persistence)._execute_write(lambda conn: (
            conn.execute('UPDATE messages SET timestamp=?', (old,)),
            conn.execute('UPDATE sessions SET started_at=?, last_activity_at=?', (old, old))))
    executed = []
    store, authority, head_id, follower_id = await _lost_without_settlement(
        tmp_path, monkeypatch, executed, prepare=silent_for_days)
    try:
        await _drained(authority)
        statuses = _statuses(authority.persistence)
        assert statuses[head_id] == ('terminal', 'interrupted') and statuses[follower_id] == ('queued', None)
        assert executed == []
        # Another start in between keeps them held; the person writing again runs the queue in order.
        authority = await _boot_again(authority, authority.runner, 'owner-4')
        await _drained(authority)
        assert executed == []
        actor = AuthorityConnection(authority, Peer(), {'user_id': 'human'}).actor
        await authority.submit(actor, Submission('back', SessionRef('p', 's'), {'text': 'BACK'}, 'queue'),
                               resumes_hold=True)  # as prompt.submit sends it
        await async_wait_until(lambda: 'BACK' in executed, what='the new message to run')
        assert executed == ['FOLLOWER', 'BACK']
    finally:
        store.close_all_db_handles()


async def _one_shot_head(authority, actor, ref):
    return (await authority.submit(actor, Submission('thread-send-1', ref, {'text': 'HEAD', 'finite': True}, 'queue'))).admission_id


async def _thread_update_head(authority, actor, ref):
    return (await authority.submit(actor, Submission('thread_update:1', ref, {'text': 'HEAD'}, 'queue'))).admission_id


@pytest.mark.asyncio
@pytest.mark.parametrize('admit_head', [_one_shot_head, _thread_update_head], ids=['one_shot', 'thread_update'])
async def test_a_turn_its_sender_resolves_itself_still_waits_for_that_sender(tmp_path, monkeypatch, admit_head):
    """The thread tool reads ``unknown`` as cut off, and the update sweeper re-sends on it; settled as
    ``interrupted`` here, an undelivered update would count as delivered."""
    executed = []
    store, authority, head_id, _ = await _lost_head_then_restart(tmp_path, monkeypatch, executed, admit_head)
    try:
        assert _statuses(authority.persistence)[head_id] == ('unknown', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_peer_agents_message_still_waits_for_that_peer(tmp_path, monkeypatch):
    """a2a forwards a peer's message as plain text, like an app's; the peer is told ``unknown`` and decides."""
    executed = []

    async def peer_head(authority, actor, ref):
        head = await _person_head(authority, actor, ref)
        raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute("UPDATE sessions SET source='a2a'"))
        return head
    store, authority, head_id, _ = await _lost_head_then_restart(tmp_path, monkeypatch, executed, peer_head)
    try:
        await _drained(authority)
        assert _statuses(authority.persistence)[head_id] == ('unknown', None) and executed == []
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('waiting', [True, False], ids=['message_waiting', 'nothing_waiting'])
async def test_a_lost_turns_open_question_never_blocks_a_waiting_message(tmp_path, monkeypatch, waiting):
    """The question stays answerable only while nothing waits behind it; the next message moves the chat on."""
    from gateway import session_prompt_ledger as ledger
    executed = []

    def asked(authority):
        repo = authority.persistence.admissions
        lost = next(r for r in repo.list(session_id='s') if r.status == 'unknown')
        ledger.record_open(authority.persistence.state_meta, session_id='s', kind='clarify', prompt_id='q',
                           generation=lost.generation, epoch=lost.owner_epoch, choices=['a'], created_at=time.time(),
                           deadline_at=time.time() + 600, question='Which?')
        if not waiting:
            for r in repo.list(session_id='s'):
                if r.status == 'queued':
                    repo.cancel(epoch=authority.epoch, admission_id=r.admission_id)
    store, authority, head_id, _ = await _lost_without_settlement(tmp_path, monkeypatch, executed, prepare=asked)
    try:
        if not waiting:
            assert _statuses(authority.persistence)[head_id] == ('unknown', None)
            actor = AuthorityConnection(authority, Peer(), {'user_id': 'human'}).actor
            await authority.submit(actor, Submission('next', SessionRef('p', 's'), {'text': 'NEXT'}, 'queue'))
        await _drained(authority)
        assert _statuses(authority.persistence)[head_id] == ('terminal', 'interrupted')
        assert executed == ['FOLLOWER' if waiting else 'NEXT']
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_an_app_turn_this_owner_fenced_still_waits_for_its_viewer(tmp_path, monkeypatch):
    """No restart: the viewer is attached and the answer may still be held here, so Discard stays theirs."""
    executed = []
    store, authority, _, follower_id = await _lost_head_then_restart(tmp_path, monkeypatch, executed, _person_head)
    try:
        repo = authority.persistence.admissions
        running = repo.claim(epoch=authority.epoch, session_id='s')
        repo.mark_unknown(epoch=authority.epoch, admission_id=follower_id, generation=running.generation)
        await _drained(authority)
        assert _statuses(authority.persistence)[follower_id] == ('unknown', None) and executed == []
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_startup_auto_resume_leaves_a_settled_app_message_alone(tmp_path, monkeypatch):
    """An app can write in a Telegram chat, and shutdown marks that chat to be continued at the next start. That
    synthetic turn must stay off once the lost message settled and nothing is pending there."""
    from datetime import datetime
    from types import SimpleNamespace
    from gateway.run_restored_delivery import resumable
    store, authority, head_id, follower_id = await _lost_head_then_restart(tmp_path, monkeypatch, [], _person_head)
    try:
        authority.persistence.admissions.cancel(epoch=authority.epoch, admission_id=follower_id)
        assert _statuses(authority.persistence)[head_id] == ('terminal', 'interrupted')
        runner = SimpleNamespace(
            session_authority=authority, _is_session_running=lambda key: False, _delivery_adapter_for=lambda source: object(),
            _restored_source=lambda entry: SimpleNamespace(platform='telegram'))
        entry = SimpleNamespace(session_id='s', session_key='k', last_resume_marked_at=datetime.now(), updated_at=None)
        assert resumable(runner, entry, 3600) is None
        entry.session_id = 'never-admitted'  # the marker alone would have resumed it
        assert resumable(runner, entry, 3600) is not None
    finally:
        store.close_all_db_handles()
