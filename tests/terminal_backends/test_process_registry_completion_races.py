"""A process's completion is published once, by its owner, and only with its final output.

Child exit, result finalization, notice publication and output consumption are separate steps.
Each test forces one interleaving where another caller treated an earlier step as the last one.
"""

import shlex
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from gateway import systemd_scope
from gateway.session_context import scoped_current_session_id
import terminal_backends.process_registry as module
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from tests.waiting import async_wait_until, wait_until


def _session(sid: str, **fields) -> ProcessSession:
    return ProcessSession(id=sid, command="cmd", task_id="task", started_at=time.time(), **fields)


@pytest.mark.parametrize('consume', ['wait', 'log'])
def test_consumption_between_snapshot_and_publication_cannot_resurrect_notice(tmp_path, monkeypatch, consume):
    import queue
    from terminal_backends import process_registry_results as results
    from tools.process_registry_delivery import restore_process_completions
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(module, '_checkpoint_path', lambda: tmp_path / 'processes.json')  # per-call path (0cbf579e63)
    registry = ProcessRegistry()
    process = ProcessSession(id='proc_consume_race', command='build', started_at=1,
        session_key='owner', parent_session_id='owner', notify_on_complete=True, output_buffer='final output')
    registry._running[process.id] = process
    snapshot, release, observed = (threading.Event() for _ in range(3))
    save = results.save_completed_record

    def paused_save(record):
        if record['notification']['status'] == 'pending':
            snapshot.set()
            assert release.wait(10)
        return save(record)

    monkeypatch.setattr(results, 'save_completed_record', paused_save)
    seen = []

    def read():
        seen.append(registry.wait(process.id, timeout=5) if consume == 'wait' else registry.read_log(process.id))
        observed.set()

    finisher = threading.Thread(target=registry._finish_exited, args=(process, 0))
    # Capture the live session before finalization takes the registry lock.
    original = registry.get
    monkeypatch.setattr(registry, 'get', lambda sid: process if sid == process.id else original(sid))
    finisher.start()
    reader = threading.Thread(target=read)
    try:
        assert snapshot.wait(10)
        reader.start()
        assert observed.wait(5), 'collected output was blocked behind producer publication'
    finally:
        release.set()
        finisher.join(10)
        if reader.ident is not None:
            reader.join(10)
    assert not finisher.is_alive() and not reader.is_alive()
    assert seen and seen[0]['output'] == 'final output'
    replay = queue.Queue()
    restore_process_completions(replay)
    assert replay.empty(), 'a stale producer snapshot resurrected consumed output'


def test_duplicate_finisher_leaves_completion_to_the_owner(monkeypatch):
    """A second finisher must not release waiters while the first is still publishing the notice."""
    registry = ProcessRegistry()
    session = _session("proc_dup_finish", notify_on_complete=True)
    registry._running[session.id] = session
    entered, release = threading.Event(), threading.Event()
    calls = []

    def checkpoint(*_args, **_kwargs):
        calls.append(None)
        if len(calls) == 1:  # the owner, between the registry move and the notice
            entered.set()
            release.wait(10)

    monkeypatch.setattr(registry, "_write_checkpoint", checkpoint)
    owner = threading.Thread(target=registry._move_to_finished, args=(session,), daemon=True)
    owner.start()
    try:
        assert entered.wait(5)
        assert registry._move_to_finished(session) is False
        assert not session._completion_event.is_set(), "duplicate released waiters before the notice"
        assert registry.completion_queue.empty()
    finally:
        release.set()
        owner.join(5)
    assert session._completion_event.is_set()
    assert registry.completion_queue.qsize() == 1


def test_a_notice_armed_after_a_fast_exit_is_queued_exactly_once(monkeypatch):
    """A command that exits before its spawner turns on ``notify_on_complete`` (``echo``, a failed
    ``cd``) still gets the one notice the spawner promised; one armed before the exit is not queued
    again by a repeated arm."""
    monkeypatch.setattr(ProcessRegistry, "_write_checkpoint", lambda *_a, **_k: None)
    for arm_before_exit in (False, True):
        registry = ProcessRegistry()
        session = _session(f"proc_fast_{arm_before_exit}", exited=True, exit_code=0, parent_session_id="owner")
        registry._running[session.id] = session
        if arm_before_exit:
            registry.arm_completion_notice(session)
        registry._move_to_finished(session)
        registry.arm_completion_notice(session)
        queued = [evt["session_id"] for evt in registry.completion_queue.queue]
        assert queued == [session.id], (arm_before_exit, queued)
        fresh = ProcessRegistry()
        with scoped_current_session_id("owner"):
            restored = fresh.get(session.id)
        assert restored is not None and restored.notify_on_complete
        assert fresh.completion_queue.empty()


