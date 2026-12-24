"""Credential, session and config storage never runs on the gateway's event loop.

A blocked loop freezes every chat, timer and socket the gateway serves. ``LoopGate`` stands in for
slow storage: it holds its caller until the loop has run again, which can only happen while the
caller sits in a worker thread. That proves the loop keeps running without a wall-clock bound that a
loaded machine would miss.
"""
import asyncio
import errno
import os
import threading
from types import SimpleNamespace

import pytest
import pytest_asyncio

from agent.primary_auth_fallback import (
    RUNTIME_KEY, PrimaryAuthFailure, set_pending_fallback, set_pending_primary_auth_failure,
    take_pending_fallback, take_pending_primary_auth_failure)
from gateway.config import Platform
from gateway.run import GatewayRunner
from gateway.run_turn_prepare import _run_runtime_resolution_off_loop
from gateway.session import SessionSource
from persistence.core.errors import AuthorityRefusal
from persistence.gateway.hosted_rooms import HostedTaskIdentity

WAIT = 10  # a deadline, not a delay: only a regression waits this long


def _on_a_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class LoopGate:
    """``hold()`` blocks until *loop* has run ``turns`` more steps and records whether it did."""

    def __init__(self, loop):
        self.loop, self.held = loop, []

    def hold(self, turns=20):
        ran = threading.Event()

        def step(left):
            if left:
                self.loop.call_soon(step, left - 1)
            else:
                ran.set()
        self.loop.call_soon_threadsafe(step, turns)
        self.held.append(not _on_a_loop() and ran.wait(WAIT))  # waiting on the loop could only time out

    def wrap(self, real):
        def slow(*args, **kwargs):
            self.hold()
            return real(*args, **kwargs)
        return slow

    def check(self, at_least=1):
        assert len(self.held) >= at_least, 'the slow read never ran'
        assert all(self.held), 'a storage read ran on the event loop'


# ── runtime resolution ──────────────────────────────────────────────────

FAILURE = PrimaryAuthFailure(provider='anthropic', error='expired', relogin='hermes auth add anthropic')
ROUTE = {'provider': 'anthropic', 'model': 'primary-model'}
RUNTIME = {'provider': 'openrouter', 'api_key': 'k', 'base_url': 'https://backup.example/v1', 'api_mode': 'chat_completions'}


@pytest.fixture
def runner(monkeypatch):
    """A runner whose own ``_resolve_session_agent_runtime`` meets a slow credential store and falls back."""
    from gateway import run
    runner = object.__new__(GatewayRunner)
    gates = []

    def slow_credentials(*args, **kwargs):
        gates[-1].hold()  # ``choose_pool_key``: the auth.json lock, read and fsync
        return {**RUNTIME, 'model': 'backup-model', '_fallback_notice': 'running on the backup', RUNTIME_KEY: FAILURE}
    monkeypatch.setattr(run, '_resolve_runtime_agent_kwargs', slow_credentials)
    monkeypatch.setattr(run, '_resolve_gateway_model', lambda config=None: 'primary-model')
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {'default': 'primary-model'}})
    monkeypatch.setattr('hermes_cli.runtime_provider._get_model_config', lambda: {'provider': 'anthropic'})
    monkeypatch.setattr('gateway.session_policy.policy_for_source', lambda runner, source: None)
    monkeypatch.setattr(runner, '_resolve_session_key_or_none', lambda source, key: None, raising=False)

    def arm():
        gates.append(LoopGate(asyncio.get_running_loop()))
        return gates[-1]
    runner.arm = arm
    return runner


SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id='1', user_id='1')


async def _direct(runner, monkeypatch):
    model, runtime = await _run_runtime_resolution_off_loop(runner._resolve_session_agent_runtime, source=SOURCE)
    assert (model, runtime['provider']) == ('backup-model', 'openrouter')


async def _hygiene_settings(runner, monkeypatch):
    hs = await runner._hmwa_hygiene_settings(SOURCE, 'key')
    assert (hs.model, hs.provider) == ('backup-model', 'openrouter')


