"""Owner-lifetime hints with real isolated admissions and durable wake state.

Only notice transport is the existing deterministic owner double; no provider runs.
"""
import contextlib
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import thread_wake as wake
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_contract import SessionRef
from gateway.session_settlement_recovery import commit_and_publish
from persistence.sqlite.authority._admission_store import admit_session_input, claim_session_input
from tests.fixtures.thread_waits import ThreadLedger
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from tests.tools.test_thread_tool import DANNY, _db, call, thread
from tests.tools.test_thread_tool import owner as owner  # noqa: PLC0414 -- pytest fixture re-export
from tools import thread_state as ts

pytest_plugins = ['tests.tools.test_thread_tool']


@pytest.fixture(autouse=True)
def isolated_hints(monkeypatch):
    monkeypatch.setattr(wake, '_changed', threading.Event())
    monkeypatch.setattr(wake, '_targets', {}, raising=False)
    monkeypatch.setattr(wake, '_full_hint', False, raising=False)


@pytest.fixture
def settlement(home):
    with _db(home) as db:
        thread(db, 'child')
        epoch = begin_runtime_epoch(db, instance_id='hint-fixture')
        runner = SimpleNamespace(_draining=False)
        authority = SessionAuthority(runner, profile_id=str(home), instance_id='hint-fixture', persistence=storage_handle(home), epoch=epoch)
        authority.db = db  # raw SQL access for the fixture, not an authority dependency
        for sid in ('parent', 'child'):
            authority.sessions[sid] = LiveSession(
                SessionSource(platform=Platform.TELEGRAM, chat_id=sid, user_id=DANNY), sid)
        yield authority


def claimed(authority, sid):
    admit_session_input(authority.db, epoch=authority.epoch, principal_id=DANNY,
                        session_id=sid, request_id='thread-' + sid, payload={'text': 'work'})
    row = claim_session_input(authority.db, epoch=authority.epoch, session_id=sid)
    assert isinstance(row, dict)
    return row


def complete(authority, row):
    sid = row['target_session_id']
    commit_and_publish(authority, authority.sessions[sid], SessionRef(authority.profile_id, sid),
                       row, 'exact child answer', 'completed',
                       {'result': {'final_response': 'exact child answer', 'completed': True}}, {})


@contextlib.contextmanager
def running(home, monkeypatch, interval: float = 60):
    sweeper = wake.Sweeper(lambda: [home])
    passed = threading.Event()
    passes = []
    depth = 0

    def observe(fn):
        def observed(*args, **kwargs):
            nonlocal depth
            depth += 1
            try:
                return fn(*args, **kwargs)
            finally:
                depth -= 1
                if not depth:
                    passes.append(time.monotonic())
                    passed.set()
        return observed

    for name in ('sweep', 'targeted'):
        if hasattr(sweeper, name):
            monkeypatch.setattr(sweeper, name, observe(getattr(sweeper, name)))
    stop = threading.Event()
    worker = threading.Thread(target=sweeper.run, args=(stop, interval), daemon=True)
    worker.start()
    try:
        yield sweeper, passed, passes
    finally:
        stop.set()
        if hasattr(wake, 'hint'):
            wake.hint()
        worker.join(timeout=2)
        # The baseline cannot wake its long periodic wait; daemon exits with the fixture process.
        if hasattr(wake, 'hint'):
            assert not worker.is_alive()


def test_committed_completion_wakes_existing_worker_once(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    owner.update_outcome = None
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3), 'durable child completion waited for the periodic sweep'
        assert len(owner.submits()) == 1
        assert 'exact child answer' in owner.submits()[0]['text']
        assert not ts.delivered(home, row['admission_id'], 'done')
        passed.clear()
        for _ in range(100):
            wake.hint()
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        assert not ts.delivered(home, row['admission_id'], 'done')


@pytest.mark.parametrize('idle_path', ['resident', 'worker'])
def test_busy_lead_waits_then_owner_idle_prompts_delivery(home, owner, settlement, monkeypatch, idle_path):
    child, lead = claimed(settlement, 'child'), claimed(settlement, 'parent')
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, child)
        assert passed.wait(3)
        assert owner.submits() == []
        assert not ts.delivered(home, child['admission_id'], 'done')
        passed.clear()
        if idle_path == 'resident':
            complete(settlement, lead)
            settlement._publish_pending(SessionRef(str(home), 'parent'))
        else:
            # Worker RPC commits before wake_after_worker; exercise that exact idle callback.
            from gateway.session_results import retain_result
            retain_result(settlement.persistence, epoch=settlement.epoch, row=lead,
                          result={'result': {'final_response': 'idle'}})
            monkeypatch.setattr(settlement, '_schedule', lambda ref: None)
            settlement.wake_after_worker('parent')
        assert passed.wait(3), 'owner idle transition waited for the periodic sweep'
        assert len(owner.submits()) == 1


def test_disabled_hint_recovers_periodically_and_restart_keeps_pending(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    owner.update_outcome = None
    monkeypatch.setattr(wake, 'hint', lambda *args, **kwargs: None)
    from tests.waiting import wait_until
    with running(home, monkeypatch, interval=0.05):
        complete(settlement, row)
        # A periodic pass may have finished before the commit. Wait for the actual notice.
        wait_until(owner.submits, timeout=3, what="periodic thread update")
        assert len(owner.submits()) == 1
        assert not ts.delivered(home, row['admission_id'], 'done')
    from tests.tools.test_thread_tool import settle
    notice = settlement.db._read_one(
        "SELECT admission_id FROM session_admissions WHERE request_id LIKE 'thread_update:%'")
    assert notice is not None
    settle(settlement.db, notice['admission_id'], 'completed')
    with running(home, monkeypatch, interval=0.05) as (_, passed, _):
        assert passed.wait(3)
        assert ts.delivered(home, row['admission_id'], 'done')
        assert len(owner.submits()) == 1


def test_explicit_exact_read_while_busy_suppresses_later_hint(home, owner, settlement, monkeypatch):
    child, lead = claimed(settlement, 'child'), claimed(settlement, 'parent')
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, child)
        assert passed.wait(3)
        result = call(action='read', thread_id='child', admission_id=child['admission_id'])
        assert result['result']['final_response'] == 'exact child answer'
        assert ts.delivered(home, child['admission_id'], 'done')
        passed.clear()
        complete(settlement, lead)
        assert passed.wait(3)
        assert owner.submits() == []