def test_late_arm_cannot_overwrite_a_concurrent_kill_receipt(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from terminal_backends import process_registry_results as results

    registry = ProcessRegistry()
    session = _session("proc_arm_vs_kill", parent_session_id="owner")
    registry._running[session.id] = session
    exited, snapshot, correcting, release = (threading.Event() for _ in range(4))
    write, save = results.atomic_json_write, module.save_completed_result
    serialized = []

    def signal(process, consume_output):
        registry._finish_exited(process, 0)
        exited.set()
        assert snapshot.wait(10)

    def pause_arm(path, record, **kwargs):
        if record["notify_on_complete"] and record["completion_reason"] == "exited":
            serialized.append(session._receipt_lock.locked())
            snapshot.set()
            assert release.wait(10)
        return write(path, record, **kwargs)

    def observe_correction(process):
        if process.completion_reason == "killed":
            correcting.set()
        save(process)

    monkeypatch.setattr(registry, "_signal_kill", signal)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    monkeypatch.setattr(results, "atomic_json_write", pause_arm)
    monkeypatch.setattr(module, "save_completed_result", observe_correction)
    with ThreadPoolExecutor(2) as pool:
        kill = pool.submit(registry.kill_process, session.id)
        try:
            assert exited.wait(5)
            arm = pool.submit(registry.arm_completion_notice, session)
            assert correcting.wait(5)
            assert serialized == [True]
        finally:
            release.set()
            snapshot.set()
        arm.result(timeout=5)
        assert kill.result(timeout=5)["status"] == "killed"
    fresh = ProcessRegistry()
    with scoped_current_session_id("owner"):
        restored = fresh.get(session.id)
    assert restored is not None
    assert restored.completion_reason == "killed"
    assert restored.notify_on_complete
    assert registry.completion_queue.qsize() == 1
    assert fresh.completion_queue.empty()


def test_owner_that_fails_mid_publish_still_releases_waiters(monkeypatch):
    registry = ProcessRegistry()
    session = _session("proc_owner_fails", notify_on_complete=True)
    registry._running[session.id] = session

    def checkpoint(*_args, **_kwargs):
        raise RuntimeError("checkpoint write failed")

    monkeypatch.setattr(registry, "_write_checkpoint", checkpoint)
    with pytest.raises(RuntimeError):
        registry._move_to_finished(session)
    assert session._completion_event.is_set()


def test_reader_exit_cannot_overwrite_a_committed_kill(monkeypatch):
    """The reader records its exit under the session lock, so it sees a kill committed under it."""
    registry = ProcessRegistry()
    session = _session("proc_kill_vs_reader")
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)

    reader = threading.Thread(target=registry._finish_exited, args=(session, 0), daemon=True)
    with session._lock:  # kill_process commits its result under this lock
        reader.start()
        time.sleep(0.2)
        recorded_early = session.exited
        session.exited = True
        session.exit_code = -15
        session.completion_reason = "killed"
        session.termination_source = "process.kill"
    reader.join(5)

    assert not recorded_early, "reader recorded its exit without the session lock"
    assert (session.exit_code, session.completion_reason, session.termination_source) == (
        -15, "killed", "process.kill")


def _finalizing_session(registry: ProcessRegistry) -> ProcessSession:
    """Direct child exited and a reconcile flipped ``exited``; the reader is still on its final drain."""
    session = _session("proc_finalizing", notify_on_complete=True)
    session.process = cast(Any, SimpleNamespace(poll=lambda: 0, stdout=None, stderr=None, stdin=None))
    session._reader_selectable = True
    session._reader_thread = cast(Any, SimpleNamespace(is_alive=lambda: True))
    session._reader_finish_requested.set()
    session.mark_exited(0)
    session.append_output("partial")
    registry._running[session.id] = session
    return session