async def _hygiene_run(runner, monkeypatch):
    async def settings(source, session_key):
        return SimpleNamespace(compression_enabled=True, hard_msg_limit=5000, data={})

    async def plan(*args):
        return SimpleNamespace(needs_compress=True)
    compressed = []

    async def compress(attempt, hs, plan, history, msgs, model, runtime, *rest):
        compressed.append((model, runtime['provider']))
    monkeypatch.setattr(runner, '_hmwa_hygiene_settings', settings, raising=False)
    monkeypatch.setattr(runner, '_hmwa_hygiene_plan', plan, raising=False)
    monkeypatch.setattr(runner, '_hmwa_hygiene_detached_attempt', compress, raising=False)
    monkeypatch.setattr(runner, '_event_thread_metadata', lambda event, source: None, raising=False)
    history = [{'role': 'user', 'content': 'x'}] * 4
    await runner._hmwa_run_session_hygiene(None, SOURCE, SimpleNamespace(session_id='s'), 'key', history, 'q', 1)
    assert compressed == [('backup-model', 'openrouter')]


async def _inbound_images(runner, monkeypatch):
    from agent import auxiliary_client
    monkeypatch.setattr(runner, '_decide_image_input_mode', lambda **kw: 'text', raising=False)
    scoped, real = [], auxiliary_client.scoped_runtime_main
    monkeypatch.setattr(auxiliary_client, 'scoped_runtime_main', lambda runtime: scoped.append(runtime) or real(runtime))

    async def describe(text, paths):
        return text + ' (a cat)'
    monkeypatch.setattr(runner, '_enrich_message_with_vision', describe, raising=False)
    assert await runner._enrich_inbound_images(SOURCE, 'key', 'look', ['/cat.png']) == 'look (a cat)'
    assert (scoped[0]['model'], scoped[0]['provider']) == ('backup-model', 'openrouter')


async def _inbound_context_length(runner, monkeypatch):
    async def context_length(model, **kwargs):
        return {('backup-model', 'openrouter'): 4242}[model, kwargs['provider']]
    monkeypatch.setattr('agent.model_metadata.get_model_context_length_async', context_length)
    assert await runner._inbound_model_context_length(SOURCE, 'key') == 4242


@pytest.mark.asyncio
@pytest.mark.parametrize('caller', [_direct, _hygiene_settings, _hygiene_run, _inbound_images, _inbound_context_length])
async def test_slow_credentials_leave_the_loop_running_and_the_turn_its_fallback_notice(runner, monkeypatch, caller):
    """Every async caller resolves in a worker, and what the resolver left for the turn (the fallback
    notice, the failed sign-in) is still there in the coroutine that builds the turn."""
    gate = runner.arm()
    await caller(runner, monkeypatch)
    gate.check()
    assert take_pending_fallback() == ('running on the backup', ROUTE)
    assert take_pending_primary_auth_failure() == FAILURE


@pytest.mark.asyncio
async def test_a_failed_resolution_still_clears_the_previous_turns_notice():
    """The resolver clears the slots before it can fail (#74349): that clear reaches the caller too."""
    set_pending_fallback('from an earlier turn', ROUTE)
    set_pending_primary_auth_failure(FAILURE)

    def refuse():
        set_pending_fallback(None)
        set_pending_primary_auth_failure(None)
        raise RuntimeError('no provider')
    with pytest.raises(RuntimeError, match='no provider'):
        await _run_runtime_resolution_off_loop(refuse)
    assert take_pending_fallback() == (None, None)
    assert take_pending_primary_auth_failure() is None


@pytest.mark.asyncio
async def test_a_lookup_that_records_nothing_keeps_the_pending_notice():
    """``record_notice=False`` lookups leave the turn's one-shot notice for the turn."""
    set_pending_fallback('for this turn', ROUTE)
    assert await _run_runtime_resolution_off_loop(lambda: 'model') == 'model'
    assert take_pending_fallback() == ('for this turn', ROUTE)


