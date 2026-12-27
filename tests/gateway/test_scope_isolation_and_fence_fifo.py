"""Owner scopes, worker lifetime and the admission barriers on the real gateway."""
import asyncio
from pathlib import Path
import threading

import pytest

from gateway.session_contract import SessionActor, SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from persistence_assembly import close_stores_under
from tests.gateway.test_native_admission_arrival_order import X, _held_owner, _order
from tests.gateway.test_prompt_attachments import _ONE_PX_PNG, _authority
from tests.gateway.test_rpc_scope_off_loop import _authority as scoped_owner


@pytest.mark.asyncio
async def test_owner_scope_never_shares_an_installed_dict(tmp_path):
    from agent.prepared_scopes import prepared_for, remember_prepared, scope_generation
    from agent.secret_scope import current_secret_scope, refresh_installed_secret_scope
    from gateway.session_authorities import async_owner_scope, owner_scope
    from hermes_cli.profile_env import invalidate_env_file_cache

    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    key = 'ISOLATION_FIXTURE'
    (b / '.env').write_text(f'{key}=secondary\n')
    first, second = scoped_owner(a), scoped_owner(b)
    async with async_owner_scope(second):
        installed = current_secret_scope()
        assert installed[key] == 'secondary'
        installed['scratch'] = 'local'
        async with async_owner_scope(second):
            assert 'scratch' not in current_secret_scope()
        async with async_owner_scope(first):
            assert key not in current_secret_scope()
            assert not refresh_installed_secret_scope(b)
            assert key not in current_secret_scope()
        assert current_secret_scope() is installed
        (b / '.env').write_text(f'{key}=updated\n')
        invalidate_env_file_cache(b / '.env')
        assert refresh_installed_secret_scope(b) is True
        assert installed[key] == 'updated' and 'scratch' not in installed
        with remember_prepared(b, (installed, {}), scope_generation()):
            assert prepared_for(a) is None and prepared_for(b, 'launch') is None
            with owner_scope(second):
                current_secret_scope().clear()
            assert prepared_for(b)[0][key] == 'updated'
            with owner_scope(first):
                assert key not in current_secret_scope()
            assert refresh_installed_secret_scope(b)
            assert prepared_for(b) is None
    async with async_owner_scope(first):
        assert key not in current_secret_scope()