def test_hint_storm_is_coalesced_and_backoff_is_preserved(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    owner.refuse_submit = True
    with running(home, monkeypatch) as (sweeper, passed, passes):
        complete(settlement, row)
        assert passed.wait(3)
        retry = dict(sweeper._retry)
        assert len(owner.submits()) == 1
        passed.clear()
        for _ in range(1000):
            wake.hint()
        assert passed.wait(3)
        assert sweeper._retry == retry
        assert len(owner.submits()) == 1
        assert passes[1] - passes[0] >= wake.HINT_MIN_INTERVAL_S


def test_hint_never_scans_unserved_profiles(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    sweeper = wake.Sweeper(list)
    stop, passed = threading.Event(), threading.Event()
    original = sweeper.sweep

    def observed(*args, **kwargs):
        original(*args, **kwargs)
        passed.set()

    def targeted(*args, **kwargs):
        original_targeted(*args, **kwargs)
        passed.set()

    monkeypatch.setattr(sweeper, 'sweep', observed)
    if hasattr(sweeper, 'targeted'):
        original_targeted = sweeper.targeted
        monkeypatch.setattr(sweeper, 'targeted', targeted)
    worker = threading.Thread(target=sweeper.run, args=(stop, 60), daemon=True)
    worker.start()
    try:
        complete(settlement, row)
        assert passed.wait(3)
        assert owner.submits() == []
    finally:
        stop.set()
        if hasattr(wake, 'hint'):
            wake.hint()
        worker.join(timeout=2)


def test_stale_epoch_cannot_commit_or_signal_completion(home, owner, settlement, monkeypatch):
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    row = claimed(settlement, 'child')
    begin_runtime_epoch(settlement.db, instance_id='replacement')
    signals = []
    monkeypatch.setattr(wake, 'hint', lambda *args, **kwargs: signals.append(True))
    with pytest.raises(RuntimeStoreError):
        complete(settlement, row)
    assert signals == []
    assert owner.submits() == []


def test_shutdown_wakes_and_joins_the_owner_lifetime_worker(home, monkeypatch):
    from gateway import run
    monkeypatch.setattr(run, '_handoff_watch_scopes', lambda runner: [])
    workers = []
    original = wake.start

    def start(*args):
        worker = original(*args)
        workers.append(worker)
        return worker

    monkeypatch.setattr(wake, 'start', start)
    finish = wake.start_for(SimpleNamespace())
    finish()
    assert len(workers) == 1
    assert not workers[0].is_alive()
    finish()  # repeated lifecycle cleanup is harmless


def test_unknown_lead_remains_a_barrier_despite_hints(home, owner, settlement, monkeypatch):
    from gateway.session_settlement_recovery import _mark_unknown
    child, lead = claimed(settlement, 'child'), claimed(settlement, 'parent')
    assert _mark_unknown(settlement, lead) == 'unknown'
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, child)
        assert passed.wait(3)
        assert owner.submits() == []
        assert not ts.delivered(home, child['admission_id'], 'done')


@pytest.mark.platforms('linux')
def test_managed_worker_result_uses_the_same_committed_completion_hint(home, owner, settlement, monkeypatch):
    import asyncio
    import subprocess
    import sys
    from gateway import session_managed_worker as managed
    from gateway.session_policy import build_policy
    from tests.gateway.test_managed_worker_finished_exit import CHILD

    processes = []

    class Child(subprocess.Popen):
        def __init__(self, args, **kwargs):
            super().__init__([sys.executable, '-c', CHILD, 'nonzero'], **kwargs)
            processes.append(self)

    monkeypatch.setattr(managed.subprocess, 'Popen', Child)
    settlement.runner._cached_agent_for = lambda route: None
    settlement.runner._adapter_for_source = lambda source: None
    row = claimed(settlement, 'child')
    ref = SessionRef(str(home), 'child')
    live = settlement.sessions['child']
    settlement._stamp_claim(ref, live, row)
    policy = build_policy({'cwd': str(home), 'model': 'm'}, {}, profile_terminal=False)

    async def execute():
        async with asyncio.timeout(40):
            return await managed.execute_managed(settlement, ref, row, policy)

    response = asyncio.run(execute())
    assert response == 'FINISHED_ANSWER'
    assert all(process.poll() is not None for process in processes)
    stored = settlement.db._read_one('SELECT status FROM session_admissions WHERE admission_id=?',
                                     (row['admission_id'],))
    assert stored is not None and stored['status'] == 'started'
    with running(home, monkeypatch) as (_, passed, _):
        commit_and_publish(settlement, live, ref, row, response, 'completed',
                           settlement.pending_results[row['admission_id']], {})
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        assert 'FINISHED_ANSWER' in owner.submits()[0]['text']


def idle_leads(authority, count=10, prefix='idle'):
    ids = [f'{prefix}-{i:02}' for i in range(count)]
    for sid in ids:
        authority.db.create_session(sid, 'tui')
        thread(authority.db, sid + '-child', launcher=sid)
    return ids


def test_periodic_discovery_opens_each_store_once_and_isolates_same_named_leads(home, monkeypatch):
    """Two served profiles, same lead IDs, and a third store holding their children."""
    from collections import Counter
    from hermes_cli.sqlite_safe_read import has_live_connection

    homes = {'default': home, 'iris': home / 'profiles' / 'iris', 'child': home / 'profiles' / 'child'}
    homes['child'].mkdir()
    monkeypatch.setattr(ts, 'homes', lambda: homes)
    with _db(homes['child']) as db:
        for profile in ('default', 'iris'):
            with _db(homes[profile]) as parent:
                for lead in ('shared', profile):
                    parent.create_session(lead, 'tui', user_id=DANNY)
                    sid = f'{profile}-{lead}'
                    db.create_session(sid, 'tui', user_id=DANNY)
                    db.record_launch(launch_id=f'thread:{sid}', kind='lane', launcher_profile=profile,
                                     launcher_session_id=lead, child_profile='child')
                    db.bind_launch(f'thread:{sid}', child_session_id=sid)

    opens, discoveries, visited = Counter(), Counter(), []
    original, deliver = ts.reader, wake.deliver

    @contextlib.contextmanager
    def observe(path):
        def statement(sql):
            if 'WITH RECURSIVE' in sql.upper() and 'work_launches' in sql:
                discoveries[path] += 1

        with original(path) as conn:
            opens[path] += 1
            conn.set_trace_callback(statement)
            yield conn
            assert not conn.in_transaction

    def visit(path, profile, lead, **kwargs):
        visited.append((path, profile, lead))
        return deliver(path, profile, lead, **kwargs)

    monkeypatch.setattr(ts, 'reader', observe)
    monkeypatch.setattr(wake, 'deliver', visit)
    sweeper = wake.Sweeper(lambda: [home, homes['iris']])
    assert sweeper.sweep() == 0 and not sweeper._retry
    assert visited == [(homes[profile], profile, lead) for profile in ('default', 'iris')
                       for lead in (profile, 'shared')]
    assert opens == Counter(homes.values())
    assert discoveries == Counter(homes.values())
    assert all(not has_live_connection(path / 'state.db') for path in homes.values())


def test_running_sibling_title_survives_same_id_in_another_profile(home, owner):
    from tests.tools.test_thread_tool import admit

    with _db(home) as db:
        thread(db, 'same')
        admit(db, 'same', 'finished', 'terminal', 'completed', reply='finished here')
    with _db(home / 'profiles' / 'iris') as db:
        db.create_session('same', 'tui', user_id=DANNY)
        db.record_launch(launch_id='thread:peer', kind='lane', launcher_profile='default',
                         launcher_session_id='parent', child_profile='iris', title='Iris sibling')
        db.bind_launch('thread:peer', child_session_id='same')
        admit(db, 'same', 'busy', 'started')
    assert wake.Sweeper(lambda: [home]).sweep() == 1
    (update,) = owner.submits()
    assert 'finished here' in update['text'] and 'Still working: Iris sibling.' in update['text']


def _item(name, final, **extra):
    return {"thread_id": name, "profile": "default", "title": name, "status": "done", "final_response": final, **extra}


def _quotes(text):
    return text.split("```")[1::2]


def test_an_update_shares_its_room_fairly():
    text = wake.render([_item(str(n), str(n) * 9_000) for n in range(6)], [], "default")
    assert [len(quote.strip()) for quote in _quotes(text)] == [4_000] * 6
    assert text.count("(5000 more characters: thread action=read)") == 6

    # What the short ones leave goes to the long ones, up to what one thread may take.
    text = wake.render([_item("a", "short"), _item("b", "b" * 9_000), _item("c", "c" * 8_000)], [], "default")
    assert [len(quote.strip()) for quote in _quotes(text)] == [5, 8_000, 8_000]
    assert text.count("more characters") == 1


def test_earlier_replies_take_only_the_room_final_messages_leave():
    text = wake.render([_item("a", "already reported", earlier=["the full report", "started"],
                              notes=["`just build` was stopped."])], [], "default")
    assert [quote.strip() for quote in _quotes(text)] == ["already reported", "the full report", "started"]
    assert text.index("Note: `just build` was stopped.") < text.index("already reported")

    text = wake.render([_item("a", "a" * 7_900, earlier=["e" * 900])], [], "default")
    assert len(_quotes(text)) == 1  # a hundred characters of it would say nothing
    text = wake.render([_item(str(n), str(n) * 8_000) for n in range(3)] + [_item("d", "d", earlier=["e" * 500])], [], "default")
    assert sum(len(quote.strip()) for quote in _quotes(text)) <= 24_000 and "eee" not in text


def test_a_message_cannot_close_its_own_fence():
    text = wake.render([_item("a", "one ``` two", earlier=["three ``` four"])], [], "default")
    assert text.count("```") == 4


def test_a_waiting_thread_is_listed_with_what_it_waits_on(home, owner):
    from tests.tools.test_thread_tool import admit

    with _db(home) as db:
        thread(db, "finished")
        admit(db, "finished", "result", "terminal", "completed", reply="finished here")
        thread(db, "both")
    iris = home / "profiles" / "iris"
    with _db(iris) as db:
        db.create_session("far", "tui", user_id=DANNY)
        db.record_launch(launch_id="thread:far", kind="teammate", launcher_profile="default",
                         launcher_session_id="parent", child_profile="iris", title="rebuild")
        db.bind_launch("thread:far", child_session_id="far")
    ledgers = []
    for path, sid in ((home, "both"), (iris, "far")):
        store = storage_handle(path)
        ledgers.append(ThreadLedger(store, sid, epoch=store.runtime.begin_epoch(instance_id="owner")))
        ledgers[-1].waiting_brief("one", sid + "-build")
    ledgers[0].brief("two")
    ledgers[0].settle(ledgers[0].claim(), reply="the second answer")

    assert wake.deliver(home, "default", "parent")
    (update,) = owner.submits()
    # A thread whose newer answer is in this very update still says that it waits.
    assert "finished here" in update["text"] and "the second answer" in update["text"]
    assert ("Still working: both (waiting on 1 background process: just build, 0m), "
            "Iris \u00b7 rebuild (waiting on 1 background process: just build, 0m).") in update["text"]


def test_missing_child_profile_never_borrows_the_launchers_same_named_chat(home, monkeypatch):
    from tests.tools.test_thread_tool import admit

    with _db(home) as db:
        thread(db, 'child')
        admit(db, 'child', 'local-result', 'terminal', 'completed', reply='local result')
    monkeypatch.setattr(ts, 'homes', lambda: {'default': home})
    stale = [{'child_profile': 'retired', 'child_session_id': 'child'}]
    assert ts.wake_state(home, 'default', ['parent'], launch_rows=stale) == ([], 0)


def test_periodic_pass_skips_removed_lead_home_instead_of_assuming_default(home, monkeypatch):
    from tests.tools.test_thread_tool import admit

    retired = home / 'profiles' / 'retired'
    retired.mkdir()
    with _db(retired) as db:
        db.create_session('parent', 'tui', user_id=DANNY)
    with _db(home) as db:
        thread(db, 'child')
        admit(db, 'child', 'local-result', 'terminal', 'completed', reply='default only')
    attempts = []
    monkeypatch.setattr(ts, 'homes', lambda: {'default': home})
    monkeypatch.setattr(wake, '_submit', lambda *args: attempts.append(args[0]) or True)
    assert wake.Sweeper(lambda: [retired]).sweep() == 0
    assert attempts == []
    assert not ts._marker_dir(retired).exists()


@pytest.mark.parametrize('targeted', [False, True])
@pytest.mark.parametrize('change', ['lease', 'unserved'])
def test_lost_ownership_during_child_read_defers_claim(home, owner, monkeypatch, targeted, change):
    from tests.tools.test_thread_tool import admit

    with _db(home) as db:
        thread(db, 'child')
        admit(db, 'child', 'finished', 'terminal', 'completed', reply='ready')
    original = ts.wake_state
    served = [home]

    def race(*args, **kwargs):
        state = original(*args, **kwargs)
        if state[0]:
            monkeypatch.setattr(ts, 'wake_state', original)
            if change == 'unserved':
                served.clear()
            else:
                with _db(home) as writer:
                    writer._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                                      ('parent', 'new-turn', time.time(), time.time() + 60))
        return state

    monkeypatch.setattr(ts, 'wake_state', race)
    sweeper = wake.Sweeper(lambda: served)
    if targeted:
        wake.hint(str(home), 'child')
        assert sweeper.targeted() == 0
    else:
        assert sweeper.sweep() == 0
    assert not sweeper._retry and owner.submits() == []
    assert not list(ts._marker_dir(home).glob('*.claim'))
    if change == 'unserved':
        served.append(home)
    else:
        with _db(home) as db:
            db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
    assert sweeper.sweep() == 1
    assert sweeper.sweep() == 0
    assert len(owner.submits()) == 1 and ts.delivered(home, 'finished', 'done')