@pytest.mark.asyncio
async def test_resolution_reads_the_callers_profile(tmp_path):
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(tmp_path)
    try:
        assert await _run_runtime_resolution_off_loop(get_hermes_home) == tmp_path
    finally:
        reset_hermes_home_override(token)


# ── hosted-room producer ────────────────────────────────────────────────

class Room:
    """One hosted member over the real authority ledger, driven as a room worker thread does."""

    def __init__(self, hosted_owner):
        from gateway.session_hosted_rpc import HostedRoomAuthorityRPC
        self.authority, self.loop, principal, _ = hosted_owner
        self.store = self.authority.persistence
        self.rpc = HostedRoomAuthorityRPC(self.authority, self.loop, room_id='room', member_id='member',
                                          profile='default', principal=principal, authorize=lambda *args: True)
        self.coords = dict(profile='default', source='bot_room')
        self.coords['session_id'] = self.rpc.create(**self.coords, title='Group: room')['session_id']
        self.delivered = []

    def submit(self, task_id, generation):
        def on_terminal(receipt):
            self.delivered.append((receipt['task_id'], receipt['text'], threading.get_ident()))
        return self.rpc.submit(
            **self.coords, prompt=task_id, task=HostedTaskIdentity('room', task_id, 'thread', task_id),
            execution_generation=generation, on_terminal=on_terminal)['admission_id']

    def claim(self):
        return self.store.admissions.claim(epoch=self.authority.epoch, session_id=self.coords['session_id'])

    def settle(self, row, reply):
        self.store.admissions.settle(epoch=self.authority.epoch, admission_id=row.admission_id,
                                     generation=row.generation, outcome='completed',
                                     result={'result': {'final_response': reply}, 'usage': {}})

    def turn(self, task_id, generation, reply):
        admission_id = self.submit(task_id, generation)
        self.settle(self.claim(), reply)
        return admission_id

    def lose(self):
        """The daemon restarts under a running turn: it recovers as ``unknown``."""
        self.authority.epoch = self.store.runtime.begin_epoch(instance_id='restarted')
        self.store.admissions.recover(epoch=self.authority.epoch)

    def on_loop(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(WAIT * 3)

    def tasks(self):
        return [(task_id, text) for task_id, text, _ in self.delivered]


@pytest.fixture
def room(hosted_owner):
    return Room(hosted_owner)


@pytest.fixture
def slow_storage(room, monkeypatch):
    """Every admission list and stored answer the producer reads waits for the loop."""
    from gateway import session_results
    gate, verbs = LoopGate(room.loop), type(room.store.admissions)
    listed = verbs.list

    def slow_list(self, *args, **kwargs):
        if kwargs.get('pending_only') is False:  # the producer's own read, not the authority's
            gate.hold()
        return listed(self, *args, **kwargs)
    monkeypatch.setattr(verbs, 'list', slow_list)
    monkeypatch.setattr(session_results, 'admission_result', gate.wrap(session_results.admission_result))
    return gate


def test_results_history_and_info_read_storage_off_the_loop(room, slow_storage):
    first, second = room.turn('one', 1, 'first'), room.turn('two', 2, 'second')
    slow_storage.held.clear()
    assert [r['text'] for r in room.rpc.results(**room.coords)] == ['first', 'second']
    assert [r['text'] for r in room.rpc.results(**room.coords, admission_ids=[second])] == ['second']
    assert [row['content'] for row in room.rpc.history(**room.coords) if 'task_id' in row] == ['first', 'second']
    assert room.rpc.info(**room.coords)['status'] == 'idle'
    slow_storage.check(at_least=7)
    # The newest is read first; each turn is delivered once, on the loop its driver expects.
    assert room.tasks() == [('two', 'second'), ('one', 'first')]
    assert {ident for *_, ident in room.delivered} == {room.on_loop(_ident())}
    assert first != second


async def _ident():
    return threading.get_ident()


def test_submit_reads_storage_off_the_loop_and_replays_a_settled_turn(room, slow_storage):
    admission_id = room.turn('one', 1, 'answer')
    assert room.submit('one', 1) == admission_id  # the driver retries a submit whose reply it lost
    slow_storage.check(at_least=4)
    assert room.tasks() == [('one', 'answer')]
    room.submit('two', 2)
    room.claim()
    room.lose()
    with pytest.raises(AuthorityRefusal, match='unknown_execution'):
        room.submit('three', 3)
    slow_storage.check()


def test_info_delivers_an_owed_answer_without_rereading_delivered_ones(room, slow_storage, monkeypatch):
    from gateway import session_results
    room.turn('one', 1, 'first')
    room.rpc.info(**room.coords)
    owed = room.turn('two', 2, 'second')
    reads, read = [], session_results.admission_result
    monkeypatch.setattr(session_results, 'admission_result', lambda store, key: reads.append(key) or read(store, key))
    assert room.rpc.info(**room.coords)['active'] is False
    assert room.tasks() == [('one', 'first'), ('two', 'second')]
    assert reads == [owed]
    slow_storage.check()


def test_a_settled_waiter_delivers_without_a_poll_or_a_blocked_loop(room, slow_storage):
    from tests.waiting import wait_until
    admission_id = room.submit('one', 1)
    room.settle(room.claim(), 'answer')

    async def publish():  # what the drain does once the settlement committed
        room.authority.waiters.pop(admission_id).set_result(None)
    room.on_loop(publish())
    wait_until(lambda: room.delivered, what='the terminal callback')
    assert room.tasks() == [('one', 'answer')]
    slow_storage.check()


def test_polls_that_read_the_same_answer_deliver_it_once(room, monkeypatch):
    """The reads interleave now: every poll here holds the answer before any of them may deliver it."""
    from gateway import session_results
    room.turn('one', 1, 'answer')
    polls = ['results', 'info', 'history', 'results']
    together, read = threading.Barrier(len(polls)), session_results.admission_result

    def read_together(store, admission_id):
        saved = read(store, admission_id)
        together.wait(WAIT)
        return saved
    monkeypatch.setattr(session_results, 'admission_result', read_together)

    async def poll():
        return await asyncio.gather(*(room.rpc._dispatch(name, dict(room.coords)) for name in polls))
    results, _, history, _ = room.on_loop(poll())
    assert results[0]['text'] == history[-1]['content'] == 'answer'
    assert room.tasks() == [('one', 'answer')]


def test_an_unreadable_old_answer_does_not_hold_back_a_newer_one(room, monkeypatch):
    """Answers are read in batches: the ones before a failed read are still delivered, then it refuses."""
    from gateway import session_results
    broken = room.turn('one', 1, 'old')
    room.turn('two', 2, 'new')
    read = session_results.admission_result

    def corrupt(store, admission_id):
        if admission_id == broken:
            raise AuthorityRefusal('storage_unavailable')
        return read(store, admission_id)
    monkeypatch.setattr(session_results, 'admission_result', corrupt)
    with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
        room.rpc.results(**room.coords)
    assert room.tasks() == [('two', 'new')]
    monkeypatch.setattr(session_results, 'admission_result', read)
    room.rpc.results(**room.coords)
    assert room.tasks() == [('two', 'new'), ('one', 'old')]  # still owed after the refusal


def _discard(room):
    return room.rpc._dispatch('discard', dict(room.coords, expected_task_id='lost', execution_generation=7))


def test_a_poll_during_a_discard_does_not_settle_the_task_a_second_time(room, monkeypatch):
    """The discarding caller settles the task from its reply. The terminal callback stays silent even
    for a poll that runs while the discard waits for its own read."""
    from gateway import session_results
    room.submit('lost', 7)
    room.claim()
    room.lose()
    read, reading, release = session_results.admission_result, threading.Event(), threading.Event()

    def paused(store, admission_id):
        if not reading.is_set():  # the discard's read: the poll's own go straight through
            reading.set()
            assert release.wait(WAIT)
        return read(store, admission_id)
    monkeypatch.setattr(session_results, 'admission_result', paused)

    async def discard_and_poll():
        discard = asyncio.ensure_future(_discard(room))
        assert await asyncio.to_thread(reading.wait, WAIT)
        try:
            polled = await room.rpc._dispatch('results', dict(room.coords))
        finally:
            release.set()
        return await discard, polled
    receipt, polled = room.on_loop(discard_and_poll())
    assert receipt['discarded'] is True
    assert [r['task_id'] for r in polled] == ['lost']
    assert room.delivered == []


def test_a_discard_that_could_not_answer_leaves_the_task_to_a_later_poll(room, monkeypatch):
    from gateway import session_results
    room.submit('lost', 7)
    room.claim()
    room.lose()

    def unreadable(store, admission_id):
        raise AuthorityRefusal('storage_unavailable')
    with monkeypatch.context() as broken:
        broken.setattr(session_results, 'admission_result', unreadable)
        with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
            room.on_loop(_discard(room))
    assert room.delivered == []
    room.rpc.results(**room.coords)
    assert [task_id for task_id, _ in room.tasks()] == ['lost']


# ── titled lookups and profile routing ──────────────────────────────────

@pytest_asyncio.fixture
async def titled(tmp_path, monkeypatch):
    """``(connection, authority, session id)`` of one local session titled ``Bot Chat``."""
    from gateway.session_controls import AuthorityConnection
    from persistence_assembly import close_stores_under
    from tests.gateway.test_local_source_labels import _authority, _create
    authority, store = await _authority(tmp_path, monkeypatch)
    conn = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': 'owner'})
    sid = await _create(conn, authority, store, 'cli', 'bot')
    assert authority.persistence.sessions.set_title(sid, 'Bot Chat')
    yield conn, authority, sid
    await conn.close()
    close_stores_under(authority.persistence.scope.profile_dir)


def _by_title(conn, method='session.list', title='Bot Chat', **params):
    return conn.dispatch({'id': 1, 'method': method, 'params': {'title': title, **params}})


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['session.list', 'session.create'])
async def test_a_titled_lookup_reads_storage_off_the_loop(titled, monkeypatch, method):
    conn, authority, sid = titled
    gate, verbs = LoopGate(asyncio.get_running_loop()), type(authority.persistence.sessions)
    monkeypatch.setattr(verbs, 'resolve_by_title', gate.wrap(verbs.resolve_by_title))
    reply = await _by_title(conn, method)
    gate.check()
    found = (reply['result']['stored_session_id'] if method == 'session.create'
             else reply['result']['sessions'][0]['session_id'])
    assert found == sid


