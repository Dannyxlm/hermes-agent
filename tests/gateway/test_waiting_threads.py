"""A thread that waits on a background process, end to end: what the lead's ``thread list`` says after every step, and
the one update it gets. The queues, the processes, the tool and the sweeper are real; turns are scripted."""
import pytest
import pytest_asyncio

from terminal_backends.process_registry import process_registry
from tests.fixtures.waiting_gateway import WaitingGateway
from tests.waiting import async_wait_until
from tools.process_launches import end_wait

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.asyncio]
STARTED = "started, I will report when it is done"


@pytest_asyncio.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = await WaitingGateway(tmp_path, monkeypatch).boot()
    yield gateway
    await gateway.close()


@pytest.fixture
def lead(gateway):
    return gateway.chat("lead")


@pytest.fixture
def thread(gateway, lead):
    return gateway.chat("rebuild", thread=lead)


def _says(text):
    return lambda: text


async def _start(thread, name, script):
    """The lead's message, with its turn still running."""
    receipt = await thread.submit(name, request_id="thread-send-" + name, finite=True, script=script)
    await async_wait_until(lambda: not thread.scripts, what=f"{name} to start")
    return receipt.admission_id


async def _armed(gateway, thread, count=1):
    await async_wait_until(lambda: len(gateway.jobs) == count, what="the job to start")
    assert thread.wait(gateway.process_id).awaited is True