def test_status_reads_do_not_consume_a_completion_still_being_finalized():
    registry = ProcessRegistry()
    session = _finalizing_session(registry)

    assert registry.poll(session.id)["status"] == "exited"
    registry.read_log(session.id)

    assert session.id not in registry._poll_observed
    assert session.id not in registry._completion_consumed


class _ReleaseHookLock:
    """Session lock that runs a hook once, right after its first release."""

    def __init__(self, hook):
        self._lock, self._hook = threading.Lock(), hook

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    __enter__ = acquire

    def release(self):
        self._lock.release()
        hook, self._hook = self._hook, None
        if hook:
            hook()

    def __exit__(self, *_exc):
        self.release()


@pytest.mark.parametrize("read", [
    lambda registry, sid: registry.poll(sid),
    lambda registry, sid: registry.read_log(sid),
    lambda registry, sid: registry.kill_process(sid),
], ids=["poll", "read_log", "kill_exited"])
def test_a_snapshot_taken_before_the_reader_finishes_does_not_consume_it(read, monkeypatch):
    """The reader finishes between the snapshot and the consume decision: the decision must
    describe the snapshot returned, so the completion still delivers the whole output."""
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    session = _finalizing_session(registry)

    def reader_finishes():
        session.append_output("FINAL")
        registry._finish_exited(session, 0)

    session._lock = cast(Any, _ReleaseHookLock(reader_finishes))
    read(registry, session.id)

    assert session._completion_event.is_set()
    assert session.id not in registry._poll_observed
    assert not registry.is_completion_consumed(session.id)
    assert registry.completion_queue.get_nowait()["output"].endswith("FINAL")


@pytest.mark.platforms("posix")
def test_wait_returns_the_final_tail_when_the_reader_drains_slowly(tmp_path, monkeypatch):
    """``wait`` must not take (and consume) the output before the reader has drained the exited
    child's tail, however long the reader takes."""
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", False, raising=False)
    registry = ProcessRegistry()
    stalled, release = threading.Event(), threading.Event()

    def slow_sink(_session, _chunk):  # a live-output consumer that falls behind
        if not stalled.is_set():
            stalled.set()
            release.wait(10)

    registry.on_output = slow_sink
    burst = ("import sys; sys.stdout.write('x' * 99 + '\\n'); "
             "sys.stdout.write(('y' * 99 + '\\n') * 100 + 'FINAL\\n')")
    session = registry.spawn_local(f"{shlex.quote(sys.executable)} -c {shlex.quote(burst)}", cwd=str(tmp_path))
    session.notify_on_complete = True
    try:
        assert stalled.wait(10)
        assert session.process.wait(timeout=10) == 0
        # Longer than any bounded wait inside the reconcile.
        threading.Timer(2.5, release.set).start()
        result = registry.wait(session.id, timeout=15)
        assert result["status"] == "exited"
        assert result["output"].rstrip().endswith("FINAL"), result["output"][-80:]
    finally:
        release.set()
        registry.kill_all(source="test")


def test_kill_with_a_failed_scope_stop_keeps_the_session_running(monkeypatch):
    """Without a stopped scope, nothing proves the detached descendants are gone."""
    registry = ProcessRegistry()
    session = _session("proc_scope_stuck", systemd_unit="hermes-worker-proc_scope_stuck.scope")
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_signal_kill", lambda *_args: None)
    monkeypatch.setattr(registry, "_post_kill_survivors", lambda _session: [])
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "_stop_systemd_unit", lambda _unit: False)

    result = registry.kill_process(session.id)

    assert result["status"] == "error"
    assert result["process_running"] is True
    assert "hermes-worker-proc_scope_stuck.scope" in result["error"]
    assert session.id in registry._running
    assert not session.exited


def test_kill_of_an_exited_session_reports_a_failed_scope_stop(monkeypatch):
    registry = ProcessRegistry()
    session = _session("proc_exited_scope_stuck", systemd_unit="hermes-worker-proc_exited_scope_stuck.scope")
    session.mark_exited(0)
    registry._finished[session.id] = session
    monkeypatch.setattr(module, "_stop_systemd_unit", lambda _unit: False)

    result = registry.kill_process(session.id)

    assert result["status"] == "already_exited"
    assert result["scope_stop_failed"] == "hermes-worker-proc_exited_scope_stuck.scope"


