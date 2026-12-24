"""A lead in one profile, a thread in another: the wait, the result and the follow-up all live with the thread.

Whatever ends the process (a stopping gateway, the lead's own turn) runs in the lead's profile. A result filed there is
one nobody delivers, and the thread would wait for it for good.
"""
import json
import threading
import weakref

import pytest
import pytest_asyncio

from agent.delegation_context import delegated_child_context
from agent.subagents.spawn import _register_subagent, _unregister_subagent
from gateway import process_completion_delivery
from hermes_cli import config_backend
from terminal_backends import teardown_scope
from terminal_backends.process_registry import process_registry
from terminal_backends.process_registry_finish import OWNER_UNAVAILABLE
from tests.fixtures.waiting_gateway import WaitingGateway
from tools.process_manage_tool import _handle_process
from tools.process_registry_delivery import PARKED_CROSS_HOME_REASON

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch, "matisse").boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def thread(gateway):
    return gateway.chat("thread", "matisse", thread=True)


def _receipts(gateway):
    return {name for name in gateway.homes if gateway.receipt(gateway.process_id, name)}


async def _one_follow_up(gateway, thread):
    await gateway.deliver()
    [follow_up] = thread.follow_ups()
    wait = thread.wait(gateway.process_id)
    assert (wait.release_reason, wait.continuation_admission_id) == ("admitted", follow_up.admission_id)
    assert follow_up.outcome == "completed" and gateway.process_id in thread.turns[-1].text


async def test_the_wait_and_its_follow_up_stay_in_the_threads_profile(gateway, thread):
    lead = gateway.chat("lead")
    await thread.brief("build", gateway.starts())
    assert thread.wait(gateway.process_id).awaited is True

    gateway.finish()
    await _one_follow_up(gateway, thread)

    assert _receipts(gateway) == {"matisse"}
    assert lead.wait(gateway.process_id) is None and not lead.rows()
    assert not lead.store.admissions.list(session_id=thread.id, pending_only=False)


async def test_a_lead_stops_a_teammates_build_in_the_teammates_profile(gateway):
    lead = gateway.chat("lead")
    thread = gateway.chat("thread", "matisse", thread=lead)
    await thread.brief("build", gateway.starts())
    [listed] = (await gateway.tool(lead, action="list"))["threads"]
    assert listed["status"] == "waiting"

    out = await gateway.tool(lead, action="stop", thread_id=listed["thread_id"])
    assert [p["killed"] for p in out["stopped_background"]] == [True], out
    assert thread.wait(gateway.process_id).release_reason == "stopped" and _receipts(gateway) == {"matisse"}
    await gateway.deliver()
    assert not thread.follow_ups() and await gateway.update(lead) is None


def _finishes_first(patched, first):
    """The kill and the reader thread both file a killed process's end: let *first* go first."""
    move, order = process_registry._move_to_finished, []

    def in_turn(process):
        who = "reader" if threading.current_thread() is process._reader_thread else "kill"
        if who != first:
            assert process._completion_event.wait(20)
        order.append(who)
        return move(process)

    patched.setattr(process_registry, "_move_to_finished", in_turn)
    return order


@pytest.mark.parametrize("first", ["kill", "reader"])
async def test_a_stopping_gateway_files_the_result_with_the_thread_whoever_wins(gateway, thread, monkeypatch, first):
    await thread.brief("build", gateway.starts())
    with monkeypatch.context() as patched:
        order = _finishes_first(patched, first)
        await gateway.stop()

    assert order[0] == first and _receipts(gateway) == {"matisse"}
    assert gateway.disposition(gateway.process_id, "matisse")[0] == "pending"
    await gateway.boot()
    await _one_follow_up(gateway, thread)


async def test_a_config_that_cannot_be_read_files_the_result_nowhere_and_keeps_it(gateway, thread, monkeypatch):
    await thread.brief("build", gateway.starts())
    process = process_registry.get(gateway.process_id)

    def unavailable(*_args, **_kwargs):
        raise config_backend.ConfigBackendUnavailable("synthetic offline backend")

    with monkeypatch.context() as patched:
        _finishes_first(patched, "kill")
        patched.setattr(teardown_scope, "bind_profile_scope", unavailable)
        process_registry.kill_process(process.id, source="gateway_shutdown", consume_output=False)

    assert _receipts(gateway) == set() and process._result_persistence_error == OWNER_UNAVAILABLE
    assert thread.wait(process.id).awaited is True
    [kept] = json.loads((gateway.root / "processes.json").read_text(encoding="utf-8"))
    assert (kept["session_id"], kept["completed_result"]["exit_code"]) == (process.id, -15)

    process_registry.pending_watchers.clear()  # the gateway stops before anything delivers it
    await gateway.stop()
    await gateway.boot()
    await _one_follow_up(gateway, thread)
    assert _receipts(gateway) == {"matisse"}