@pytest.mark.asyncio
async def test_viewers_that_look_up_one_cold_title_together_all_find_it(titled):
    """Each lookup may mount the session. One that lost that race reads again instead of refusing."""
    conn, authority, sid = titled
    del authority.sessions[sid]
    replies = await asyncio.gather(*(_by_title(conn) for _ in range(4)))
    assert [[row['session_id'] for row in reply['result']['sessions']] for reply in replies] == [[sid]] * 4
    assert sid in authority.sessions


@pytest.mark.asyncio
async def test_a_title_nobody_holds_is_an_empty_list_and_a_bad_one_is_refused(titled):
    conn, _, _ = titled
    assert (await _by_title(conn, title='nope'))['result']['sessions'] == []
    assert (await _by_title(conn, title=' '))['error']['message'] == 'invalid_params'


@pytest.mark.asyncio
async def test_routing_a_frame_to_its_profile_reads_the_disk_off_the_loop(titled, monkeypatch):
    from hermes_cli import profiles
    conn, _, sid = titled
    gate = LoopGate(asyncio.get_running_loop())
    monkeypatch.setattr(profiles, 'profile_matches_home', gate.wrap(lambda name, home: name == 'default'))
    reply = await _by_title(conn, profile='default')
    assert reply['result']['sessions'][0]['session_id'] == sid
    gate.check()
    refused = await _by_title(conn, profile='elsewhere')
    assert refused['error']['message'] == 'profile_mismatch'