def test_a_reader_exit_during_a_failed_scope_stop_is_not_reported_as_killed(monkeypatch):
    """The root exiting proves nothing about the scope's detached descendants."""
    registry = ProcessRegistry()
    session = _session("proc_scope_race", systemd_unit="hermes-worker-proc_scope_race.scope")
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_signal_kill", lambda *_args: None)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)

    def stop_while_the_reader_finishes(_unit):
        registry._finish_exited(session, 0)
        return False

    monkeypatch.setattr(module, "_stop_systemd_unit", stop_while_the_reader_finishes)
    result = registry.kill_process(session.id)

    assert result["status"] == "error"
    assert result["scope_stop_failed"] == "hermes-worker-proc_scope_race.scope"
    assert result["process_running"] is False
    assert (session.completion_reason, session.exit_code) == ("exited", 0)
    assert session.id in registry._finished  # keeps its unit, so a later kill retries the stop


class _SandboxEnv:
    """Non-local backend double: answers the poller's combined log-delta + status read,
    running ``hooks["poll"]`` first so a test can land a kill at an exact point."""

    def __init__(self, *, delta="", alive=False, hooks=None):
        self.delta, self.alive, self.hooks = delta, alive, hooks or {}

    def execute(self, command, **_kwargs):
        if command.startswith("kill "):
            return {"output": ""}
        hook = self.hooks.pop("poll", None)
        if hook:
            hook()
        status = "run" if self.alive else "exit:0"
        return {"output": f"{len(self.delta.encode())} 0 {status}\n{self.delta}"}


def _sandbox_session(registry, monkeypatch, env) -> ProcessSession:
    session = _session("proc_sandbox", pid=4242, pid_scope="sandbox", env_ref=env, notify_on_complete=True)
    registry._running[session.id] = session
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    monkeypatch.setattr(registry, "_post_kill_survivors", lambda _session: [])
    return session


def _poll_sandbox(registry, session, env):
    registry._env_poller_loop(session, env, "/tmp/bg.log", "/tmp/bg.pid", "/tmp/bg.exit")


def test_consumption_is_exact_to_process_start_and_idempotent(monkeypatch, tmp_path):
    from tools.process_registry_delivery import (completion_event, mark_completion_consumed,
                                                 notification_state, restore_process_completions)
    from terminal_backends.process_registry_results import save_completed_result

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry = ProcessRegistry()
    older = ProcessSession(id='proc_reused', command='old build', started_at=1, notify_on_complete=True)
    current = ProcessSession(id='proc_reused', command='new build', started_at=2, notify_on_complete=True)
    save_completed_result(current)
    event = completion_event(current)
    mark_completion_consumed(registry, older)
    pending = notification_state(event)
    assert pending is not None and pending['status'] == 'pending'
    mark_completion_consumed(registry, current)
    mark_completion_consumed(registry, current)
    consumed = notification_state(event)
    assert consumed is not None and consumed['reason'] == 'consumed'
    restored = ProcessRegistry()
    restore_process_completions(restored.completion_queue)
    assert restored.completion_queue.empty()


def test_notification_kill_does_not_reenter_the_process_lock(monkeypatch):
    registry = ProcessRegistry()
    env = _SandboxEnv()
    session = _sandbox_session(registry, monkeypatch, env)
    session.notify_on_complete = True

    class BoundedLock:
        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            assert self.lock.acquire(timeout=2), 'process lock reentered during notification publication'

        def __exit__(self, *args):
            self.lock.release()

    session._lock = cast(Any, BoundedLock())
    result = registry.kill_process(session.id)
    assert result['status'] == 'killed', result
    assert registry.is_completion_consumed(session.id)


def test_a_sandbox_exit_read_after_a_kill_keeps_the_kill(monkeypatch):
    registry = ProcessRegistry()
    killed = []
    env = _SandboxEnv(hooks={"poll": lambda: killed.append(registry.kill_process("proc_sandbox"))})
    session = _sandbox_session(registry, monkeypatch, env)

    _poll_sandbox(registry, session, env)

    assert killed[0]["status"] == "killed"
    assert (session.exit_code, session.completion_reason, session.termination_source) == (
        -15, "killed", "process.kill")