@pytest.mark.platforms('posix')
def test_replacing_profile_store_after_discovery_cannot_submit_old_results(home, owner, monkeypatch, tmp_path):
    """POSIX allows directory replacement while a reader still holds the old file."""
    from tests.tools.test_thread_tool import admit

    with _db(home) as db:
        thread(db, 'child')
        admit(db, 'child', 'finished', 'terminal', 'completed', reply='old result')
    spare = tmp_path / 'new'
    spare.mkdir()
    with _db(spare) as db:
        db.create_session('parent', 'tui', user_id=DANNY)
    deliver = wake.deliver
    invoked = []

    def replace(*args, **kwargs):
        home.rename(tmp_path / 'original')
        spare.rename(home)
        invoked.append(True)
        return deliver(*args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', replace)
    sweeper = wake.Sweeper(lambda: [home])
    assert sweeper.sweep() == 0 and invoked
    assert not sweeper._retry and owner.submits() == []
    assert not ts._marker_dir(home).exists()


@pytest.mark.platforms('posix')
@pytest.mark.parametrize('targeted', [False, True])
@pytest.mark.parametrize('after', ['launch', 'close'])
def test_replaced_store_never_pairs_old_launch_and_new_result(home, owner, monkeypatch, tmp_path, targeted, after):
    """A profile restore can keep every name and id while changing who launched the child."""
    from tests.tools.test_thread_tool import admit

    spare = tmp_path / 'new'
    spare.mkdir()
    with _db(home) as db:
        thread(db, 'child')
        admit(db, 'child', 'old', 'terminal', 'completed', reply='old answer')
    with _db(spare) as db:
        for sid in ('parent', 'other'):
            db.create_session(sid, 'tui', user_id=DANNY)
        thread(db, 'child', launcher='other')
        admit(db, 'child', 'new', 'terminal', 'completed', reply='new answer')
    monkeypatch.setattr(ts, 'homes', lambda: {'default': home})
    original, read = ts.wake_state, ts.reader
    closing = False

    def swap():
        home.rename(tmp_path / 'original')
        spare.rename(home)

    def race(*args, **kwargs):
        nonlocal closing
        monkeypatch.setattr(ts, 'wake_state', original)
        if after == 'launch':
            swap()
        state = original(*args, **kwargs)
        closing = after == 'close'
        return state

    @contextlib.contextmanager
    def reader(path):
        with read(path) as conn:
            yield conn
        if closing and spare.exists():
            swap()

    monkeypatch.setattr(ts, 'reader', reader)
    monkeypatch.setattr(ts, 'wake_state', race)
    sweeper = wake.Sweeper(lambda: [home])
    if targeted:
        wake.hint(str(home), 'parent')
        assert sweeper.targeted() == 0
    else:
        assert sweeper.sweep() == 0
    assert not spare.exists() and not sweeper._retry
    assert not owner.submits() and not ts._marker_dir(home).exists()
    assert sweeper.sweep() == 1
    (update,) = owner.submits()
    assert update['session_id'] == 'other' and 'new answer' in update['text']
    assert 'old answer' not in update['text']


def test_targeted_completion_skips_full_rescan(home, owner, settlement, monkeypatch):
    others = idle_leads(settlement)
    row = claimed(settlement, 'child')
    calls, scans = [], []
    original, discover = wake.deliver, wake.leads

    def observed(home, profile, lead, *args, **kwargs):
        calls.append(lead)
        return original(home, profile, lead, *args, **kwargs)

    def leads(*args, **kwargs):
        scans.append(True)
        return discover(*args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', observed)
    monkeypatch.setattr(wake, 'leads', leads)
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        assert not set(others).intersection(calls), calls
        assert calls.count('parent') == 1
        assert scans == []


def test_targeted_completion_interleaves_at_next_lead(home, owner, settlement, monkeypatch):
    others = idle_leads(settlement)
    row = claimed(settlement, 'child')
    entered, release, submitted = threading.Event(), threading.Event(), threading.Event()
    original, submit = wake.deliver, owner._submit
    calls = []

    def slow(home, profile, lead, *args, **kwargs):
        calls.append(lead)
        if lead == others[0]:
            entered.set()
            assert release.wait(3)
        elif lead in others:
            # Each unrelated lead costs time, but no busy-spin or provider call.
            threading.Event().wait(0.2)
        return original(home, profile, lead, *args, **kwargs)

    def observed(*args):
        receipt = submit(*args)
        submitted.set()
        return receipt

    monkeypatch.setattr(wake, 'deliver', slow)
    monkeypatch.setattr(owner, '_submit', observed)
    with running(home, monkeypatch) as (_, passed, _):
        wake.hint()
        assert entered.wait(3)
        try:
            complete(settlement, row)
        finally:
            release.set()
        # The boundary, rather than a tight clock bound, proves interleaving.
        assert submitted.wait(3)
        assert 'parent' in calls
        assert others[1] not in calls[:calls.index('parent')]
        assert passed.wait(5)
    assert calls.index('parent') < calls.index(others[1]), calls
    assert calls.count('parent') == 1
    assert len(owner.submits()) == 1


def test_targeted_completion_revisits_lead_seen_before_hint(home, owner, settlement, monkeypatch):
    others = idle_leads(settlement, prefix='zz')
    row = claimed(settlement, 'child')
    entered, release, submitted = threading.Event(), threading.Event(), threading.Event()
    original, submit = wake.deliver, owner._submit
    calls, at_submit = [], []

    def slow(home, profile, lead, *args, **kwargs):
        calls.append(lead)
        if lead == others[0]:
            entered.set()
            assert release.wait(3)
        if lead in others:
            threading.Event().wait(0.2)
        return original(home, profile, lead, *args, **kwargs)

    def observed(*args):
        receipt = submit(*args)
        at_submit.extend(calls)
        submitted.set()
        return receipt

    monkeypatch.setattr(wake, 'deliver', slow)
    monkeypatch.setattr(owner, '_submit', observed)
    with running(home, monkeypatch, interval=60) as (_, passed, _):
        wake.hint()
        assert entered.wait(3)
        assert calls.count('parent') == 1
        try:
            complete(settlement, row)
        finally:
            release.set()
        try:
            assert submitted.wait(3), 'hint was swallowed after the lead was already visited'
            assert others[1] not in at_submit, at_submit
        finally:
            assert passed.wait(5)
    assert calls.count('parent') == 2
    assert len(owner.submits()) == 1


def test_targeted_busy_lead_rechecks_external_lease_release(home, owner, settlement, monkeypatch):
    from tests.waiting import wait_until
    row = claimed(settlement, 'child')
    settlement.db._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                             ('parent', 'external-test', time.time(), time.time() + 60))
    scans = []
    original = wake.leads

    def observed(*args, **kwargs):
        scans.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(wake, 'leads', observed)
    with running(home, monkeypatch, interval=60) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3)
        assert owner.submits() == []
        scans.clear()
        # Another process releases the durable lease, without an authority hint.
        settlement.db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
        assert wait_until(lambda: len(owner.submits()) == 1, timeout=3)
        assert scans == []