async def test_a_long_build_is_reported_once_when_it_is_done(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    assert await gateway.status(lead) == "waiting"
    assert await gateway.update(lead) is None

    gateway.finish()
    assert await gateway.status(lead) == "waiting"  # it ended, and nobody has reported it yet
    thread.scripts.append(_says("Build passed, 0 failures."))
    await gateway.deliver()
    assert await gateway.status(lead) == "done"

    update = await gateway.update(lead)
    assert "finished: done." in update and update.index("Build passed, 0 failures.") < update.index(STARTED)
    assert await gateway.update(lead) is None and len(lead.turns) == 1


async def test_the_family_tree_shows_the_wait_to_whoever_opens_the_lead(gateway, lead, thread):
    async def look():
        family = await gateway.frame(lead, "session.family", profile="default")
        return family["root"], next(node for node in family["nodes"] if node["session_id"] == thread.id)

    await thread.brief("build", gateway.starts())
    root, node = await look()
    assert (node["status"], node["step_kind"]) == ("working", "waiting_helpers")
    assert [(wait["node_id"], wait["detail"]) for wait in root["waiting_on"]] == [
        (node["node_id"], "waiting on 1 background process")]
    gateway.finish()
    thread.scripts.append(_says("Build passed."))
    await gateway.deliver()
    root, node = await look()
    assert node["status"] == "done" and root["waiting_on"] == node["waiting_on"] == []


async def test_a_result_read_inside_the_same_turn_starts_no_other(gateway, lead, thread):
    def build_and_read():
        gateway.starts()()
        gateway.finish()
        return gateway.reads(lambda: gateway.jobs[-1], "Built and read.")()

    await thread.brief("build", build_and_read)
    await gateway.deliver()
    assert await gateway.status(lead) == "done" and not thread.follow_ups()
    update = await gateway.update(lead)
    assert "Built and read." in update and "Note:" not in update


async def test_a_person_writing_in_the_thread_leaves_the_wait_alone(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    await thread.submit("how's it going?", script=_says("Still building."))
    await thread.idle()
    assert await gateway.status(lead) == "waiting" and await gateway.update(lead) is None
    assert thread.turns[-1].continuation.root_admission_id is None

    gateway.finish()
    thread.scripts.append(_says("Build passed."))
    await gateway.deliver()
    assert await gateway.status(lead) == "done"
    update = await gateway.update(lead)
    assert "Build passed." in update and "Still building." not in update  # that one was between the two of them


async def test_a_person_who_reads_the_build_answers_for_the_brief(gateway, lead, thread):
    root = await thread.brief("build", gateway.starts())
    gateway.finish()
    await thread.submit("and?", script=gateway.reads(lambda: gateway.jobs[-1], "It passed, by the way."))
    await thread.idle()
    await gateway.deliver()
    assert await gateway.status(lead) == "done" and not thread.follow_ups()
    update = await gateway.update(lead)
    assert update.index("It passed, by the way.") < update.index(STARTED)
    assert thread.wait(gateway.process_id).root_admission_id == root


async def test_a_job_a_person_starts_is_theirs_alone(gateway, lead, thread):
    await thread.brief("build", _says("Built."))
    assert "Built." in await gateway.update(lead)
    await thread.submit("run it again", script=gateway.starts())
    await thread.idle()
    assert await gateway.status(lead) == "done" and thread.wait(gateway.process_id) is None
    gateway.finish()
    await gateway.deliver()
    [follow_up] = thread.follow_ups()
    assert follow_up.outcome == "completed" and await gateway.update(lead) is None


async def test_a_second_message_has_its_own_answer(gateway, lead, thread):
    first = await thread.brief("build", gateway.starts())
    thread.scripts.append(_says("The answer to the second."))
    sent = await gateway.tool(lead, action="send", thread_id=thread.id, message="one more thing")
    await thread.idle()
    assert await gateway.status(lead) == "waiting"
    update = await gateway.update(lead)
    assert "The answer to the second." in update and "waiting on 1 background process: " in update
    assert STARTED not in update

    gateway.finish()
    thread.scripts.append(_says("Build passed."))
    await gateway.deliver()
    update = await gateway.update(lead)
    assert "Build passed." in update and "The answer to the second." not in update
    assert {first, sent["admission_id"]} == {
        row.admission_id for row in thread.rows() if row.request_id.startswith("thread-")}


async def test_an_interrupting_message_takes_over_the_running_build(gateway, lead, thread):
    first = await _start(thread, "build", gateway.works_until_stopped(thread, gateway.starts()))
    await _armed(gateway, thread)
    assert await gateway.status(lead) == "running"

    sent = await gateway.tool(lead, action="send", thread_id=thread.id, message="do it this way", mode="interrupt")
    await thread.idle()
    assert sent["success"] and thread.wait(gateway.process_id).root_admission_id == sent["admission_id"] != first
    assert await gateway.status(lead) == "waiting"

    gateway.finish()
    thread.scripts.append(_says("Built your way."))
    await gateway.deliver()
    assert await gateway.status(lead) == "done"
    update = await gateway.update(lead)
    assert "Built your way." in update and "stopped" not in update  # the lead stopped the first one itself


async def test_an_interrupted_briefs_queued_result_never_runs_before_the_new_message(gateway, lead, thread):
    root = await _start(thread, "build", gateway.works_until_stopped(thread, gateway.starts()))
    await _armed(gateway, thread)
    gateway.finish()
    await gateway.deliver(settle=False)
    assert [row.status for row in thread.follow_ups()] == ["queued"]

    await gateway.tool(lead, action="send", thread_id=thread.id, message="do it this way", mode="interrupt")
    await thread.idle()
    assert [row.outcome for row in thread.follow_ups()] == ["cancelled"]
    assert await gateway.status(lead) == "done" and len(thread.turns) == 2
    report = await gateway.tool(lead, action="read", thread_id=thread.id, admission_id=root)
    [note] = report["result"]["notes"]
    assert report["result"]["status"] == "stopped" and "finished (success), but its follow-up did not run" in note


async def test_a_running_follow_up_is_the_leads_to_interrupt(gateway, lead, thread):
    """It reports to the lead's own brief, so no ``force`` is needed, and no update says that it stopped."""
    await thread.brief("build", gateway.starts())
    gateway.finish()
    thread.scripts.append(gateway.works_until_stopped(thread))
    await gateway.deliver(settle=False)
    await async_wait_until(lambda: len(thread.turns) == 2, what="the follow-up to start")
    assert await gateway.status(lead) == "running"

    thread.scripts.append(_says("Leaving the build."))
    sent = await gateway.tool(lead, action="send", thread_id=thread.id, message="leave the build", mode="interrupt")
    await thread.idle()
    assert sent["note"].startswith("Interrupted")
    assert await gateway.status(lead) == "done"
    update = await gateway.update(lead)
    assert "Leaving the build." in update and "stopped" not in update


async def test_two_builds_that_end_together_are_reported_in_one_turn(gateway, lead, thread):
    await thread.brief("build", gateway.starts("front", "back"))
    [listed] = (await gateway.tool(lead, action="list"))["threads"]
    assert (listed["status"], len(listed["waiting_on"])) == ("waiting", 2)

    gateway.runner._completion_notification_batch_window = 0.1
    gateway.finish("front")
    gateway.finish("back")
    thread.scripts.append(_says("Both built."))
    await gateway.deliver()
    assert await gateway.status(lead) == "done" and len(thread.turns) == 2
    assert all(word in thread.turns[-1].text for word in ("front built", "back built"))
    assert "Both built." in await gateway.update(lead)


async def test_a_build_that_ends_while_another_is_queued_joins_its_turn(gateway, lead, thread):
    await thread.brief("build", gateway.starts("front", "back"))
    await _start(thread, "meanwhile", gateway.works_until_stopped(thread))
    for name in ("front", "back"):
        gateway.finish(name)
        await gateway.deliver(settle=False)
        assert await gateway.status(lead) == "running"
    first, second = thread.follow_ups()
    assert (first.outcome, second.status) == ("cancelled", "queued")

    thread.agent.interrupt()
    thread.scripts.append(_says("Both built."))
    await thread.idle()
    assert await gateway.status(lead) == "done" and len(thread.turns) == 3
    assert "Both built." in await gateway.update(lead)


async def _stop(gateway, lead, thread):
    out = await gateway.tool(lead, action="stop", thread_id=thread.id)
    assert out["success"], out
    return out


def _process(gateway):
    return process_registry.get(gateway.process_id)


async def test_stopping_a_waiting_thread_ends_its_build_and_nothing_follows(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    await gateway.tool(lead, action="settle", thread_id=thread.id, when_done=True)

    out = await _stop(gateway, lead, thread)
    [stopped] = out["stopped_background"]
    assert (stopped["id"], stopped["killed"]) == (gateway.process_id, True) and not {"note", "warning"} & set(out)
    assert _process(gateway).exited and _process(gateway).termination_source == "thread.stop"
    [listed] = (await gateway.tool(lead, action="list"))["threads"]
    assert (listed["status"], listed["settle_after_run"]) == ("stopped", False)

    await gateway.deliver()
    assert not thread.follow_ups() and await gateway.update(lead) is None  # the lead did this itself
    assert (await _stop(gateway, lead, thread))["note"] == "Nothing was running or queued."


async def test_stopping_ends_a_running_follow_up_and_the_other_build(gateway, lead, thread):
    await thread.brief("build", gateway.starts("front", "back"))
    gateway.finish("front")
    thread.scripts.append(gateway.works_until_stopped(thread))
    await gateway.deliver(settle=False)
    await async_wait_until(lambda: len(thread.turns) == 2, what="the follow-up to start")

    out = await _stop(gateway, lead, thread)
    await thread.idle()
    assert out["status"] == "stopping" and [p["killed"] for p in out["stopped_background"]] == [True]
    assert [row.outcome for row in thread.follow_ups()] == ["interrupted"]
    await gateway.deliver()
    assert len(thread.turns) == 2 and await gateway.status(lead) == "stopped" and await gateway.update(lead) is None


async def test_stopping_takes_back_a_queued_follow_up_but_not_a_persons_turn(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    await thread.submit("how's it going?", script=gateway.works_until_stopped(thread))
    await async_wait_until(lambda: not thread.scripts, what="the person's turn to start")
    gateway.finish()
    await gateway.deliver(settle=False)

    out = await _stop(gateway, lead, thread)
    assert out["status"] == "running" and "The user's own turn" in out["note"] and "stopped_background" not in out
    assert [row.outcome for row in thread.follow_ups()] == ["cancelled"] and not thread.agent.interrupted.is_set()
    thread.agent.interrupt()
    await thread.idle()
    assert len(thread.turns) == 2 and await gateway.update(lead) is None


async def test_stopping_leaves_a_persons_own_job_alone(gateway, lead, thread):
    await thread.brief("build", gateway.starts("theirs"))
    await thread.submit("start mine", script=gateway.starts("mine"))
    await thread.idle()
    out = await _stop(gateway, lead, thread)
    assert [p["id"] for p in out["stopped_background"]] == gateway.process_ids[:1]
    assert not _process(gateway).exited


async def test_a_build_that_survives_a_stop_is_named_and_the_next_stop_ends_it(gateway, lead, thread, monkeypatch):
    await thread.brief("build", gateway.starts())
    with monkeypatch.context() as patched:
        patched.setattr(process_registry, "_terminate_host_pid", lambda *_: None)
        patched.setattr(process_registry, "_KILL_SETTLE_SECONDS", 0)
        out = await _stop(gateway, lead, thread)
    [stopped] = out["stopped_background"]
    assert stopped["killed"] is False and "still alive" in stopped["error"]
    assert gateway.process_id in out["warning"] and "Call thread stop again" in out["warning"]
    assert await gateway.status(lead) == "stopped" and not _process(gateway).exited
    assert not _process(gateway).notify_on_complete  # its watcher ends, so it cannot hold up an idle restart

    out = await _stop(gateway, lead, thread)
    assert out["stopped_background"][0]["killed"] is True and "warning" not in out
    await gateway.deliver()
    assert _process(gateway).exited and not thread.follow_ups() and await gateway.update(lead) is None


async def test_settling_when_done_waits_for_the_follow_up(gateway, lead, thread):
    async def settled():
        [listed] = (await gateway.tool(lead, action="list", include_settled=True))["threads"]
        return listed.get("settled", False)

    await thread.brief("build", gateway.starts())
    refused = await gateway.tool(lead, action="settle", thread_id=thread.id)
    assert refused["error"] == "thread_busy"
    armed = await gateway.tool(lead, action="settle", thread_id=thread.id, when_done=True)
    assert (armed["settled"], armed["settle_after_run"]) == (False, True) and not await settled()

    gateway.finish()
    await gateway.deliver()
    assert await settled()
    assert "started, I will" in await gateway.update(lead)  # settled is not silent: the lead still hears back


async def test_a_lost_build_leaves_the_thread_in_the_list(gateway, lead, thread):
    await thread.brief("build", gateway.starts())
    await gateway.tool(lead, action="settle", thread_id=thread.id, when_done=True)
    end_wait(gateway.homes["default"], "process:" + gateway.process_id, "lost")
    [listed] = (await gateway.tool(lead, action="list"))["threads"]
    assert listed["status"] == "done"