def test_a_sandbox_lost_after_a_kill_keeps_the_kill(monkeypatch):
    registry = ProcessRegistry()

    def kill_then_lose_the_backend():
        registry.kill_process("proc_sandbox")
        raise RuntimeError("sandbox reaped")

    env = _SandboxEnv(alive=True, hooks={"poll": kill_then_lose_the_backend})
    session = _sandbox_session(registry, monkeypatch, env)

    _poll_sandbox(registry, session, env)

    assert (session.exit_code, session.completion_reason, session.termination_source) == (
        -15, "killed", "process.kill")


def test_a_lost_sandbox_without_a_kill_is_reported_lost(monkeypatch):
    registry = ProcessRegistry()

    def lose_the_backend():
        raise RuntimeError("sandbox reaped")

    env = _SandboxEnv(hooks={"poll": lose_the_backend})
    session = _sandbox_session(registry, monkeypatch, env)

    _poll_sandbox(registry, session, env)

    assert (session.exit_code, session.completion_reason, session.termination_source) == (
        -1, "lost", "backend_lost")
    assert session.id in registry._finished
    assert session._completion_event.is_set()


def test_sandbox_output_fetched_before_a_kill_is_not_added_after_it(monkeypatch):
    """The kill published its snapshot; a delta the poller already had in hand must not grow
    the session's output past what the caller and the completion were given."""
    registry = ProcessRegistry()
    killed = []
    env = _SandboxEnv(delta="FINAL", alive=True,
                      hooks={"poll": lambda: killed.append(registry.kill_process("proc_sandbox"))})
    session = _sandbox_session(registry, monkeypatch, env)
    session.append_output("partial")

    _poll_sandbox(registry, session, env)

    assert killed[0]["output"] == "partial"
    assert session.output_buffer == "partial"


def test_a_log_rotation_seen_after_a_kill_does_not_clear_its_output(monkeypatch):
    registry = ProcessRegistry()
    env = _SandboxEnv(delta="partial", alive=True)
    session = _sandbox_session(registry, monkeypatch, env)
    execute = env.execute

    def rotated_on_the_second_read(command, **kwargs):
        if "O=7;" in command:  # second log read: the log shrank, so the offset restarts
            registry.kill_process("proc_sandbox")
            return {"output": "3 0 run\nnew"}
        return execute(command, **kwargs)

    monkeypatch.setattr(env, "execute", rotated_on_the_second_read)
    _poll_sandbox(registry, session, env)

    assert session.output_buffer == "partial"


def _scoped_session(registry, monkeypatch, sid, stops, **fields) -> ProcessSession:
    """A session with its own systemd scope; ``stops`` lists each stop's outcome in turn."""
    session = _session(sid, systemd_unit=f"hermes-worker-{sid}.scope", **fields)
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "_stop_systemd_unit", lambda _unit: stops.pop(0))
    return session


def test_a_recovered_pid_that_dies_mid_kill_reports_the_failed_scope_stop(monkeypatch):
    """``get`` sees the recovered PID alive, ``_signal_kill`` sees it gone: the scope stop it
    then runs can still fail, and that must not be reported as a clean exit."""
    registry = ProcessRegistry()
    session = _scoped_session(registry, monkeypatch, "proc_recovered", [False],
                              pid=4242, detached=True, pid_scope="host")
    fates = iter(["running", "gone"])
    monkeypatch.setattr(registry, "_detached_host_fate", lambda *_args: next(fates))

    result = registry.kill_process(session.id)

    assert result["status"] == "already_exited"
    assert result["scope_stop_failed"] == session.systemd_unit
    assert session.id in registry._finished  # keeps its unit for a retry