def test_submitted_update_has_one_content_free_timing_line(home, owner, settlement, monkeypatch, caplog):
    caplog.set_level('INFO', logger='gateway.thread_wake')
    row = claimed(settlement, 'child')
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3)
        assert len(owner.submits()) == 1
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('thread update submitted:')]
    assert len(lines) == 1, lines
    fields = dict(field.split('=', 1) for field in lines[0].split()[3:])
    assert fields['trigger'] == 'hint'
    assert fields['admitted'] == 'yes'
    assert fields['results'] == '1'
    for name in ('hint_age_ms', 'queue_ms', 'reads_ms', 'attach_ms', 'resume_ms', 'submit_ms', 'total_ms'):
        assert float(fields[name]) >= 0
    assert 'exact child answer' not in lines[0]
    assert owner.submits()[0]['text'] not in lines[0]
    assert '[Thread update' not in lines[0]


def test_targeted_unserved_home_is_not_read(home, owner, settlement, monkeypatch):
    scans = []
    original = ts.reader
    unserved = home / 'profiles' / 'unserved'

    @contextlib.contextmanager
    def guarded(path):
        assert path.resolve() != unserved.resolve(), 'read an unserved target store'
        scans.append(path)
        with original(path) as conn:
            yield conn

    monkeypatch.setattr(ts, 'reader', guarded)
    with running(home, monkeypatch) as (_, passed, _):
        wake.hint(str(unserved), 'unserved-child')
        assert passed.wait(3)
        assert owner.submits() == []
        assert scans == []