@pytest.mark.parametrize("told_live", [False, True], ids=["stopped first", "told first"])
async def test_a_result_a_full_disk_could_not_file_is_told_once(gateway, thread, monkeypatch, told_live):
    """Only the checkpoint kept it. After a restart the brief's wait says whether anybody was told."""
    await thread.brief("build", gateway.starts())

    def full(_session):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("terminal_backends.process_registry.save_completed_result", full)
        gateway.finish()
    assert _receipts(gateway) == set()
    if told_live:
        await _one_follow_up(gateway, thread)
    process_registry.pending_watchers.clear()

    await gateway.stop()
    await gateway.boot()
    await _one_follow_up(gateway, thread)
    assert len(thread.turns) == 2


@pytest.mark.parametrize("own_receipt", [True, False], ids=["its own is on the way", "it has none"])
async def test_a_copy_filed_with_another_profile_ends_the_wait_only_if_the_thread_has_no_other(
        gateway, thread, monkeypatch, own_receipt):
    """The shape an older gateway left behind: the result in the lead's profile, where it can only be parked."""
    await thread.brief("build", gateway.starts())
    process_id = gateway.process_id
    gateway.finish()
    process_registry.pending_watchers.clear()
    theirs = gateway.homes["matisse"] / "logs" / "process-results" / f"{process_id}.json"
    copy = gateway.receipt(process_id, "matisse")
    ours = gateway.homes["default"] / "logs" / "process-results" / theirs.name
    ours.parent.mkdir(parents=True, exist_ok=True)
    home = str(gateway.homes["default"])
    event = {**copy["notification"]["event"], "_process_result_home": home}
    ours.write_text(json.dumps({**copy, "notification": {**copy["notification"], "event": event}}), encoding="utf-8")
    if not own_receipt:
        theirs.unlink()
    gateway.offer_receipts()
    end_wait, enders = process_completion_delivery.end_wait, []

    def ends(*args):
        enders.append(threading.current_thread())
        return end_wait(*args)

    monkeypatch.setattr(process_completion_delivery, "end_wait", ends)

    if own_receipt:
        await _one_follow_up(gateway, thread)
    else:
        await gateway.deliver()
        assert thread.wait(process_id).release_reason == "undeliverable" and not thread.follow_ups()
        assert enders and threading.current_thread() not in enders  # the gateway's loop never waits for a store
    assert gateway.disposition(process_id) == ("unknown", PARKED_CROSS_HOME_REASON)  # kept, never delivered from there


@pytest.mark.parametrize("compressed", [False, True])
async def test_a_process_a_subagent_hands_over_reports_in_the_threads_chat(gateway, thread, compressed):
    """The watcher was built for the subagent, whose session nobody can answer in."""
    from tools.terminal_tool import terminal_tool

    thread.agent._current_task_id = thread.id
    child = type("Child", (), {"_delegate_parent_ref": weakref.ref(thread.agent)})()
    _register_subagent({"subagent_id": "sa-0-thread", "parent_id": None, "depth": 0, "goal": "g", "model": "m",
                        "started_at": 1.0, "status": "running", "tool_count": 0, "agent": child})

    def delegates():
        if compressed:
            thread.agent.session_id = thread.compress()
        with delegated_child_context():
            started = json.loads(terminal_tool(
                gateway.job(), background=True, notify_on_complete=True, task_id="sa-0-thread"))
            gateway.jobs.append(json.loads(_handle_process(
                {"action": "handoff", "session_id": started["session_id"], "data": "the build"}, task_id="sa-0-thread")))

    try:
        await thread.brief("build", delegates)
    finally:
        _unregister_subagent("sa-0-thread")
    assert gateway.jobs[-1]["status"] == "handed_off" and thread.wait(gateway.process_id).awaited is True
    gateway.finish()
    await _one_follow_up(gateway, thread)
    assert _receipts(gateway) == {"matisse"}