def test_bulk_cleanup_does_not_count_a_failed_scope_stop_and_retries_it(monkeypatch):
    """The root exits after ``kill_all`` picked the session, and the scope stop fails."""
    registry = ProcessRegistry()
    stops = [False, False, True]
    session = _scoped_session(registry, monkeypatch, "proc_bulk_scope", stops)
    kill_process = registry.kill_process

    def root_exits_first(sid, **kwargs):
        if not session.exited:
            registry._finish_exited(session, 0)
        return kill_process(sid, **kwargs)

    monkeypatch.setattr(registry, "kill_process", root_exits_first)

    assert registry.kill_all() == 0
    assert session.id in registry._finished
    assert registry.kill_all() == 0, "the scope still did not stop"
    assert stops == [True], "the finished session's scope stop was not retried"
    assert registry.kill_all() == 1
    assert registry.kill_all() == 0
    assert stops == [], "a stopped scope was retried"


def _failed_scope_stop(registry, monkeypatch, stops) -> ProcessSession:
    """A long-running session whose root just exited and whose scope stop then failed."""
    session = _scoped_session(registry, monkeypatch, "proc_pending_scope", stops)
    session.started_at -= module.FINISHED_TTL_SECONDS + 1
    registry._finish_exited(session, 0)
    assert "scope_stop_failed" in registry.kill_process(session.id)
    return session


def test_ttl_pruning_keeps_a_session_whose_scope_stop_is_pending(monkeypatch):
    registry = ProcessRegistry()
    stops = [False, True]
    session = _failed_scope_stop(registry, monkeypatch, stops)

    with registry._lock:
        registry._prune_if_needed()

    assert session.id in registry._finished
    assert registry.kill_all() == 1 and stops == []
    with registry._lock:
        registry._prune_if_needed()
    assert session.id not in registry._finished, "a stopped scope is pruned as usual"


def test_capacity_pruning_keeps_a_session_whose_scope_stop_is_pending(monkeypatch):
    registry = ProcessRegistry()
    session = _failed_scope_stop(registry, monkeypatch, [False])
    for i in range(module.MAX_PROCESSES):
        registry._finished[f"proc_newer_{i}"] = _session(f"proc_newer_{i}", exited=True)

    with registry._lock:
        registry._prune_if_needed()

    assert session.id in registry._finished
    assert "proc_newer_0" not in registry._finished  # the oldest prunable one goes instead


def _finish_paused_while_filing(registry, session, monkeypatch, tmp_path):
    """Finish *session* and stop inside the receipt write; returns (finisher, release)."""
    from terminal_backends import process_registry_results as results
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(module, '_checkpoint_path', lambda: tmp_path / 'processes.json')
    filing, release = threading.Event(), threading.Event()
    save = results.save_completed_record

    def slow_save(record):
        filing.set()
        assert release.wait(10)
        return save(record)

    monkeypatch.setattr(results, 'save_completed_record', slow_save)
    finisher = threading.Thread(target=registry._finish_exited, args=(session, 0))
    finisher.start()
    assert filing.wait(10)
    return finisher, release


def test_a_slow_receipt_write_does_not_block_lookups_of_other_processes(tmp_path, monkeypatch):
    """The gateway looks processes up on its event loop: one process's disk write must not stop every chat."""
    registry = ProcessRegistry()
    done, other = _session('proc_done'), _session('proc_other')
    registry._running.update({done.id: done, other.id: other})
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    found, answered = [], threading.Event()

    def look_up():
        found.append(registry.get(other.id))
        answered.set()

    reader = threading.Thread(target=look_up)
    reader.start()
    try:
        assert answered.wait(2), 'a lookup waited for another process to be filed'
        assert not done._completion_event.is_set(), 'waiters were released before the result was durable'
    finally:
        release.set()
        finisher.join(10)
        reader.join(10)
    assert found == [other]
    assert done._completion_event.is_set()


def test_a_checkpoint_written_while_a_result_is_filed_keeps_the_process(tmp_path, monkeypatch):
    """A crash before the receipt lands must leave the next boot something to recover."""
    import json
    registry = ProcessRegistry()
    done = _session('proc_filing', pid=4242)
    registry._running[done.id] = done
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    writer = threading.Thread(target=registry._write_checkpoint)
    writer.start()
    try:
        writer.join(2)
        assert not writer.is_alive()
        assert [e['session_id'] for e in json.loads((tmp_path / 'processes.json').read_text())] == ['proc_filing']
    finally:
        release.set()
        finisher.join(10)
        writer.join(10)
    assert json.loads((tmp_path / 'processes.json').read_text()) == []