def test_targeted_compressed_child_and_idle_lead_are_deduped(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    settlement.db.create_session('child-tip', 'tui')
    settlement.db._write_sql("UPDATE sessions SET end_reason='compression' WHERE id='child'")
    settlement.db._write_sql("UPDATE sessions SET parent_session_id='child' WHERE id='child-tip'")
    calls = []
    original = wake.deliver

    def observed(home, profile, lead, *args, **kwargs):
        calls.append(lead)
        return original(home, profile, lead, *args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', observed)
    complete(settlement, row)
    wake.hint(str(home / '..' / home.name), 'child-tip')
    wake.hint(str(home), 'parent')
    with running(home, monkeypatch) as (_, passed, _):
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        assert calls.count('parent') == 1
        assert sum(sid in {'child', 'child-tip'} for sid in calls) == 1


def test_targeted_overflow_falls_back_to_durable_full_pass(home, owner, settlement, monkeypatch):
    monkeypatch.setattr(wake, 'MAX_HINT_TARGETS', 2, raising=False)
    row = claimed(settlement, 'child')
    complete(settlement, row)
    wake.hint(str(home), 'extra-one')
    wake.hint(str(home), 'extra-two')
    scans = []
    original = wake.leads

    def observed(*args, **kwargs):
        scans.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(wake, 'leads', observed)
    with running(home, monkeypatch) as (_, passed, _):
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        assert scans == [True]


def test_targeted_passes_do_not_postpone_periodic_discovery(home, owner, settlement, monkeypatch):
    scanned = threading.Event()
    original = wake.leads

    def observed(*args, **kwargs):
        scanned.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(wake, 'leads', observed)
    with running(home, monkeypatch, interval=0.6) as (_, passed, _):
        for _ in range(6):
            passed.clear()
            wake.hint(str(home), 'child')
            assert passed.wait(3)
        assert scanned.is_set(), 'targeted traffic postponed the periodic full pass'


@pytest.mark.parametrize('expire', [False, True])
def test_targeted_busy_recheck_stops_after_ack_or_expiry(home, owner, settlement, monkeypatch, expire):
    child = claimed(settlement, 'child')
    claimed(settlement, 'parent')
    with running(home, monkeypatch) as (sweeper, passed, _):
        complete(settlement, child)
        assert passed.wait(3)
        assert len(sweeper._rechecks) == 1
        due, expiry, _ = next(iter(sweeper._rechecks.values()))
    if expire:
        sweeper.recheck(now=expiry)
    else:
        # The exact read acknowledges it; the externally hosted turn then goes idle.
        ts.mark_delivered(home, child['admission_id'], 'done')
        settlement.db._write_sql("UPDATE session_admissions SET status='terminal', outcome='completed' "
                                 "WHERE target_session_id='parent'")
        sweeper.recheck(now=due)
    assert sweeper._rechecks == {}
    assert owner.submits() == []


def test_targeted_unadmitted_receipt_waits_for_periodic_retry(home, owner, settlement, monkeypatch):
    row = claimed(settlement, 'child')
    monkeypatch.setattr(owner, '_submit', lambda db, params: {'status': 'refused'})
    with running(home, monkeypatch, interval=60) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3)
        assert len(owner.submits()) == 1
        threading.Event().wait(2.5)
        assert len(owner.submits()) == 1


@pytest.mark.parametrize('full', [False, True])
def test_due_recheck_runs_despite_failed_pass(home, owner, settlement, monkeypatch, full):
    row = claimed(settlement, 'child')
    settlement.db._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                             ('parent', 'external-test', time.time(), time.time() + 60))
    complete(settlement, row)
    sweeper = wake.Sweeper(lambda: [home])
    sweeper.targeted()
    key, (_, expiry, hinted) = next(iter(sweeper._rechecks.items()))
    sweeper._rechecks[key] = (0.0, expiry, hinted)
    settlement.db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
    stop = threading.Event()

    def failed(*args, **kwargs):
        stop.set()  # One iteration, even when the failed pass skips its due recheck.
        raise RuntimeError('discovery failed')

    monkeypatch.setattr(sweeper, 'sweep' if full else 'targeted', failed)
    if full:
        wake.hint()
    sweeper.run(stop, interval=60)
    assert len(owner.submits()) == 1
    assert sweeper._rechecks == {}


