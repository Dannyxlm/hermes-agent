"""Status does not launch a diff when porcelain proves no tracked paths changed."""
import pytest

from hermes_cli import web_git
from tests.hermes_cli.test_web_server_git import _git

pytest_plugins = ["tests.hermes_cli.test_web_server_git"]


@pytest.mark.parametrize('untracked', [False, True])
def test_status_skips_numstat_without_tracked_changes(repo, monkeypatch, untracked):
    _git(repo, 'checkout', '--', 'a.txt')
    if not untracked:
        (repo / 'new.py').unlink()

    def forbidden(*args):
        raise AssertionError('status launched an unnecessary tracked diff')

    monkeypatch.setattr(web_git, '_numstat', forbidden)
    result = web_git.repo_status(str(repo))
    assert result['changed'] == int(untracked)
    assert result['added'] == (2 if untracked else 0)
    assert result['removed'] == 0


def test_status_still_counts_tracked_and_untracked_changes(repo):
    result = web_git.repo_status(str(repo))
    assert (result['changed'], result['added'], result['removed']) == (2, 3, 0)
    _git(repo, 'add', 'a.txt')
    staged = web_git.repo_status(str(repo))
    assert (staged['staged'], staged['added']) == (1, 3)


def test_status_resolves_trunk_with_bounded_git_reads_and_no_cache(repo, monkeypatch):
    _git(repo, 'branch', '-m', 'topic')
    calls = []
    run = web_git._run

    def counted(*args, **kwargs):
        calls.append(1)
        return run(*args, **kwargs)

    monkeypatch.setattr(web_git, '_run', counted)

    def check(trunk, budget):
        calls.clear()
        result = web_git.repo_status(str(repo))
        assert result['defaultBranch'] == trunk
        assert (result['changed'], result['added'], result['removed']) == (2, 3, 0)
        # Status + tracked numstat, then at most one origin and one fallback read.
        assert len(calls) <= budget

    check(None, 4)
    _git(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    check('main', 4)
    _git(repo, 'branch', 'master')
    check('master', 4)
    _git(repo, 'branch', '-m', 'main')
    check('main', 3)
    _git(repo, 'update-ref', 'refs/remotes/origin/release/edge', 'HEAD')
    _git(repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/release/edge')
    check('release/edge', 3)


def test_status_does_not_advertise_an_unborn_main_as_an_existing_trunk(tmp_path):
    _git(tmp_path, 'init', '-q', '-b', 'main')
    status = web_git.repo_status(str(tmp_path))
    assert status['branch'] == 'main'
    assert status['defaultBranch'] is None


@pytest.mark.parametrize(('code', 'warning'), [(0, 'partial result'), (1, '')])
def test_trunk_fallback_retries_individually_on_incomplete_listing(repo, monkeypatch, code, warning):
    _git(repo, 'branch', '-m', 'topic')
    _git(repo, 'branch', 'master')
    run = web_git._git

    def partial(path, args, **kwargs):
        if args[0] == 'for-each-ref':
            return code, 'refs/remotes/origin/main\n', warning
        return run(path, args, **kwargs)

    monkeypatch.setattr(web_git, '_git', partial)
    assert web_git.repo_status(str(repo))['defaultBranch'] == 'master'


@pytest.mark.parametrize('ref', ['refs/heads/Main', 'refs/heads/main/topic', 'refs/tags/refs/heads/main'])
def test_status_unusual_refs_agree_with_the_hosts_exact_git_lookup(repo, ref):
    _git(repo, 'branch', '-m', 'topic')
    _git(repo, 'update-ref', ref, 'HEAD')
    expected = 'main' if web_git._ref_exists(str(repo), 'refs/heads/main') else None
    assert web_git.repo_status(str(repo))['defaultBranch'] == expected


@pytest.mark.parametrize('linked_worktree', [False, True])
def test_route_reads_mutations_immediately_after_completed_flight(repo, monkeypatch, linked_worktree):
    import asyncio
    from hermes_cli.web_routers import git as router
    monkeypatch.setattr(router, '_GIT_STATUS_CACHE_TTL_S', 0.0)
    router.invalidate_git_status_cache(all_roots=True)
    if linked_worktree:
        target = repo.parent / 'linked'
        _git(repo, 'worktree', 'add', '-b', 'linked-status', str(target))
        repo = target
    else:
        _git(repo, 'checkout', '--', 'a.txt')
        (repo / 'new.py').unlink()
    calls = []
    original = web_git.repo_status
    def counted(path):
        calls.append(path)
        return original(path)
    monkeypatch.setattr(web_git, 'repo_status', counted)
    async def probe():
        first = await router.git_status_route(str(repo))
        assert first['changed'] == 0
        first['changed'] = -1
        (repo / 'a.txt').write_text('one\ntwo\nthree\n')
        (repo / 'new.py').write_text('print(1)\nprint(2)\n')
        changed = await router.git_status_route(str(repo))
        assert (changed['changed'], changed['unstaged'], changed['untracked']) == (2, 2, 1)
        assert len(calls) == 2
        web_git.review_revert(str(repo), 'new.py')
        assert (await router.git_status_route(str(repo)))['untracked'] == 0
        assert len(calls) == 3
    asyncio.run(probe())


@pytest.mark.asyncio
async def test_route_coalesces_status_and_a_cancelled_waiter_does_not_cancel_probe(repo, monkeypatch):
    import asyncio
    import threading
    from hermes_cli.web_routers import git as router
    from tests.waiting import async_wait_until
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = web_git.repo_status
    def blocked(path):
        calls.append(path)
        entered.set()
        assert release.wait(10)
        return original(path)
    monkeypatch.setattr(web_git, 'repo_status', blocked)
    first = asyncio.create_task(router.git_status_route(str(repo)))
    same_tick = asyncio.create_task(router.git_status_route(str(repo)))
    await async_wait_until(entered.is_set, timeout=5)
    # Arrivals while the probe is already reading share one later probe, never one each.
    late = [asyncio.create_task(router.git_status_route(str(repo))) for _ in range(3)]
    await asyncio.sleep(0)
    first.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await first
    finally:
        release.set()
    assert (await same_tick)['changed'] == 2
    # A cancelled waiter did not cancel the probe its neighbour shares.
    assert [(await task)['changed'] for task in late] == [2, 2, 2]
    assert len(calls) == 2
    assert router._git_status_flights == {}


@pytest.mark.asyncio
async def test_route_never_answers_from_a_probe_that_read_before_the_caller_arrived(repo, monkeypatch):
    import asyncio
    import threading
    from hermes_cli.web_routers import git as router
    from tests.waiting import async_wait_until
    _git(repo, 'checkout', '--', 'a.txt')
    (repo / 'new.py').unlink()
    read, release = threading.Event(), threading.Event()
    original = web_git.repo_status
    def read_then_hold(path):
        result = original(path)
        if not read.is_set():
            read.set()
            assert release.wait(10)
        return result
    monkeypatch.setattr(web_git, 'repo_status', read_then_hold)
    early = asyncio.create_task(router.git_status_route(str(repo)))
    await async_wait_until(read.is_set, timeout=5)
    (repo / 'a.txt').write_text('one\ntwo\nthree\n')
    (repo / 'new.py').write_text('print(1)\n')
    late = asyncio.create_task(router.git_status_route(str(repo)))
    await asyncio.sleep(0)
    release.set()
    assert (await early)['changed'] == 0
    assert (await late)['changed'] == 2, "the caller's own edit is in its answer"
    assert router._git_status_flights == {}


def test_route_malformed_git_file_keeps_null_non_repo_response(tmp_path):
    import asyncio
    from hermes_cli.web_routers import git as router
    (tmp_path / '.git').write_bytes(b'gitdir: \xff\xfe')
    assert asyncio.run(router.git_status_route(str(tmp_path))) is None


@pytest.mark.asyncio
async def test_abandoned_failed_flight_is_observed_and_next_request_retries(repo, monkeypatch):
    import asyncio
    import gc
    from hermes_cli.web_routers import git as router
    entered, release, failed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    errors, calls = [], []
    async def probe(*args):
        calls.append(args)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            failed.set()
            raise RuntimeError('fixture git failure')
        return {'changed': 2}
    monkeypatch.setattr(router, '_git_op', probe)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    try:
        waiter = asyncio.create_task(router.git_status_route(str(repo)))
        await asyncio.wait_for(entered.wait(), timeout=5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        del waiter
        release.set()
        await asyncio.wait_for(failed.wait(), timeout=5)
        await asyncio.sleep(0)  # Let completion callbacks consume the now-unobserved exception.
        gc.collect()
        # Python 3.14 shield deliberately logs a late exception even when it was retrieved.
        assert all(error['message'] == 'RuntimeError exception in shielded future' for error in errors)
        assert (await router.git_status_route(str(repo)))['changed'] == 2
        assert len(calls) == 2
    finally:
        release.set()
        loop.set_exception_handler(previous)


@pytest.mark.asyncio
async def test_queued_git_status_shares_a_worker_until_it_starts_reading(tmp_path, monkeypatch):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from hermes_cli.web_routers import git as router

    loop = asyncio.get_running_loop()
    release, scheduled = threading.Event(), asyncio.Event()
    submit = loop.run_in_executor
    calls = []
    marker = tmp_path / 'marker'
    marker.write_text('before')
    (tmp_path / 'dir').mkdir()

    def read(path):
        calls.append(path)
        return {'files': [marker.read_text()]}

    monkeypatch.setattr(web_git, 'repo_status', read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(release.wait, 10)

        def queued(executor, function, *args):
            future = submit(pool, function, *args)
            scheduled.set()
            return future

        monkeypatch.setattr(loop, 'run_in_executor', queued)
        first = asyncio.create_task(router.git_status_route(str(tmp_path)))
        try:
            await asyncio.wait_for(scheduled.wait(), timeout=5)
            marker.write_text('after')
            second = asyncio.create_task(router.git_status_route(str(tmp_path / 'dir' / '..')))
            await asyncio.sleep(0)
        finally:
            release.set()
        a, b = await asyncio.gather(first, second)
    assert a == b == {'files': ['after']}
    a['files'].clear()
    assert b['files'] == ['after']
    assert len(calls) == 1
    assert router._git_status_flights == {}


@pytest.mark.asyncio
async def test_later_git_status_still_runs_after_a_started_probe_fails(tmp_path, monkeypatch):
    import asyncio
    import threading
    from fastapi import HTTPException
    from hermes_cli.web_routers import git as router

    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    calls = []

    def read(path):
        calls.append(path)
        if len(calls) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            raise RuntimeError('fixture read failed')
        return {'changed': 1}

    monkeypatch.setattr(web_git, 'repo_status', read)
    first = asyncio.create_task(router.git_status_route(str(tmp_path)))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(router.git_status_route(str(tmp_path)))
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(HTTPException) as failure:
        await first
    assert failure.value.status_code == 400
    assert await second == {'changed': 1}
    assert len(calls) == 2
    assert router._git_status_flights == {}