def test_a_notice_armed_while_the_result_is_filed_is_queued_once(tmp_path, monkeypatch):
    registry = ProcessRegistry()
    done = _session('proc_late_arm')
    registry._running[done.id] = done
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    armer = threading.Thread(target=registry.arm_completion_notice, args=(done,))
    armer.start()
    wait_until(lambda: done.notify_on_complete)
    release.set()
    finisher.join(10)
    armer.join(10)
    assert not finisher.is_alive() and not armer.is_alive()
    assert registry.completion_queue.qsize() == 1


@pytest.mark.parametrize('broken', ['receipt', 'record'])
def test_an_unexpected_filing_error_still_tells_everyone_and_keeps_the_result(tmp_path, monkeypatch, broken):
    """Any error, not only a storage one: the process already left the running table, so nobody would try again."""
    import json
    from terminal_backends import process_registry_results as results
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(module, '_checkpoint_path', lambda: tmp_path / 'processes.json')
    registry = ProcessRegistry()
    done = _session('proc_boom', notify_on_complete=True, parent_session_id='owner', session_key='owner',
                    output_buffer='final output')
    other = _session('proc_other', pid=4242)
    registry._running.update({done.id: done, other.id: other})

    def boom(*_args):
        raise TypeError('not serializable')

    with monkeypatch.context() as patch:
        patch.setattr(results, 'save_completed_record' if broken == 'receipt' else 'completed_result_record', boom)
        registry._finish_exited(done, 0)
        assert done._completion_event.is_set() and not done._filing_result
        event = registry.completion_queue.get_nowait()
        assert (event['output'], event['_process_result_durability_error']) == ('final output', 'TypeError')
        assert registry.wait(done.id, timeout=3)['output'] == 'final output'
        saved = [e['session_id'] for e in json.loads((tmp_path / 'processes.json').read_text())]
        # A result that cannot even be recorded must not cost the other processes their checkpoint.
        assert saved == (['proc_other', 'proc_boom'] if broken == 'receipt' else ['proc_other'])
    registry._write_checkpoint()
    recovered = ProcessRegistry()
    monkeypatch.setattr(recovered, '_detached_host_fate', lambda *_a: 'gone')
    recovered.recover_from_checkpoint()
    receipt = json.loads((tmp_path / 'logs/process-results/proc_boom.json').read_text())
    assert (receipt['output'], receipt['exit_code']) == ('final output', 0)


def test_stopping_every_process_waits_for_a_result_still_being_filed(tmp_path, monkeypatch):
    """The host exits right after this sweep, and the finishing thread is a daemon: it would die mid-write."""
    registry = ProcessRegistry()
    done = _session('proc_last')
    registry._running[done.id] = done
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    swept = threading.Event()
    sweep = threading.Thread(target=lambda: (registry.kill_all(source='gateway_shutdown'), swept.set()))
    sweep.start()
    try:
        assert not swept.wait(0.3), 'the sweep returned while a result was being written'
    finally:
        release.set()
        finisher.join(10)
        sweep.join(10)
    assert swept.is_set()
    assert (tmp_path / 'logs/process-results/proc_last.json').exists()


@pytest.mark.asyncio
async def test_the_gateway_watcher_reports_an_exit_only_once_its_result_is_filed(tmp_path, monkeypatch):
    """The watcher settles the notice in the receipt, so it must not deliver before there is one."""
    import asyncio
    from gateway import thread_waits
    from gateway.run import GatewayRunner
    from tools.process_registry_delivery import notification_state
    registry = ProcessRegistry()
    monkeypatch.setattr(module, 'process_registry', registry)
    done = _session('proc_watched', notify_on_complete=True, parent_session_id='owner', session_key='owner')
    registry._running[done.id] = done
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    runner, delivered = cast(Any, object.__new__(GatewayRunner)), []

    async def deliver(_text, event):
        delivered.append(notification_state(event))
        return True

    async def idle(*_args):
        return False

    runner._load_background_notifications_mode = lambda: 'off'
    runner._enqueue_process_completion_notification = deliver
    runner._launching_turn_active = idle
    watching = asyncio.create_task(runner._watch_process(
        {'session_id': done.id, 'check_interval': 0, 'notify_on_complete': True, 'session_key': 'owner'}))
    looks, look_up = [], registry.get
    monkeypatch.setattr(registry, 'get', lambda sid: looks.append(sid) or look_up(sid))
    try:
        await async_wait_until(lambda: delivered or len(looks) > 2)
        early = list(delivered)
        assert thread_waits._live(registry, done.id), 'a brief waiting for it would be told it was lost'
    finally:
        release.set()
        await asyncio.to_thread(finisher.join, 10)
    await asyncio.wait_for(watching, 5)
    assert early == [], 'delivered before the receipt existed'
    assert [state['status'] for state in delivered] == ['pending']


