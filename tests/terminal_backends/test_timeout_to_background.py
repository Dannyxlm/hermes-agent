"""A foreground timeout transfers the original process or kills it, never both."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from agent.subagents import registry as subagents
from gateway.session_context import clear_session_vars, set_session_vars
from gateway.session_finite import finite_turn_scope
from terminal_backends import environment, process_registry as processes
from terminal_backends.local import LocalEnvironment
from tools import context, process_launches, terminal_tool as terminal
from tools import terminal_tool_background as background
from tools.process_manage_tool import _handle_process

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("TERMINAL_TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(terminal, "_session_cwd", {})
    registry = processes.ProcessRegistry()
    monkeypatch.setattr(processes, "process_registry", registry)
    env = LocalEnvironment(cwd=str(tmp_path))
    monkeypatch.setattr(terminal, "_acquire_env", lambda *args: env)
    tokens = set_session_vars(platform="slack", session_key=tmp_path.name, session_id=tmp_path.name, cron_session="")
    try:
        yield registry
    finally:
        registry.kill_all(source="process.kill")
        clear_session_vars(tokens)
        env.cleanup()


def run(command, *, timeout=0.2, task="owner", **options):
    return json.loads(terminal._handle_terminal(dict(command=command, timeout=timeout, **options), task_id=task))


def test_timeout_keeps_pid_output_and_delivery_through_release(chat, tmp_path):
    result = run("echo $$; while [ ! -f go ]; do sleep .05; done; echo finished")
    assert result.get("status") == "moved_to_background_on_timeout", result
    assert result["exit_code"] is None and result["notify_on_complete"]
    assert "user sent" not in result["note"].lower()
    for word in ("do not re-run", "process_manage", "locks", "ports", "2h"):
        assert word in result["note"].lower()
    session = chat.get(result["session_id"])
    assert session.process.pid == result["pid"] == int(result["output"].strip())
    assert session.notify_on_complete and session.persist_on_release
    assert 7199 <= session.expires_at - session.started_at <= 7201
    assert chat.kill_started_since("owner", (), source="gateway_turn_timeout") == 0
    assert chat.kill_all("owner", source="agent_close") == 0
    assert session.process.poll() is None
    (tmp_path / "go").touch()
    assert session._completion_event.wait(10)
    assert session.exit_code == 0
    assert session.output_buffer.strip().splitlines() == [str(result["pid"]), "finished"]
    assert chat.completion_queue.get(timeout=5)["session_id"] == session.id


def test_blocked_launch_and_abandoned_worker_return_the_only_claim(chat, monkeypatch):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    launches, kills = [], []

    def blocked(session):
        launches.append(session.id)
        entered.set()
        release.wait(15)

    def stalled_watcher(*args):
        release.wait(15)
        finished.set()

    monkeypatch.setattr(process_launches, "record_process_launch", blocked)
    monkeypatch.setattr(background, "_register_completion_watcher", stalled_watcher)
    monkeypatch.setattr(environment, "_EXECUTE_WAIT_BOUND_GRACE_S", 2)
    monkeypatch.setattr(LocalEnvironment, "_kill_spawned_tree", lambda self, proc: kills.append(proc.pid))
    try:
        result = run("echo original; exec sleep 60")
        assert entered.wait(3) and not finished.is_set()
        assert result["status"] == "moved_to_background_on_timeout" and "original" in result["output"]
        session = chat.get(result["session_id"])
        assert not kills and session.process.poll() is None
        assert launches == list(chat._running) == [session.id]
    finally:
        release.set()
    assert finished.wait(5)


@pytest.mark.parametrize("redirect", [False, True])
def test_late_shell_cannot_publish_over_newer_snapshot(chat, tmp_path, redirect):
    (tmp_path / "later").mkdir()
    if redirect:
        context.request_yield(threading.get_ident())
    result = run("export WHICH=old; while [ ! -f go ]; do sleep .05; done; cd /; echo late", timeout=5 if redirect else .2)
    assert result["status"] == ("yielded_to_background" if redirect else "moved_to_background_on_timeout")
    session = chat.get(result["session_id"])
    assert session._adoption_sentinel.exists()
    assert run("export WHICH=new; cd later", timeout=5)["exit_code"] == 0
    (tmp_path / "go").touch()
    assert session._completion_event.wait(10)
    assert session.output_buffer.strip() == "late"
    assert run('echo "$WHICH:$PWD"', timeout=5)["output"].strip() == f"new:{tmp_path / 'later'}"
    assert not list(tmp_path.glob(".hermes-adopt-*"))


def test_four_per_session_even_when_two_compete_for_last_slot(chat):
    for _ in range(3):
        assert run("exec sleep 60")["status"] == "moved_to_background_on_timeout"
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(copy_context().run, run, "echo $$; exec sleep 60") for _ in range(2)]
        replies = [job.result(timeout=20) for job in jobs]
    assert len(chat._running) == 4
    assert sum(reply.get("status") == "moved_to_background_on_timeout" for reply in replies) == 1
    killed, = [reply for reply in replies if reply["exit_code"] == 124]
    with pytest.raises(ProcessLookupError):
        os.kill(int(killed["output"].split()[0]), 0)


def test_helper_is_silent_and_dies_on_release(chat):
    with delegated_child_context("child"):
        result = run("exec sleep 60", task="child")
    session = chat.get(result["session_id"])
    assert "handoff" in result["note"] and not result["notify_on_complete"]
    assert not session.persist_on_release and not session.notify_on_complete
    assert chat.kill_all("child", source="agent_close") == 1
    assert session.process.wait(timeout=5) != 0


def test_active_expiry_survives_helper_transfer(chat, monkeypatch):
    monkeypatch.setattr(background, "_TIMEOUT_LIFETIME_SECONDS", 2)
    parent = SimpleNamespace(session_id="parent-chat", _current_task_id="parent")
    child = SimpleNamespace(_delegate_parent_ref=lambda: parent)
    monkeypatch.setitem(subagents._active_subagents, "child", {"agent": child})
    with delegated_child_context("child"):
        result = run("exec sleep 60", task="child")
        session = chat.get(result["session_id"])
        deadline = session.expires_at
        reply = json.loads(_handle_process({"action": "handoff", "session_id": session.id,
                                            "data": "Check the build"}, task_id="child"))
    assert reply["status"] == "handed_off"
    assert session.notify_on_complete and session.owner_task_id == "parent"
    assert chat.pending_watchers[0]["parent_session_id"] == "parent-chat"
    record, = json.loads(processes._checkpoint_path().read_text())
    assert record["owner_task_id"] == "parent" and record["expires_at"] == session.expires_at == deadline
    assert chat.kill_all("child", source="agent_close") == 0
    assert session._completion_event.wait(10)
    assert session.process.wait(timeout=5) != 0
    assert chat.poll(session.id)["completion_reason"] == "expired"
    assert session.termination_source == "max_lifetime"
    assert chat.completion_queue.get(timeout=5)["owner_task_id"] == "parent"


def test_recovery_rearms_original_absolute_deadline(chat):
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        deadline = time.time() + 1
        session = processes.ProcessSession(id="proc_recover", command="sleep 60", pid=proc.pid,
                                           host_start_time=chat._safe_host_start_time(proc.pid),
                                           started_at=time.time() - 7199, expires_at=deadline)
        chat._running[session.id] = session
        chat._write_checkpoint()
        chat._running.clear()
        assert chat.recover_from_checkpoint() == 1
        restored = chat.get(session.id)
        assert restored.detached and restored.expires_at == deadline
        assert proc.wait(timeout=10) != 0
        assert restored._completion_event.wait(10)
        assert restored.completion_reason == "expired"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("policy", ["cron", "one-shot", "kill"])
def test_kill_policies_do_not_adopt(chat, policy):
    if policy == "cron":
        set_session_vars(platform="slack", session_key="cron", cron_session="1")
    with finite_turn_scope(policy == "one-shot"):
        result = run("echo $$; exec sleep 60", on_timeout="kill" if policy == "kill" else "background")
    assert result["exit_code"] == 124 and not chat._running
    with pytest.raises(ProcessLookupError):
        os.kill(int(result["output"].split()[0]), 0)


def test_helper_poll_loop_is_refused_without_promising_notification(chat):
    with delegated_child_context("child"):
        result = run("while true; do sleep 5; done", timeout=80, task="child")
    assert "Not run" in result["error"] and "handoff" in result["error"]
    assert "notify=true" not in result["error"]


def test_invalid_timeout_policy_rejected(chat):
    assert "on_timeout" in run("true", on_timeout="invalid")["error"]


def test_missing_sentinel_dir_keeps_cwd_and_pipe_markers(tmp_path):
    import shlex
    from terminal_backends import environment_session_env as ese

    target = tmp_path / "subdir"
    target.mkdir()
    missing_sentinel = str(tmp_path / "does-not-exist" / "adopted.sentinel")
    existing_sentinel = tmp_path / "already-adopted.sentinel"
    existing_sentinel.write_text("")
    cwd_marker = "__CWD_MARK__"
    pipe_marker = "__PIPE_MARK__"

    def run_wrapped(sentinel_path: str):
        script = ese._wrap_command_script(
            f"cd {shlex.quote(str(target))} && echo hi",
            quoted_cwd=shlex.quote(str(tmp_path)),
            quoted_snap=shlex.quote(str(tmp_path / "snap")),
            snap_tmp_template=shlex.quote(str(tmp_path / "snap.XXXXXX")),
            passthrough_names=(),
            snapshot_ready=False,
            cwd_marker=cwd_marker,
            pipe_marker=pipe_marker,
            quoted_sentinel=shlex.quote(sentinel_path),
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    missing_proc = run_wrapped(missing_sentinel)
    assert missing_proc.returncode == 0
    assert f"{cwd_marker}{target}{cwd_marker}" in missing_proc.stdout
    assert pipe_marker in missing_proc.stdout

    adopted_proc = run_wrapped(str(existing_sentinel))
    assert adopted_proc.returncode == 0
    assert cwd_marker not in adopted_proc.stdout
    assert pipe_marker not in adopted_proc.stdout


def test_explicit_null_on_timeout_defaults_to_background(chat, monkeypatch):
    captured = {}

    def fake_terminal_tool(**kwargs):
        captured.update(kwargs)
        return json.dumps({"output": "ok", "exit_code": 0})

    monkeypatch.setattr(terminal, "terminal_tool", fake_terminal_tool)
    terminal._handle_terminal({"command": "true", "on_timeout": None})
    assert captured["on_timeout"] == "background"


@pytest.mark.parametrize("backend", ["ssh", "docker", "modal"])
def test_remote_has_no_adoption_path(backend):
    assert background.yield_to_background_handler(
        command="sleep 20", env_type=backend, cwd="/", effective_task_id="test", task_id="test",
        session_key="test", on_timeout="background") is None