# ── the OAuth heal's clean mark ─────────────────────────────────────────

@pytest.fixture
def grants(tmp_path, monkeypatch):
    from hermes_cli import auth_oauth_grants
    path = tmp_path / 'cache' / 'oauth_heal_clean.json'
    monkeypatch.setattr(auth_oauth_grants, '_oauth_heal_clean_mark_path', lambda: path)
    yield SimpleNamespace(module=auth_oauth_grants, path=path)
    assert auth_oauth_grants.flush_oauth_heal_clean_marks(timeout=WAIT)


@pytest.fixture
def stuck_disk(monkeypatch):
    """``atomic_json_write`` blocks until ``release`` is set; ``writes`` holds what reached the disk."""
    import utils
    disk = SimpleNamespace(started=threading.Event(), release=threading.Event(), writes=[])
    write = utils.atomic_json_write

    def slow(path, data, **kwargs):
        disk.started.set()
        assert disk.release.wait(WAIT)
        disk.writes.append(data)
        write(path, data, **kwargs)
    monkeypatch.setattr(utils, 'atomic_json_write', slow)
    yield disk
    disk.release.set()


def _on_disk(path):
    import json
    return json.loads(path.read_text(encoding='utf-8'))


def test_a_clean_mark_never_waits_for_the_disk_and_a_burst_becomes_one_write(grants, stuck_disk):
    module = grants.module
    module._persist_oauth_heal_clean_mark('anthropic', ('p', 0))
    assert stuck_disk.started.wait(WAIT)  # returned with the disk stuck; the write is another thread's
    for n in range(1, 50):
        module._persist_oauth_heal_clean_mark('anthropic', ('p', n))
        module._persist_oauth_heal_clean_mark('nous', ('q', n))
    assert module.flush_oauth_heal_clean_marks(timeout=0.01) is False  # nothing is durable yet
    # A process that forgot its in-memory mark still finds the newest one: no locked heal again.
    assert module._persisted_oauth_heal_fingerprint('anthropic') == ['p', 49]
    stuck_disk.release.set()
    assert module.flush_oauth_heal_clean_marks(timeout=WAIT) is True
    assert _on_disk(grants.path) == {'anthropic': ['p', 49], 'nous': ['q', 49]}
    assert len(stuck_disk.writes) == 2  # the first mark, then the whole burst
    assert module._persisted_oauth_heal_fingerprint('nous') == ['q', 49]
    if os.name == 'posix':
        assert grants.path.stat().st_mode & 0o777 == 0o600