_CLOSE_AND_EXIT = """
import sys, threading, time
from terminal_backends import process_registry_results as results
from terminal_backends.process_registry import ProcessSession, process_registry as registry
done = ProcessSession(id='proc_exit', command='cmd', task_id='task', owner_task_id='task', started_at=time.time(),
                      output_buffer='final output')
registry._running[done.id] = done
save, filing = results.save_completed_record, threading.Event()

def slow_save(record):
    filing.set()
    time.sleep(1)
    save(record)

results.save_completed_record = slow_save
threading.Thread(target=registry._finish_exited, args=(done, 0), daemon=True).start()  # as every reader thread is
assert filing.wait(10)
assert [p['status'] for p in registry.list_sessions()] == ['exited']  # all that closing the agent asks of it
sys.exit(0)
"""


def test_a_host_that_exits_after_closing_its_agent_keeps_a_result_being_filed(tmp_path, monkeypatch):
    """A CLI or TUI backend never sweeps every process, so nothing but interpreter exit can wait for the write."""
    import json
    from pathlib import Path
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    subprocess.run([sys.executable, '-c', _CLOSE_AND_EXIT], check=True, timeout=60, cwd=Path(module.__file__).parents[1])
    receipt = tmp_path / 'logs/process-results/proc_exit.json'
    assert receipt.exists(), 'the host exited while the result was being written'
    assert json.loads(receipt.read_text())['output'] == 'final output'


@pytest.mark.parametrize('stuck', ['storage', 'registry lock', None])
def test_the_exit_wait_is_bounded_and_free_when_nothing_is_being_filed(stuck):
    registry = ProcessRegistry()
    registry._finished['proc_filed'] = _session('proc_filed')  # its event never fires: only a filing may be waited for
    if stuck == 'storage':
        registry._finished['proc_stuck'] = _session('proc_stuck', _filing_result=True)
    elif stuck:
        registry._lock.acquire()
    waited = threading.Event()
    threading.Thread(target=lambda: (registry.wait_until_filed(0.5 if stuck else 30), waited.set()), daemon=True).start()
    assert waited.wait(0.2) is (stuck is None)
    assert waited.wait(10)


@pytest.mark.parametrize('limit', ['strikes', 'lifetime'])
def test_a_watch_limit_reached_while_the_process_is_finished_still_queues_one_notice(tmp_path, monkeypatch, limit):
    """Hitting the limit promises a notice on exit; the finisher may already have looked and seen none armed."""
    registry = ProcessRegistry()
    done = _session('proc_promoted', watch_patterns=['ERR'])
    registry._running[done.id] = done
    if limit == 'strikes':
        done._watch_cooldown_until, done._watch_consecutive_strikes = time.time() + 60, module.WATCH_STRIKE_LIMIT - 1
    else:
        done._watch_hits = module.WATCH_LIFETIME_MAX_HITS - 1
    finisher, release = _finish_paused_while_filing(registry, done, monkeypatch, tmp_path)
    done.exited = False  # the scan had passed its exit check before the finisher claimed the process
    scanner = threading.Thread(target=registry._check_watch_patterns, args=(done, 'ERR'))
    scanner.start()
    wait_until(lambda: done.notify_on_complete)
    release.set()
    finisher.join(10)
    scanner.join(10)
    assert not finisher.is_alive() and not scanner.is_alive()
    kinds = [registry.completion_queue.get_nowait()['type'] for _ in range(registry.completion_queue.qsize())]
    assert kinds.count('completion') == 1 and kinds.count('watch_disabled') == 1
