"""A script job whose origin is a local chat, fired by a cron process that is not the gateway.

``hermes cron daemon`` (``HERMES_CRON_EXTERNAL_SERVICE=1``) owns no session, so the result is handed to
the gateway through the durable delivery queue, once per execution, and lands in the chat as a note.
"""
import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from cron import delivery_queue, jobs, scheduler, scheduler_delivery
from hermes_cli import gateway_runtime
from hermes_cli.gateway_runtime import GatewayDiscovery
from tests.waiting import wait_until


def _job(chat_id, **fields):
    return {"id": "j1", "name": "digest", "no_agent": True, "deliver": "origin", "execution_id": "run-1",
            "origin": {"platform": "local", "chat_id": chat_id}, **fields}


@pytest.mark.platforms("linux")
def test_script_result_reaches_the_local_chat_from_a_separate_cron_process(tmp_path, monkeypatch, model_peer, caplog):
    from hermes_cli.gateway_client import connect_gateway
    from tests.persistence_sqlite.core._fork_store import SessionDB

    home, user = tmp_path / "state", tmp_path / "user"
    foreign_home = home / "profiles" / "other"
    foreign_home.mkdir(mode=0o700, parents=True)
    (home / "scripts").mkdir()
    (home / "scripts" / "report.py").write_text("print('SCRIPT_RESULT')\n")
    user.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(user))
    model_url = f"http://127.0.0.1:{model_peer.server_port}/v1"
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False},
        "model": {"provider": "custom", "default": "local-wire-stub", "base_url": model_url}}))
    with SessionDB(foreign_home / "state.db") as db:
        db.create_session("foreign-chat", "cli")
    root = Path(__file__).resolve().parents[2]
    env = {k: os.environ[k] for k in ("PATH", "LANG", "TZ") if k in os.environ}
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), TMPDIR=str(tmp_path.parent.parent),
               PYTHONPATH=str(root), PYTHONUNBUFFERED="1", HERMES_CRON_EXTERNAL_SERVICE="1",
               OPENAI_API_KEY="loopback-only", OPENAI_BASE_URL=model_url)

    def endpoint():
        found = gateway_runtime.discover_gateway_endpoint(home, timeout=5)
        return found.endpoint if found.state == "ready" else None

    async def create_chat():
        async with connect_gateway(endpoint=endpoint()) as client:
            return (await client.rpc("session.create", request_id="chat", source="cli"))["session_id"]

    def notes(db_home, sid):
        with SessionDB(db_home / "state.db") as db:
            return [m for m in db.get_messages(sid) if "SCRIPT_RESULT" in str(m.get("content"))]

    def fire(chat_id):
        job = jobs.create_job(None, "every 1h", name="report", script="report.py", no_agent=True,
                              origin={"platform": "local", "chat_id": chat_id})
        assert scheduler.run_one_job(job)
        return job, jobs.get_job(job["id"])

    with (tmp_path / "gateway.log").open("w") as log, jobs.use_cron_store(home / "cron"):
        process = subprocess.Popen([sys.executable, "-m", "gateway.run"], cwd=root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_until(endpoint, timeout=90, what="disposable gateway readiness")
            chat = asyncio.run(create_chat())
            fired, stored = fire(chat)
            assert (stored["last_status"], stored["last_delivery_error"]) == ("ok", None)
            wait_until(lambda: notes(home, chat), timeout=45, what="the note in the chat")
            # The same execution delivered again is the same delivery.
            assert scheduler_delivery._deliver_result(dict(fired), "SCRIPT_RESULT") is None
            assert len(notes(home, chat)) == 1
            assert model_peer.requests == [], "a finished script result must not cost a model turn"

            with caplog.at_level(logging.WARNING, logger="cron"):
                _, refused = fire("foreign-chat")
            assert "foreign-chat" in refused["last_delivery_error"]
            assert any("foreign-chat" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
            assert notes(foreign_home, "foreign-chat") == []
            process.send_signal(signal.SIGINT)
            assert process.wait(timeout=45) == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def gateway(monkeypatch):
    """A discovered gateway in another process; ``take`` is what its drain does with a queued row."""
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                        lambda _home, *, timeout: GatewayDiscovery("ready", endpoint=object()))
    delivered, wait = [], delivery_queue.poll_until

    def drain_then_poll(predicate, _timeout, _interval):
        if gateway.running:
            delivery_queue.drain(lambda job, text, for_failure: (
                delivered.append((job, text, for_failure)), gateway.answer)[1])
        return wait(predicate, 0, 0)

    class gateway:
        running, answer = True, None

    gateway.delivered = delivered
    monkeypatch.setattr(delivery_queue, "poll_until", drain_then_poll)
    return gateway


def test_an_unreachable_gateway_keeps_the_failure_record_and_warns(monkeypatch, caplog):
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                        lambda _home, *, timeout: GatewayDiscovery("missing"))
    with caplog.at_level(logging.WARNING, logger="cron"):
        error = scheduler_delivery._deliver_result(_job("chat-1"), "RESULT")
    assert error == "local chat chat-1: no gateway in this process owns its session"
    assert [r.getMessage() for r in caplog.records if "chat-1" in r.getMessage()]
    assert not delivery_queue.queue_path().exists(), "nothing may arrive later under a recorded failure"


def test_each_local_target_and_the_failure_notice_are_separate_deliveries(gateway):
    job = _job("chat-1", deliver="origin,local:chat-2")
    assert scheduler_delivery._deliver_result(job, "RESULT") is None
    assert scheduler_delivery._deliver_result(job, "RESULT") is None
    assert scheduler_delivery._deliver_result(_job("chat-1"), "FAILED", for_failure=True) is None
    seen = [(j["origin"]["chat_id"], text, failed) for j, text, failed in gateway.delivered]
    assert seen == [("chat-1", "RESULT", False), ("chat-2", "RESULT", False), ("chat-1", "FAILED", True)]
    for queued, _text, failed in gateway.delivered:
        [target] = scheduler_delivery._resolve_delivery_targets(queued, for_failure=failed)
        assert (target["platform"], target["chat_id"]) == ("local", queued["origin"]["chat_id"])


@pytest.mark.parametrize("running, answer", [(True, "delivery refused"), (False, None)])
def test_a_refused_or_untaken_delivery_is_not_reported_as_delivered(gateway, caplog, running, answer):
    gateway.running, gateway.answer = running, answer
    with caplog.at_level(logging.WARNING, logger="cron.session_delivery"):
        error = scheduler_delivery._deliver_result(_job("chat-1"), "RESULT")
    assert error and "chat-1" in error
    assert any(error in r.getMessage() for r in caplog.records)


def test_a_drained_delivery_whose_owner_is_gone_is_not_queued_again(gateway):
    error = scheduler_delivery._deliver_result(_job("chat-1", _from_delivery_queue=True), "RESULT")
    assert error and "no gateway in this process" in error
    assert gateway.delivered == []
