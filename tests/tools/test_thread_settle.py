"""U4 tests: thread_tool real settle (operation='sidebar'), revision-keyed request_id, when_done & list state."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_contract import SessionRef
from gateway.session_controls import AuthorityConnection
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import (
    claim_session_input,
    settle_session_input,
)
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence_assembly import open_persistence, profile_scope
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.persistence_sqlite.core._fork_runtime import admit_session_input
from tests.persistence_sqlite.core._fork_store import SessionDB


@pytest.fixture
def owner_env(tmp_path, monkeypatch):
    from tools import thread_tool as tool

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(tool.ts, "homes", lambda: {"default": home})
    monkeypatch.setattr(tool.ts, "profile_of", lambda path: "default")
    monkeypatch.setattr(tool, "_config", dict)
    db = SessionDB(home / "state.db")
    subject = host_owner_subject()
    db.create_session("parent", "tui", user_id=subject)
    runner = SimpleNamespace(_draining=False, _cached_agent_for=lambda route: None)
    handle = storage_handle(home)
    authority = SessionAuthority(
        runner,
        profile_id=str(home),
        instance_id="test-owner",
        persistence=handle,
        epoch=begin_runtime_epoch(db, instance_id="test-owner"),
    )
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    transport = SimpleNamespace(write=lambda frame: None)
    connection = AuthorityConnection(authority, transport, {"user_id": subject})
    env = SimpleNamespace(
        home=home,
        db=db,
        authority=authority,
        connection=connection,
        subject=subject,
        calls=[],
    )

    async def rpc(method, **params):
        env.calls.append((method, params))
        if method == "session.resume":
            ref = SessionRef(str(home), params["session_id"])
            snapshot = await authority.attach(connection.actor, ref, history=False)
            connection.subscriptions[ref.session_id] = snapshot.subscription_id
            handle = snapshot.handle
            reply = {
                "result": {
                    "session_id": ref.session_id,
                    "revision": handle.revision,
                    "running": handle.execution_state == "running",
                    "execution_generation": handle.execution_generation,
                }
            }
        else:
            reply = await connection.dispatch({"id": len(env.calls), "method": method, "params": params})
        if "error" in reply:
            from hermes_cli.gateway_client import GatewayRPCError

            err = reply["error"]
            raise GatewayRPCError(err["message"], code=err["code"], data=err.get("data"))
        return reply["result"]

    async def with_owner(home_, subject_, fn):
        assert home_ == home and subject_ == subject
        return await fn(SimpleNamespace(rpc=rpc))

    monkeypatch.setattr(tool, "_with_owner", with_owner)
    try:
        yield env
    finally:
        handle.close()
        db.close()


def _add_thread(env, sid: str = "worker-1", *, launcher: str = "parent"):
    env.db.create_session(sid, "tui", user_id=env.subject)
    env.db.record_launch(
        launch_id="thread:" + sid,
        kind="lane",
        launcher_profile="default",
        launcher_session_id=launcher,
        child_profile="default",
    )
    env.db.bind_launch("thread:" + sid, child_session_id=sid)
    source = SimpleNamespace(platform=None, user_id=env.subject, chat_id=sid)
    env.authority.sessions[sid] = LiveSession(source, sid + "-route")


def _call(**args) -> dict:
    from tools.registry import registry

    return json.loads(registry.dispatch("thread", args, session_id="parent"))


def test_thread_settle_sets_settled_not_archived_and_re_settles_after_reopen(owner_env):
    """thread(action='settle') uses sidebar settle (settled=1, archived=0), follow-up reopens,
    and settling a second time uses a new revision-keyed request_id with no admission_conflict."""
    env = owner_env
    _add_thread(env, "worker-1")

    res1 = _call(action="settle", thread_id="worker-1")
    assert res1["success"] is True, res1
    assert res1["settled"] is True
    assert res1["settle_after_run"] is False
    assert "Family" in res1["note"]

    mutate_calls = [params for method, params in env.calls if method == "session.mutate"]
    assert len(mutate_calls) == 1
    assert mutate_calls[0]["operation"] == "sidebar"
    assert mutate_calls[0]["payload"] == {"settled": True}
    req_id_1 = mutate_calls[0]["request_id"]
    assert req_id_1.startswith("thread-settle-")

    with open_persistence(profile_scope(home=env.home)) as store:
        rec = store.sessions.get("worker-1")
        assert rec is not None
        assert rec.settled is True
        assert rec.archived is False

    # Hidden from default list, visible with include_settled=True carrying settled=True
    assert _call(action="list")["threads"] == []
    listed = _call(action="list", include_settled=True)["threads"]
    assert len(listed) == 1
    assert listed[0]["thread_id"] == "worker-1"
    assert listed[0]["settled"] is True
    assert listed[0]["settle_after_run"] is False
    assert listed[0]["archived"] is False

    # Follow-up admission auto-unsettles the thread
    adm = admit_session_input(
        env.db,
        epoch=env.authority.epoch,
        principal_id=env.subject,
        session_id="worker-1",
        request_id="thread-followup-1",
        payload={"text": "one more check"},
        intent="queue",
    )
    claimed = claim_session_input(env.db, epoch=env.authority.epoch, session_id="worker-1")
    assert isinstance(claimed, dict) and claimed["admission_id"] == adm["admission_id"]
    settle_session_input(
        env.db,
        epoch=env.authority.epoch,
        admission_id=claimed["admission_id"],
        generation=claimed["generation"],
        outcome="completed",
    )

    with open_persistence(profile_scope(home=env.home)) as store:
        rec_reopened = store.sessions.get("worker-1")
        assert rec_reopened is not None
        assert rec_reopened.settled is False

    # Settling a second time succeeds cleanly with a fresh revision-keyed request_id (no conflict!)
    res2 = _call(action="settle", thread_id="worker-1")
    assert res2["success"] is True, res2
    assert res2["settled"] is True
    mutate_calls_2 = [params for method, params in env.calls if method == "session.mutate"]
    assert len(mutate_calls_2) == 2
    req_id_2 = mutate_calls_2[1]["request_id"]
    assert req_id_2 != req_id_1
    assert req_id_2.startswith("thread-settle-")

    with open_persistence(profile_scope(home=env.home)) as store:
        rec_again = store.sessions.get("worker-1")
        assert rec_again is not None
        assert rec_again.settled is True
        assert rec_again.archived is False


def test_thread_settle_when_done_arms_running_worker_and_settles_on_clean_completion(owner_env):
    """Running worker refuses settle without when_done, arms settle_after_run with when_done=True,
    exposes settle_after_run=True in list, and settles automatically on clean completion."""
    env = owner_env
    _add_thread(env, "worker-run")
    admit_session_input(
        env.db,
        epoch=env.authority.epoch,
        principal_id=env.subject,
        session_id="worker-run",
        request_id="thread-run-1",
        payload={"text": "analyze"},
        intent="queue",
    )
    claimed = claim_session_input(env.db, epoch=env.authority.epoch, session_id="worker-run")
    assert isinstance(claimed, dict)
    env.authority._stamp_claim(SessionRef(str(env.home), "worker-run"), env.authority.sessions["worker-run"], claimed)

    # Without when_done: refuses with thread_busy
    busy = _call(action="settle", thread_id="worker-run")
    assert busy["success"] is False
    assert busy["error"] == "thread_busy"

    # With when_done=True: yields past thread_busy and arms settle_after_run
    armed = _call(action="settle", thread_id="worker-run", when_done=True)
    assert armed["success"] is True, armed
    assert armed["settled"] is False
    assert armed["settle_after_run"] is True

    mutate_calls = [params for method, params in env.calls if method == "session.mutate"]
    assert mutate_calls[-1]["operation"] == "sidebar"
    assert mutate_calls[-1]["payload"] == {"when_done": True}
    assert mutate_calls[-1]["request_id"].startswith("thread-settle-when-done-")

    # List exposes settle_after_run=True while still active (not yet settled)
    listed = _call(action="list")["threads"]
    assert len(listed) == 1
    assert listed[0]["thread_id"] == "worker-run"
    assert listed[0]["settled"] is False
    assert listed[0]["settle_after_run"] is True

    # Clean completion auto-settles the thread and clears settle_after_run
    settle_session_input(
        env.db,
        epoch=env.authority.epoch,
        admission_id=claimed["admission_id"],
        generation=claimed["generation"],
        outcome="completed",
    )
    env.authority.executing.pop("worker-run", None)

    with open_persistence(profile_scope(home=env.home)) as store:
        rec = store.sessions.get("worker-run")
        assert rec is not None
        assert rec.settled is True
        assert rec.settle_after_run is None
        assert rec.archived is False


def test_thread_settle_when_done_on_idle_thread_settles_immediately(owner_env):
    """when_done=True on an already-idle thread settles immediately instead of arming."""
    env = owner_env
    _add_thread(env, "worker-idle")
    res = _call(action="settle", thread_id="worker-idle", when_done=True)
    assert res["success"] is True, res
    assert res["settled"] is True
    assert res["settle_after_run"] is False
    with open_persistence(profile_scope(home=env.home)) as store:
        rec = store.sessions.get("worker-idle")
        assert rec is not None
        assert rec.settled is True
        assert rec.settle_after_run is None


@pytest.mark.parametrize("when_done", [False, True])
def test_settling_an_archived_thread_succeeds_without_asking_the_owner(owner_env, when_done):
    """Archived is already out of the chat list, and the owner refuses to settle an archived chat, so the tool
    says so instead of failing. One that still works stays busy, ``when_done`` or not: nothing could be armed, and
    its turn may bring it back into the list."""
    env = owner_env
    _add_thread(env, "worker-gone")
    with open_persistence(profile_scope(home=env.home)) as store:
        assert store.sessions.set_archived("worker-gone", True)

    res = _call(action="settle", thread_id="worker-gone", when_done=when_done)
    assert res["success"] is True, res
    assert (res["archived"], res["settled"], res["settle_after_run"]) == (True, False, False)
    assert "archived" in res["note"]
    assert env.calls == []

    with open_persistence(profile_scope(home=env.home)) as store:
        rec = store.sessions.get("worker-gone")
        assert rec is not None
        assert (rec.archived, rec.settled) == (True, False)

    admit_session_input(
        env.db,
        epoch=env.authority.epoch,
        principal_id=env.subject,
        session_id="worker-gone",
        request_id="thread-late",
        payload={"text": "still going"},
        intent="queue",
    )
    busy = _call(action="settle", thread_id="worker-gone", when_done=when_done)
    assert busy["error"] == "thread_busy" and "archived" in busy["message"], busy
    assert env.calls == []


@pytest.mark.parametrize("others", [(), ("wake",), ("wake", "dannys")])
def test_stopping_a_paused_thread_never_runs_what_the_lead_queued_and_says_what_else_will(owner_env, monkeypatch, others):
    """Clearing the turn a restart cut off lets the queue move, so the lead's queued messages are withdrawn first:
    otherwise the oldest one starts, days late. Turns the lead didn't send are not its to withdraw; they run next,
    so the thread is not reported idle."""
    env = owner_env
    _add_thread(env, "worker-cut")
    for name in ("thread-cut", "thread-stale-1", *others, "thread-stale-2"):
        admit_session_input(
            env.db,
            epoch=env.authority.epoch,
            principal_id=env.subject,
            session_id="worker-cut",
            request_id=name,
            payload={"text": name},
            intent="queue",
        )
    cut = claim_session_input(env.db, epoch=env.authority.epoch, session_id="worker-cut")
    assert isinstance(cut, dict)
    env.db._write_sql("UPDATE session_admissions SET status='unknown' WHERE admission_id=?", (cut["admission_id"],))

    ran = []

    def drain(ref):  # what the owner does whenever the queue may move: claim its head, or stay paused behind it
        try:
            claimed = claim_session_input(env.db, epoch=env.authority.epoch, session_id=ref.session_id)
        except AuthorityRefusal as exc:
            assert exc.reason == "unknown_execution"
            return
        if isinstance(claimed, dict):
            ran.append(claimed["request_id"])

    monkeypatch.setattr(env.authority, "_schedule", drain)
    stopped = _call(action="stop", thread_id="worker-cut")
    assert stopped["success"] is True, stopped
    assert ran == list(others[:1])
    assert stopped["cleared_paused"] == [cut["admission_id"]]
    assert len(stopped["cancelled_queued"]) == 2

    settled = _call(action="settle", thread_id="worker-cut")
    if others:
        assert stopped["status"] == "queued" and stopped["note"].startswith(f"{len(others)} queued turn"), stopped
        assert settled["error"] == "thread_busy", settled
    else:
        assert stopped["status"] == "idle" and "note" not in stopped, stopped
        assert settled["success"] is True and settled["settled"] is True, settled