def test_targeted_queue_timing_starts_at_its_own_pass(home, owner, settlement, caplog):
    caplog.set_level('INFO', logger='gateway.thread_wake')
    row = claimed(settlement, 'child')
    complete(settlement, row)
    sweeper = wake.Sweeper(lambda: [home])
    old_start = time.monotonic() - 60
    started = time.monotonic()
    sweeper.targeted(now=old_start)
    elapsed_ms = (time.monotonic() - started) * 1000
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('thread update submitted:')]
    assert len(lines) == 1
    fields = dict(field.split('=', 1) for field in lines[0].split()[3:])
    assert 0 <= float(fields['queue_ms']) <= elapsed_ms + 0.1


def test_targeted_refused_submit_logs_one_unadmitted_attempt(home, owner, settlement, monkeypatch, caplog):
    caplog.set_level('INFO', logger='gateway.thread_wake')
    row = claimed(settlement, 'child')
    owner.refuse_submit = True
    with running(home, monkeypatch) as (_, passed, _):
        complete(settlement, row)
        assert passed.wait(3)
        assert len(owner.submits()) == 1
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('thread update submitted:')]
    assert len(lines) == 1
    assert 'admitted=no' in lines[0]
    assert 'trigger=hint' in lines[0]
    assert 'exact child answer' not in lines[0]