@pytest.mark.asyncio
async def test_unknown_rpc_observes_registration_and_retirement(tmp_path, monkeypatch):
    from hermes_cli import plugins
    from gateway import session_authorities
    from tests.gateway.test_session_plugin_rpc import _PLUGIN

    authority = await _authority(tmp_path, monkeypatch, None)
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_plugin_manager', manager)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    request = {'id': 1, 'method': 'plugin.pane-demo.pane.state', 'params': {'n': 4}}
    try:
        assert (await connection.dispatch(request))['error']['code'] == -32601
        with monkeypatch.context() as patch:
            patch.setattr(session_authorities, 'async_owner_scope', lambda _: pytest.fail('scope hop'))
            assert (await connection.dispatch(request))['error']['code'] == -32601
            assert (await connection.dispatch({'method': 'unknown'}))['error']['code'] == -32601
        plugin = tmp_path / 'plugins' / 'pane-demo'
        plugin.mkdir(parents=True)
        (plugin / 'plugin.yaml').write_text('name: pane-demo\nversion: 0.1.0\n')
        (plugin / '__init__.py').write_text(_PLUGIN)
        (tmp_path / 'config.yaml').write_text('plugins: {enabled: [pane-demo]}\n')
        manager.discover_and_load(force=True)
        assert (await connection.dispatch(request))['result']['n'] == 4
        manager.unload('pane-demo')
        assert (await connection.dispatch(request))['error']['code'] == -32601

        async def retire(owner, sid):
            owner.retired = True
        monkeypatch.setattr('gateway.session_local_adoption.adopt_before_restore', retire)
        reply = await connection.dispatch({'method': 'unknown', 'params': {'session_id': 'cold'}})
        assert reply['error']['message'] == 'runtime_retired'
    finally:
        await connection.close()
        close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_cancelled_submit_keeps_capture_through_commit_and_fifo(tmp_path, monkeypatch):
    from gateway import session_ingress_media as media
    from gateway.platforms.base import cache_image_from_bytes
    from gateway.session_runtime_workers import mutation_tasks
    authority = await _authority(tmp_path, monkeypatch, None)
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    staged = cache_image_from_bytes(_ONE_PX_PNG, '.png')
    actor = SessionActor('human', 'p', frozenset({'session:submit'}), 't')
    ref = SessionRef('p', 's')
    entered, release = threading.Event(), threading.Event()
    capture, paths = media.admit_attachments, []
    loop_thread = threading.get_ident()

    def held(attachments, **kwargs):
        assert threading.get_ident() != loop_thread
        result = capture(attachments, **kwargs)
        if attachments:
            paths.append(result['attachments_v1']['media'][0]['path'])
            entered.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(media, 'admit_attachments', held)
    payload = {'text': 'look', 'attachments': [{'path': staged, 'mime': 'image/png'}]}
    first = asyncio.create_task(authority.submit(actor, Submission('first', ref, payload, 'queue')))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert media._leases[paths[0]] == 1
        second = asyncio.create_task(authority.submit(actor, Submission('next', ref, {'text': 'next'}, 'queue')))
        await asyncio.sleep(0)
        release.set()
        await second
        assert _order(authority) == ['first', 'next']
        assert Path(paths[0]).exists() and not media._leases[paths[0]]
    finally:
        release.set()
        await asyncio.gather(*mutation_tasks(authority))
        close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_fence_refuses_pre_stop_waiters_and_rotation_preserves_followers(tmp_path, monkeypatch):
    from gateway.session_automation import reset_and_rehome_messages
    authority, entered, release, admit, route = await _held_owner(tmp_path, monkeypatch)
    try:
        first = admit(X, 'before', media=True, ingress=True)
        assert await asyncio.to_thread(entered.wait, 5)
        queued = admit(X, 'queued', ingress=True)
        await asyncio.sleep(0)
        authority.fence_route(route(X))
        after = admit(X, 'after')
        release.set()
        assert await asyncio.gather(first, queued) == [None, None]
        old = (await after).ref.session_id
        await admit(X, 'last')
        assert _order(authority) == ['after', 'last']
        entry, lift = await reset_and_rehome_messages(authority.runner, route(X), old)
        try:
            assert entry.session_id != old
            assert authority._current_owner(old) == entry.session_id
            rows = authority.persistence.admissions.list(session_id=entry.session_id)
            assert [row.request_id for row in rows] == ['after', 'last']
            assert authority.sessions[entry.session_id].claim_gate.locked()
        finally:
            lift()
        assert not authority.sessions[entry.session_id].claim_gate.locked()
    finally:
        release.set()
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize('transition', ['retire', 'rotate', 'remove', 'generation', 'settle', 'claim'])
async def test_resume_rechecks_after_worker_read(tmp_path, monkeypatch, transition):
    authority = await _authority(tmp_path, monkeypatch, None)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    entered, release = threading.Event(), threading.Event()
    resolve = connection._resume_target
    stream = authority.sessions['s'].event_stream
    if transition == 'settle':
        stream.execution = {'execution_generation': 1}
    reads = []

    def held(ref):
        reads.append(stream.execution.get('execution_generation'))
        result = resolve(ref)
        entered.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(connection, '_resume_target', held)
    try:
        req = {'method': 'session.resume', 'params': {'session_id': 's'}}
        task = asyncio.create_task(connection.dispatch(req))
        assert await asyncio.to_thread(entered.wait, 5)
        if transition in {'settle', 'claim'}:
            if transition == 'claim':
                authority.executing['s'] = 1
                stream.execution = {'execution_generation': 1, 'authority_epoch': authority.epoch}
            else:
                stream.execution = {}
            release.set()
            assert 'result' in await task
            assert reads == ([1, None] if transition == 'settle' else [None, 1])
            return
        changes = {
            'retire': lambda: setattr(authority, 'retired', True),
            'rotate': lambda: authority.rotated_owners.update(s='new'),
            'generation': lambda: stream.execution.update(execution_generation=77),
            'remove': lambda: authority.sessions.pop('s'),
        }
        changes[transition]()
        release.set()
        reason = {'retire': 'runtime_retired', 'remove': 'not_found'}.get(transition, 'stale_generation')
        assert (await task)['error']['message'] == reason
        assert not connection.subscriptions
    finally:
        release.set()
        await connection.close()
        close_stores_under(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize('method', [
    'groups.list', 'pet.info', 'config.get', 'free_tier.status', 'approval.pending', 'session.worktrees',
])
async def test_read_projection_does_not_flush_token_writes(tmp_path, monkeypatch, method):
    from persistence.sqlite._holder import StoreHolder
    from tests.gateway.test_reconnect_inventory_reuse import _make_authority
    from tui_gateway import server, ws_read_lane

    home, store, _runner, authority = await _make_authority(tmp_path, monkeypatch)
    owner = AuthorityConnection(authority, object(), {'user_id': 'human'})
    try:
        params = {}
        if method in {'approval.pending', 'session.worktrees'}:
            from gateway.session_local import create_local_session
            ref = create_local_session(authority, owner.actor, dict(
                request_id='read', source='gui', cwd=str(tmp_path), model='frozen', toolsets=[]))
            params['session_id'] = ref.session_id
            if method == 'session.worktrees':
                from tests.gateway.test_session_worktrees_rpc import _checkout
                path = _checkout(tmp_path / 'lane', 'feat/example')
                authority.persistence.sessions.patch_model_config(ref.session_id, {'_worktrees': [{'path': path}]})
        if method == 'config.get':
            params['key'] = 'mtime'
        flushes = []
        original = StoreHolder.flush_for_read

        def record(holder):
            flushes.append(holder)
            return original(holder)

        monkeypatch.setattr(StoreHolder, 'flush_for_read', record)
        req = {'id': 1, 'method': method, 'params': params}
        reply = await owner.dispatch(req)
        if reply.get('error', {}).get('code') == -32601:
            reply = await asyncio.to_thread(server.handle_request, req)
        assert 'result' in reply, reply
        if method == 'session.worktrees':
            assert reply['result']['worktrees'][0]['branch'] == 'feat/example'
        assert not flushes
        assert ws_read_lane.is_read(req)
        assert not ws_read_lane.is_read({'method': 'projects.tree'})
    finally:
        await owner.close()
        store.close_all_db_handles()
        close_stores_under(home)


def test_projection_refresh_is_scoped_and_cannot_replace_a_newer_read(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent.secret_scope import current_secret_scope
    from gateway.session_authorities import owner_scope
    from tui_gateway import profile_roster_cache as cache, ws_read_lane

    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    (second / '.env').write_text('ISOLATION_FIXTURE=secondary\n')
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(cache, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    entered, release = threading.Event(), threading.Event()
    flights = []
    submit = ws_read_lane._POOL.submit

    def record(*args):
        flights.append(submit(*args))
        return flights[-1]

    def rebuild():
        entered.set()
        assert release.wait(5)
        return [current_secret_scope()['ISOLATION_FIXTURE']]

    monkeypatch.setattr(ws_read_lane, '_POOL', SimpleNamespace(submit=record))
    key = ('profiles.list', 'same request')
    try:
        with owner_scope(scoped_owner(second)):
            cache.cached_projection(key, lambda: ['original']).clear()
            clock.now = 3
            assert cache.cached_projection(key, rebuild) == ['original']
            assert entered.wait(5)
            assert cache.cached_projection(key, rebuild) == ['original']
            assert len(flights) == 1
            with owner_scope(scoped_owner(first)):
                assert cache.cached_projection(key, lambda: ['first']) == ['first']
            clock.now = 11
            assert cache.cached_projection(key, lambda: ['newer']) == ['newer']
            release.set()
            assert flights[0].result(5) == ['secondary']
            assert cache.cached_projection(key, rebuild) == ['newer']
    finally:
        release.set()
        cache.invalidate()


@pytest.mark.asyncio
async def test_local_rotation_retargets_queued_automation_in_the_same_fifo(tmp_path, monkeypatch):
    from gateway.session_automation import reset_and_rehome_messages
    from gateway.session_local import create_local_session
    from tests.gateway.test_reconnect_inventory_reuse import _make_authority
    home, store, runner, authority = await _make_authority(tmp_path, monkeypatch)
    runner.session_authority = authority
    owner = AuthorityConnection(authority, object(), {'user_id': 'human'})
    try:
        ref = create_local_session(authority, owner.actor, dict(
            request_id='local', source='gui', cwd=str(tmp_path), model='frozen', toolsets=[]))
        sid = ref.session_id
        route = authority.sessions[sid].route
        admissions = authority.persistence.admissions
        before = []
        for text in ('one', 'two'):
            row, created = admissions.admit(
                epoch=authority.epoch, session_id=sid, principal_id='automation:' + route,
                request_id=text, payload={'text': text, 'local_automation_v1': {'target': sid}})
            assert created
            before.append(row.admission_id)
        entry, release = await reset_and_rehome_messages(runner, route, sid)
        release()
        assert entry.session_id != sid
        after = admissions.list(session_id=sid)
        assert [row.admission_id for row in after] == before
        assert all(row.payload['local_automation_v1']['target'] == entry.session_id for row in after)
    finally:
        await owner.close()
        store.close_all_db_handles()
        close_stores_under(home)


@pytest.mark.asyncio
@pytest.mark.parametrize('plugin', [False, True])
async def test_revoke_retires_prepared_and_worker_copies(tmp_path, monkeypatch, plugin):
    from types import SimpleNamespace
    from agent import prepared_scopes
    from agent.secret_scope import current_secret_scope, refresh_installed_secret_scope
    from gateway.session_authorities import async_owner_scope, owner_scope
    from hermes_cli import env_loader, plugins

    home = tmp_path / 'served'
    home.mkdir()
    owner = scoped_owner(home)
    external = {'ISOLATION_FIXTURE': 'old'}
    monkeypatch.setattr(prepared_scopes, 'time', SimpleNamespace(monotonic=lambda: 1))
    monkeypatch.setattr(env_loader, 'get_secret_source_values', lambda path: external.copy())
    async with async_owner_scope(owner):
        installed = current_secret_scope()
        assert installed['ISOLATION_FIXTURE'] == 'old'
        with prepared_scopes.remember_prepared(home, (installed, {}), prepared_scopes.scope_generation()):
            if plugin:
                manager = plugins.PluginManager()
                manager._plugin_secret_sources_reconciled = True
                monkeypatch.setattr('agent.secret_sources.registry.list_plugin_sources', list)
                monkeypatch.setattr(env_loader, 'load_hermes_dotenv', lambda **kwargs: external.clear())
                await asyncio.to_thread(manager._refresh_secret_sources_after_discovery)
            else:
                external.clear()
                assert refresh_installed_secret_scope(home)
            assert 'ISOLATION_FIXTURE' not in installed
            with owner_scope(owner):
                assert 'ISOLATION_FIXTURE' not in current_secret_scope()
            async with async_owner_scope(owner):
                assert 'ISOLATION_FIXTURE' not in current_secret_scope()


@pytest.mark.parametrize('failure', ['config', 'allowlist'])
def test_hook_revoke_retries_after_transient_failure(tmp_path, monkeypatch, failure):
    import json
    from types import SimpleNamespace
    from agent import shell_hooks
    from agent.shell_hooks import registry
    from gateway import run
    from gateway.session_policy import refresh_profile_hooks
    from hermes_cli.plugins import get_plugin_manager
    from tests.gateway.test_shell_hook_resync import _cfg, _wired

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_ACCEPT_HOOKS', raising=False)
    monkeypatch.setattr(get_plugin_manager(), '_hooks', {})
    policy = SimpleNamespace(ignore_user_config=False)
    config = tmp_path / 'config.yaml'
    config.write_text(json.dumps(_cfg('fixture')))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: json.loads(config.read_text()))
    shell_hooks.reset_for_tests()
    try:
        shell_hooks.record_approval('pre_tool_call', 'fixture')
        refresh_profile_hooks(policy)
        assert _wired()
        shell_hooks.revoke('fixture')
        with monkeypatch.context() as patch:
            if failure == 'config':
                patch.setattr(run, '_load_gateway_config', dict)
            else:
                # Only the sync's read fails. A separate probe can succeed.
                read = registry._read_allowlist
                failures = [True]

                def transient():
                    if failures:
                        failures.pop()
                        return {'approvals': []}, False
                    return read()

                patch.setattr(registry, '_read_allowlist', transient)
            refresh_profile_hooks(policy)
            assert _wired()  # an unreadable input must not disarm a guard
        refresh_profile_hooks(policy)  # same file stamps, now readable
        assert not _wired()
    finally:
        shell_hooks.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['attach', 'info', 'transcript'])
@pytest.mark.parametrize('poll', [False, True])
async def test_stale_resume_undoes_only_new_joins(tmp_path, monkeypatch, phase, poll):
    from gateway import session_controls
    authority = await _authority(tmp_path, monkeypatch, None)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    live = authority.sessions['s']
    target, name = {'attach': (authority, 'attach'), 'info': (connection, '_resume_local_info'),
                    'transcript': (session_controls, '_resume_transcript')}[phase]
    original = getattr(target, name)

    async def rotate(*args, **kwargs):
        result = await original(*args, **kwargs)
        assert live.event_stream.fanout.contains(connection.transport)
        authority.fence_route(live.route)
        return result

    try:
        request = {'method': 'session.resume', 'params': {'session_id': 's', 'omit_info': True}}
        if poll:
            assert 'result' in await connection.dispatch(request)
        before = connection.subscriptions.copy(), live.subscribers.copy()
        monkeypatch.setattr(target, name, rotate)
        assert (await connection.dispatch(request))['error']['message'] == 'stale_generation'
        assert (connection.subscriptions, live.subscribers) == before
        assert live.event_stream.fanout.contains(connection.transport) == poll
    finally:
        await connection.close()
        close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_stop_waits_for_admission_past_gate_before_listing(tmp_path, monkeypatch):
    authority, _, _, admit, route = await _held_owner(tmp_path, monkeypatch)
    runner = authority.runner
    passed, release = threading.Event(), threading.Event()
    waiting = asyncio.Event()
    gate = authority.gate_refusal

    def hold_after_gate(*args, **kwargs):
        refusal = gate(*args, **kwargs)
        passed.set()
        assert release.wait(10)
        return refusal

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    monkeypatch.setattr(authority, 'gate_refusal', hold_after_gate)
    authority._ordered_writes = ObservedLock()
    write = admit(X, 'crossing', ingress=True)
    tasks = [write]
    try:
        assert await asyncio.to_thread(passed.wait, 5)
        stop = asyncio.create_task(runner._hm_stop_owner_turn(route(X)))
        blocked = asyncio.create_task(waiting.wait())
        tasks.extend([stop, blocked])
        done, _ = await asyncio.wait([stop, blocked], timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert blocked in done and stop not in done
        release.set()
        await stop
        await write
        sid, = authority.sessions
        row, = authority.persistence.admissions.list(session_id=sid, pending_only=False)
        assert (row.request_id, row.status) == ('crossing', 'terminal')
    finally:
        release.set()
        for task in tasks[2:]:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
@pytest.mark.usefixtures('authority_cwd_in_tmp')
@pytest.mark.parametrize('selector', ['id', 'child', 'title', 'latest', 'legacy'])
async def test_resume_resolution_and_history_read_off_loop(tmp_path, monkeypatch, selector):
    from persistence.sqlite._holder import StoreHolder
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tests.gateway.test_local_resume_compression_child import _compressed
    from tests.gateway.test_resume_latest_local_cli import _owner

    if selector == 'legacy':
        from tests.gateway.test_legacy_stale_cwd_adoption import _authority as legacy, _connection
        store, authority = await legacy(tmp_path, monkeypatch)
        owner = _connection(authority)
        sid = 'bot-chat'
        seed_messages(authority.persistence, sid, {'role': 'user', 'content': 'hello'})
        params = {'session_id': sid}
    elif selector == 'child':
        compressed = await _compressed(tmp_path, monkeypatch)
        authority, sid = compressed.warm, compressed.owner
        store = authority.runner.session_store
        owner = AuthorityConnection(authority, object(), {
            'provider': 'local', 'user_id': 'owner', 'profile_id': 'fixture', 'instance_id': authority.instance_id,
            'capabilities': ['session:create', 'session:read', 'session:control']})
        params = {'session_id': 'child-1'}
    else:
        store, authority, owner = _owner(tmp_path / 'home', monkeypatch)
        created = await owner.dispatch({'method': 'session.create', 'params': dict(
            request_id='worker', source='cli', cwd=str(tmp_path), toolsets=[], model='m')})
        sid = created['result']['session_id']
        seed_session(authority.persistence, sid, 'cli')
        live = authority.sessions[sid]
        store._record_gateway_session_peer(sid, live.route, live.source)
        authority.persistence.sessions.set_title(sid, 'example')
        seed_messages(authority.persistence, sid, {'role': 'user', 'content': 'hello'})
        params = {'id': {'session_id': sid}, 'title': {'title': 'example'}, 'latest': {'latest': 'cli'}}[selector]
    loop_thread = threading.get_ident()
    reads = []
    original = StoreHolder._read_ctx

    def record(*args, **kwargs):
        reads.append(threading.get_ident())
        return original(*args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(StoreHolder, '_read_ctx', record)
            reply = await owner.dispatch({'method': 'session.resume', 'params': dict(params, omit_info=True)})
        assert 'result' in reply, reply
        assert reply['result']['session_id'] == sid and reply['result']['messages']
        assert reads and loop_thread not in reads
    finally:
        await owner.close()
        store.close_all_db_handles()
        close_stores_under(tmp_path)