def test_a_mark_already_on_disk_is_not_written_again(grants, stuck_disk):
    stuck_disk.release.set()
    for _ in range(2):
        grants.module._persist_oauth_heal_clean_mark('anthropic', ('p', (1, 2)))
        assert grants.module.flush_oauth_heal_clean_marks(timeout=WAIT)
    assert stuck_disk.writes == [{'anthropic': ['p', [1, 2]]}]


def test_a_failed_mark_write_is_dropped_and_the_next_one_lands(grants, monkeypatch):
    """The mark is a cache: a full disk costs the next process one heal, never a stuck writer."""
    import utils

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, 'No space left on device')
    with monkeypatch.context() as broken:
        broken.setattr(utils, 'atomic_json_write', full)
        grants.module._persist_oauth_heal_clean_mark('anthropic', ('p', 1))
        assert grants.module.flush_oauth_heal_clean_marks(timeout=WAIT)
    assert grants.module._persisted_oauth_heal_fingerprint('anthropic') is None
    grants.module._persist_oauth_heal_clean_mark('nous', ('q', 1))
    assert grants.module.flush_oauth_heal_clean_marks(timeout=WAIT)
    assert _on_disk(grants.path) == {'nous': ['q', 1]}


def test_a_mark_stamped_when_no_thread_can_start_is_written_by_its_caller(grants, monkeypatch):
    """At interpreter shutdown a new thread is refused."""
    monkeypatch.setattr(grants.module, '_clean_mark_writer', grants.module._CleanMarkWriter())

    def refuse(self):
        raise RuntimeError("can't create new thread at interpreter shutdown")
    with monkeypatch.context() as late:
        late.setattr(threading.Thread, 'start', refuse)
        grants.module._persist_oauth_heal_clean_mark('anthropic', ('p', 1))
    assert _on_disk(grants.path) == {'anthropic': ['p', 1]}


