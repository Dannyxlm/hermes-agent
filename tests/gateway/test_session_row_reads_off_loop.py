"""Async handlers read a session's row off the event loop.

``SessionRepository.get`` on the loop thread froze every session, socket and Stop for as long as a slow
read or an exhausted read pool took. Each row drives one real handler while the read of its session
refuses to finish until the loop has run another callback, so a read on the loop fails, not merely slows.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionStore
from gateway.session_authority import LiveSession, SessionAuthority
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.fixture
def reads(monkeypatch):
    """Arm with ``reads.watch(loop)``; ``reads.on_loop`` / ``reads.off_loop`` list the ids read since."""
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    real = SQLiteSessionRepository.get
    seen = SimpleNamespace(on_loop=[], off_loop=[], loop=None, thread=None)

    def watch():
        seen.loop, seen.thread = asyncio.get_running_loop(), threading.get_ident()

    def get(self, session_id):
        if seen.loop is not None:
            if threading.get_ident() == seen.thread:
                seen.on_loop.append(session_id)
            else:
                ticked = threading.Event()
                seen.loop.call_soon_threadsafe(ticked.set)
                assert ticked.wait(10), "the event loop was blocked during the read"
                seen.off_loop.append(session_id)
        return real(self, session_id)
    monkeypatch.setattr(SQLiteSessionRepository, "get", get)
    seen.watch = watch
    return seen


@pytest.fixture
def authority(tmp_path):
    store = storage_handle(tmp_path)
    runner = SimpleNamespace(_draining=False, adapters={},
                             session_store=SessionStore(tmp_path / "sessions", GatewayConfig()))
    owner = SessionAuthority(runner, profile_id=str(tmp_path), instance_id="test", persistence=store,
                             epoch=store.runtime.begin_epoch(instance_id="test"))
    runner.session_authority = owner
    yield owner
    store.close()


@pytest.mark.asyncio
async def test_a_new_cron_fire_reads_no_row_on_the_loop(authority, reads, tmp_path, monkeypatch):
    from cron import jobs
    from gateway import run, session_cron
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(run, "_load_gateway_config", lambda: {"model": {}, "platform_toolsets": {"cli": []}})
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    with jobs.use_cron_store(tmp_path / "cron"):
        job = jobs.create_job(prompt="report", schedule="every 1h", deliver="local", model="fixture")
        params = {"job_id": job["id"], "request_id": "fire", "extra_prompt": None}
        reads.watch()
        first = await session_cron.operation(authority, "submit", dict(params))
        assert first["session_id"] in reads.off_loop
        assert reads.on_loop == []
        # The exact retry finds the row and resumes the same fire.
        assert await session_cron.operation(authority, "submit", dict(params)) == first


@pytest.mark.asyncio
async def test_a_turn_reads_its_owner_row_off_the_loop(authority, reads, monkeypatch):
    from gateway.run_turn import GatewayTurnMixin
    seed_session(authority.persistence, "chat", "cli")
    source = SimpleNamespace(platform=Platform.LOCAL, chat_id="chat", user_id="u")
    authority.sessions["chat"] = LiveSession(source, "route")
    built = {}

    class Built(Exception):
        pass

    def build(*_args, **kwargs):
        built.update(kwargs)
        raise Built
    runner = authority.runner
    runner._get_proxy_url = lambda: None
    runner._run_agent_display_settings = lambda _source: None
    runner._run_agent_build_turn_context = build
    reads.watch()
    with pytest.raises(Built):
        await GatewayTurnMixin._run_agent_inner(
            runner, message="hi", context_prompt="", history=[], source=source, session_id="chat")
    assert built["approval_owner"] == (authority, "chat", 0)
    assert (reads.on_loop, reads.off_loop) == ([], ["chat"])


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [None, "client-chosen"])
async def test_session_create_probes_its_id_off_the_loop(reads, tmp_path, monkeypatch, request_id):
    from tests.gateway.test_owner_loop_writes_class import _owner
    from tests.gateway.test_owner_loop_writes_create_api import _handle
    monkeypatch.chdir(tmp_path)  # the owner's profile id is symbolic: a relative home
    store, _authority, owner = _owner(tmp_path, monkeypatch, _handle)
    params = {"source": "cli", "cwd": str(tmp_path), "model": "frozen", "toolsets": []}
    if request_id is not None:
        params["request_id"] = request_id
    staged = []
    from gateway import session_local
    real = session_local.stage_local_session

    def stage(*args, **kwargs):
        before = len(reads.on_loop)
        result = real(*args, **kwargs)
        staged.append(reads.on_loop[before:])
        return result
    monkeypatch.setattr(session_local, "stage_local_session", stage)
    reads.watch()
    try:
        async with asyncio.timeout(30):
            reply = await owner.dispatch({"id": 1, "method": "session.create", "params": dict(params)})
            assert "result" in reply, reply
            assert staged == [[]], "staging a new session read its row on the loop"
            if request_id is not None:  # an exact retry still resumes the stored session
                again = await owner.dispatch({"id": 2, "method": "session.create", "params": dict(params)})
                assert again["result"]["session_id"] == reply["result"]["session_id"]
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_hygiene_reads_the_persisted_anchor_off_the_loop(monkeypatch):
    from agent import usage_anchor
    from gateway.run_turn_hygiene import GatewayTurnHygieneMixin
    threads = []

    async def context_length(*_args, **_kwargs):
        return 100_000

    def anchor(*_args, **_kwargs):
        threads.append(threading.get_ident())
        return 1234
    monkeypatch.setattr("agent.model_metadata.get_model_context_length_async", context_length)
    monkeypatch.setattr(usage_anchor, "persisted_anchor_tokens", anchor)
    settings = SimpleNamespace(model="m", base_url="", api_key="", config_context_length=None, provider="",
                               threshold_pct=0.5, hard_msg_limit=5000)
    runner = SimpleNamespace(persistence=object(), _HygienePlan=GatewayTurnHygieneMixin._HygienePlan)
    plan = await GatewayTurnHygieneMixin._hmwa_hygiene_plan(
        runner, settings, [], SimpleNamespace(last_prompt_tokens=0, session_id="s"), "key")
    assert plan.approx_tokens == 1234
    assert threads and threading.get_ident() not in threads


@pytest.mark.asyncio
async def test_mutation_snapshot_reads_the_row_off_the_loop(authority, reads, monkeypatch):
    from hermes_cli import web_server_sessions
    from hermes_cli.web_routers.sessions import get_session_mutation_snapshot
    seed_session(authority.persistence, "chat", "cli")
    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", lambda request, profile: (authority, None))
    reads.watch()
    assert (await get_session_mutation_snapshot("chat", None))["exists"] is True
    assert (reads.on_loop, reads.off_loop) == ([], ["chat"])


@pytest.mark.asyncio
async def test_a_completion_reads_whether_its_chat_was_closed_off_the_loop(authority, reads, monkeypatch):
    from gateway import session_completion_notes as notes
    seed_session(authority.persistence, "chat", "cli")
    authority.sessions["chat"] = LiveSession(SimpleNamespace(platform=Platform.LOCAL, user_id="u"), "route")
    reopened = []

    async def reopen(_authority, ref):
        reopened.append(ref.session_id)
    monkeypatch.setattr(notes, "reopen_for_turn", reopen)
    monkeypatch.setattr(notes, "_noted_descriptor", lambda row: {"identity": "async_delegation:1", "resumes_parent": True})
    reads.watch()
    assert await notes.note_if_unviewed(authority, SimpleNamespace(session_id="chat"), {"payload": {}}) is None
    assert reopened == ["chat"], "an open chat's completion resumes its parent as a turn"
    assert (reads.on_loop, reads.off_loop) == ([], ["chat"])