@pytest.mark.parametrize('target', ['parent', 'child'])
def test_coalesced_idle_hint_revisits_read_between_hints(home, owner, settlement, monkeypatch, target):
    others = idle_leads(settlement, count=2)
    row = claimed(settlement, 'child')
    with monkeypatch.context() as external:
        external.setattr(wake, 'hint', lambda *args: None)
        complete(settlement, row)
    settlement.db._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                             ('parent', 'external-test', time.time(), time.time() + 60))
    original = wake.deliver

    def scripted(home_, profile, lead, *args, **kwargs):
        if lead == others[0]:
            # Queue an old self-hint too: a child mapping must retain the newest hint.
            wake.hint(str(home), 'parent')
            wake.hint(str(home), target)
        elif lead == others[1]:
            settlement.db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
            wake.hint(str(home), target)
        return original(home_, profile, lead, *args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', scripted)
    for sid in (others[0], 'parent', others[1]):
        wake.hint(str(home), sid)
    sweeper, seen = wake.Sweeper(lambda: [home]), {}
    sweeper.targeted(seen=seen)
    assert owner.submits() == []  # The lead was read between the queued busy and idle hints.
    sweeper.targeted(seen=seen)
    assert len(owner.submits()) == 1, 'coalesced idle hint was swallowed by the earlier busy read'


def test_sweep_revisits_busy_target_after_unhinted_lease_release(home, owner, settlement, monkeypatch):
    others = idle_leads(settlement, count=2)
    row = claimed(settlement, 'child')
    with monkeypatch.context() as external:
        external.setattr(wake, 'hint', lambda *args: None)
        complete(settlement, row)
    settlement.db._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                             ('parent', 'external-test', time.time(), time.time() + 60))
    original = wake.deliver
    calls = []

    def scripted(home_, profile, lead, *args, **kwargs):
        calls.append(lead)
        if lead == others[0]:
            wake.hint(str(home), 'parent')
        elif lead == others[1]:
            # A different process releases the lease without sending a hint.
            settlement.db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
        return original(home_, profile, lead, *args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', scripted)
    wake.Sweeper(lambda: [home]).sweep()
    assert calls.index('parent') < calls.index(others[1])
    assert len(owner.submits()) == 1, 'sweep skipped its own visit after the earlier busy targeted read'


@pytest.mark.parametrize('full', [False, True])
@pytest.mark.parametrize('failure', ['reader', 'lineage', 'launch_of'])
def test_bad_target_does_not_drop_other_targets_or_sweep(home, owner, settlement, monkeypatch, full, failure,
                                                       caplog):
    others = idle_leads(settlement, count=1)
    row = claimed(settlement, 'child')
    wake.hint(str(home), 'bad')
    complete(settlement, row)
    original = getattr(ts, failure)
    calls = []
    deliver = wake.deliver

    def observed(home_, profile, lead, *args, **kwargs):
        calls.append(lead)
        return deliver(home_, profile, lead, *args, **kwargs)

    def failed(*args):
        if (failure == 'lineage' and args[-1] == 'bad'
                or failure == 'launch_of' and 'bad' in args[-1]):
            raise RuntimeError('one target cannot be resolved')
        return original(*args)

    @contextlib.contextmanager
    def failed_reader(path):
        # The first reader belongs to the first (bad) target; subsequent stores are healthy.
        monkeypatch.setattr(ts, 'reader', original)
        raise RuntimeError('one target cannot be resolved')
        yield  # Make the failure occur at context entry, like an unreadable store.

    monkeypatch.setattr(ts, failure, failed_reader if failure == 'reader' else failed)
    monkeypatch.setattr(wake, 'deliver', observed)
    sweeper = wake.Sweeper(lambda: [home])
    (sweeper.sweep if full else sweeper.targeted)()
    assert len(owner.submits()) == 1, 'unrelated completion was lost with the bad target'
    if full:
        assert others[0] in calls, 'bad target aborted the remaining full-pass leads'
    assert any('bad' in record.getMessage() and record.levelname == 'WARNING' for record in caplog.records)


@pytest.mark.parametrize('failure', ['homes', 'profile'])
def test_failed_busy_recheck_waits_before_retry(home, owner, settlement, monkeypatch, failure):
    row = claimed(settlement, 'child')
    settlement.db._write_sql('INSERT INTO session_turn_leases VALUES (?,?,?,?)',
                             ('parent', 'external-test', time.time(), time.time() + 60))
    complete(settlement, row)
    sweeper = wake.Sweeper(lambda: [home])
    sweeper.targeted()
    due = next(iter(sweeper._rechecks.values()))[0]
    clock, attempts = [due], []
    profile = ts.profile_of(home)
    monkeypatch.setattr(wake.time, 'monotonic', lambda: clock[0])

    def failed(*args):
        attempts.append(clock[0])
        raise RuntimeError('discovery unavailable')

    if failure == 'homes':
        monkeypatch.setattr(sweeper, '_homes', failed)
    else:
        monkeypatch.setattr(ts, 'profile_of', failed)
    for offset in (0.0, 0.25, 0.5, 0.75):
        clock[0] = due + offset * wake.BUSY_RECHECK_S
        with contextlib.suppress(RuntimeError):
            sweeper.recheck()
    assert len(attempts) == 1, 'failed discovery retried faster than the busy-recheck interval'
    with monkeypatch.context() as recovered:
        recovered.setattr(sweeper, '_homes', lambda: [home])
        recovered.setattr(ts, 'profile_of', lambda home: profile)
        settlement.db._write_sql('DELETE FROM session_turn_leases WHERE conversation_id=?', ('parent',))
        clock[0] = due + wake.BUSY_RECHECK_S
        sweeper.recheck()
    assert len(owner.submits()) == 1



def test_sweeper_run_reuses_persistent_readers_and_discover_cache(home, owner, settlement, monkeypatch):
    """Periodic sweep passes inside Sweeper.run() reuse persistent RO handles and skip repeated
    _LEADS_SQL scans on quiet stores, releasing cleanly on eviction or shutdown."""
    from hermes_cli import sqlite_safe_read
    from tests.waiting import wait_until

    sweeper = wake.Sweeper(lambda: [home])
    stop = threading.Event()
    passes = []
    orig_sweep = sweeper.sweep

    def counted_sweep(*args, **kwargs):
        res = orig_sweep(*args, **kwargs)
        passes.append(sweeper._persistent_readers)
        return res

    monkeypatch.setattr(sweeper, 'sweep', counted_sweep)
    monkeypatch.setattr(wake, 'HINT_MIN_INTERVAL_S', 0.0)
    worker = threading.Thread(target=sweeper.run, args=(stop, 60.0), daemon=True)
    worker.start()
    try:
        for expected in (1, 2, 3):
            wake.hint()
            wait_until(lambda n=expected: len(passes) >= n, timeout=5.0, what=f'sweep pass {expected}')
        assert len(passes) == 3
        assert passes[0] is not None and passes[0] is passes[1] is passes[2], 'WakeReaders was not reused'
        assert home in sweeper._discover_cache
        cache_entry = sweeper._discover_cache[home]
        before_ts = cache_entry[1]

        # Subsequent sweep on a quiet store hits _discover_cached with same readers identity.
        cache_calls = []
        orig_dc = sweeper._discover_cached

        def spy_dc(*args, **kwargs):
            res = orig_dc(*args, **kwargs)
            cache_calls.append(sweeper._discover_cache.get(home))
            return res

        monkeypatch.setattr(sweeper, '_discover_cached', spy_dc)
        wake.hint()
        wait_until(lambda: len(passes) >= 4, timeout=5.0, what='sweep pass 4 (cached)')
        assert cache_calls[-1] is not None and cache_calls[-1][1] == before_ts

        # New DB commit bumps data_version -> cache misses and refreshes timestamp on next sweep.
        claimed(settlement, 'child')
        wake.hint()
        wait_until(lambda: len(passes) >= 5, timeout=5.0, what='sweep pass 5 (invalidated)')
        assert cache_calls[-1] is not None and cache_calls[-1][1] > before_ts

        # Single-writer discipline: cross-thread release_evictable closes the persistent handle cleanly.
        import sqlite3
        kept_conns = list(sweeper._persistent_readers._stores.values())
        assert kept_conns
        sqlite_safe_read.release_evictable(home / 'state.db')
        assert sweeper._persistent_readers is None
        for conn in kept_conns:
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute('SELECT 1')
    finally:
        stop.set()
        wake.hint()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    assert sweeper._persistent_readers is None
    assert sweeper._discover_cache == {}


def test_sweep_skips_nested_targeted_calls_when_targets_empty_but_drains_mid_sweep_hints(
    home, owner, settlement, monkeypatch
):
    """sweep() runs targeted() once upfront when _targets stays empty instead of per home/lead,
    while still servicing a hint arriving mid-sweep."""
    others = idle_leads(settlement, count=3)
    row = claimed(settlement, 'child')
    complete(settlement, row)

    sweeper = wake.Sweeper(lambda: [home])
    targeted_calls = []
    orig_targeted = sweeper.targeted

    def spy_targeted(*args, **kwargs):
        targeted_calls.append(len(wake._targets))
        return orig_targeted(*args, **kwargs)

    monkeypatch.setattr(sweeper, 'targeted', spy_targeted)
    with wake._hint_lock:
        wake._targets.clear()
    sweeper.sweep()
    assert len(targeted_calls) == 1, f'expected 1 targeted() call when _targets empty, got {targeted_calls}'

    targeted_calls.clear()
    orig_deliver = wake.deliver

    def inject_mid_sweep(home_, profile, lead, *args, **kwargs):
        if lead == others[0]:
            wake.hint(str(home), 'parent')
        return orig_deliver(home_, profile, lead, *args, **kwargs)

    monkeypatch.setattr(wake, 'deliver', inject_mid_sweep)
    sweeper.sweep()
    assert len(targeted_calls) >= 2


def test_discover_cached_uses_conn_gen_and_skips_temporary_holdoff_readers(home, owner, settlement, monkeypatch):
    """P1-1: _discover_cached keys on monotonic _conn_gen (immune to id(conn) reuse) and skips temp holdoff readers."""
    import time

    sweeper = wake.Sweeper(lambda: [home])
    sweeper._keep_readers = True
    try:
        with sweeper._readers_for_sweep() as readers:
            assert isinstance(readers, wake._PersistentWakeReaders)
            active1 = sweeper._discover_cached(["default"], readers.homes, time.time(), readers, now_mono=100.0)
            assert "parent" in active1["default"]
            gen1 = readers._conn_gen[home]
            key1 = sweeper._discover_cache[home][0]
            assert key1[0] == gen1

            # Simulate closing/reopening persistent handle (even if data_version and id(conn) collide).
            readers.close()
            assert readers._conn_gen == {}
            other_lead = idle_leads(settlement, count=1)[0]
            active2 = sweeper._discover_cached(["default"], readers.homes, time.time(), readers, now_mono=101.0)
            gen2 = readers._conn_gen[home]
            assert gen2 > gen1
            assert other_lead in active2["default"]

        # Hold-off temporary ts.WakeReaders() must bypass _discover_cached completely.
        sweeper._discover_cache.clear()
        with contextlib.closing(ts.WakeReaders()) as temp_readers:
            active_temp = sweeper._discover_cached(["default"], temp_readers.homes, time.time(), temp_readers, now_mono=102.0)
            assert "parent" in active_temp["default"]
            assert sweeper._discover_cache == {}
    finally:
        sweeper._drop_persistent_readers()


def test_persistent_readers_recover_after_state_db_os_replace(home, owner, settlement, monkeypatch):
    """P1-2: os.replace(state.db) invalidates pinned _identities on next sweep so discovery and delivery keep working."""
    import os
    import shutil

    sweeper = wake.Sweeper(lambda: [home])
    sweeper._keep_readers = True
    try:
        # Warm persistent readers on the initial state.db inode.
        assert sweeper.sweep() == 0
        old_readers = sweeper._persistent_readers
        assert old_readers is not None
        old_ino = old_readers._identities[home].st_ino

        # Stage a settled child update into a copied DB file and atomically replace state.db.
        row = claimed(settlement, "child")
        complete(settlement, row)
        replacement = home / "state.db.replacement"
        shutil.copyfile(home / "state.db", replacement)
        os.replace(replacement, home / "state.db")
        new_ino = (home / "state.db").stat().st_ino
        assert new_ino != old_ino

        # Next sweep detects the replaced inode, drops stale _identities, and delivers cleanly!
        assert sweeper.sweep() == 1
        assert sweeper._persistent_readers is not old_readers
        assert sweeper._persistent_readers is not None
        assert sweeper._persistent_readers._identities[home].st_ino == new_ino
    finally:
        sweeper._drop_persistent_readers()