def test_a_process_that_exits_right_after_the_stamp_keeps_the_mark(tmp_path):
    """``hermes`` one-shots stamp and exit: the exit hook drains the writer."""
    import subprocess
    import sys
    script = ("from pathlib import Path; import sys, time, utils\n"
              "write = utils.atomic_json_write\n"
              "utils.atomic_json_write = lambda *a, **k: (time.sleep(0.2), write(*a, **k))\n"
              "from hermes_cli import auth_oauth_grants as grants\n"
              "grants._oauth_heal_clean_mark_path = lambda: Path(sys.argv[1])\n"
              "grants._persist_oauth_heal_clean_mark('anthropic', ('p', 1))\n")
    path = tmp_path / 'cache' / 'oauth_heal_clean.json'
    done = subprocess.run([sys.executable, '-c', script, str(path)], capture_output=True, text=True, timeout=60, check=False,
                          env={**os.environ, 'HERMES_HOME': str(tmp_path)})
    assert done.returncode == 0, done.stderr
    assert _on_disk(path) == {'anthropic': ['p', 1]}


# ── config.yaml reads ───────────────────────────────────────────────────

@pytest.fixture
def config(tmp_path, monkeypatch):
    """``(path, parses)``: a config file and one entry per time it was parsed."""
    import utils
    path, parses, parse = tmp_path / 'config.yaml', [], utils.fast_safe_load
    path.write_text('model: {default: aaa}\nlist: [1]\n', encoding='utf-8')

    def counting(stream):
        parses.append(1)
        return parse(stream)
    monkeypatch.setattr(utils, 'fast_safe_load', counting)
    return path, parses


def test_an_unchanged_config_is_parsed_once_and_every_reader_owns_its_copy(config):
    from hermes_cli.config_backend import read_config_doc, read_config_doc_readonly
    path, parses = config
    first = read_config_doc(path)
    first['model']['default'] = 'changed by its reader'
    first['list'].append(2)
    assert read_config_doc(path) == {'model': {'default': 'aaa'}, 'list': [1]}
    assert read_config_doc_readonly(path) == {'model': {'default': 'aaa'}, 'list': [1]}
    assert len(parses) == 1


def test_a_changed_config_is_read_at_once(config):
    from hermes_cli.config_backend import read_config_doc
    path, _ = config
    assert read_config_doc(path)['model']['default'] == 'aaa'
    for name in ('bbb', 'ccc', 'ddd'):  # same size, same timestamp tick: only the content tells them apart
        path.write_text(f'model: {{default: {name}}}\nlist: [1]\n', encoding='utf-8')
        assert read_config_doc(path)['model']['default'] == name
    replacement = path.with_suffix('.new')
    replacement.write_text('model: {default: eee}\nlist: [1]\n', encoding='utf-8')
    os.replace(replacement, path)
    assert read_config_doc(path)['model']['default'] == 'eee'


def test_a_config_that_broke_or_vanished_raises_instead_of_answering_from_the_cache(config, monkeypatch):
    from hermes_yaml import YAMLError
    from hermes_cli import config_backend
    path, _ = config
    config_backend.read_config_doc(path)

    def refuse(file, *args, **kwargs):
        raise OSError(errno.EMFILE, 'Too many open files')
    with monkeypatch.context() as exhausted:
        exhausted.setattr(config_backend, 'open', refuse, raising=False)
        with pytest.raises(OSError, match='Too many open files'):
            config_backend.read_config_doc(path)
    path.write_text('model: [unclosed\n', encoding='utf-8')
    for _ in range(2):  # a failed parse is never cached
        with pytest.raises(YAMLError):
            config_backend.read_config_doc(path)
    path.write_text('', encoding='utf-8')
    assert config_backend.read_config_doc(path) is None
    path.unlink()
    with pytest.raises(FileNotFoundError):
        config_backend.read_config_doc(path)
