"""One desktop gateway, two profiles sharing a working directory and a client retry key."""

import contextlib
from types import SimpleNamespace

import pytest

from hermes_cli import projects_db, sqlite_safe_read
from hermes_constants import get_hermes_home
from tui_gateway import server


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    launch, cwd = tmp_path / ".hermes", tmp_path / "workspace"
    worker = launch / "profiles" / "worker"
    worker.mkdir(parents=True)
    cwd.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr(server, "_hermes_home", launch)
    monkeypatch.setattr(server, "_served_profile_homes", {worker})
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_idempotency_keys", {})
    monkeypatch.setattr(server.git_probe, "branch", lambda _: "")
    monkeypatch.setattr(server, "_session_default_route", lambda _: ("test-model", ""))
    for name in ("_register_session_cwd", "_schedule_agent_build", "_schedule_session_cap_enforcement",
                 "_enable_gateway_prompts", "_seed_branch_row", "_seed_row", "_invalidate_gateway_caches"):
        monkeypatch.setattr(server, name, lambda *args, **kwargs: None)
    try:
        with projects_db.connect_closing() as db, projects_db.connect_closing() as worker_db:
            projects_db.create_project(db, name="Launch project", folders=[str(cwd)])
            worker_id = projects_db.create_project(
                worker_db, name="Worker project", folders=[str(cwd)], profile="worker")
            yield {"source": "desktop", "cwd": str(cwd), "idempotency_key": "same"}, worker_db, worker_id
        assert get_hermes_home() == launch
    finally:
        sqlite_safe_read.close_data_version_probes_under(tmp_path)


def _request(method, **params):
    response = server.handle_request({"id": "one", "method": method, "params": params})
    assert "result" in response, response
    return response["result"]


def test_worker_create_and_retry_see_current_worker_project(workspace):
    params, writer, project = workspace
    first = _request("session.create", **params, profile="worker")
    assert first["info"]["project"]["name"] == "Worker project"
    assert projects_db.update_project(writer, project, name="Renamed", profile="worker")
    second = _request("session.create", **params, profile="worker")
    assert second["session_id"] == first["session_id"]
    assert second["info"]["project"]["name"] == "Renamed"


def test_create_key_cannot_return_another_profiles_transcript(workspace):
    params, _, _ = workspace
    launch = _request("session.create", **params, messages=[{"role": "user", "content": "launch only"}])
    worker = _request("session.create", **params, profile="worker")
    assert worker["messages"] == []
    assert worker["session_id"] != launch["session_id"]
    assert worker["stored_session_id"] != launch["stored_session_id"]
    assert _request("session.create", **params, profile="default")["session_id"] == launch["session_id"]
    assert _request("session.create", **params, profile="worker")["session_id"] == worker["session_id"]
    assert len(server._sessions) == 2


def test_stored_branch_and_seeded_create_retries_share_only_the_same_owner_and_parent(workspace, monkeypatch):
    params, _, _ = workspace
    seed = [{"role": "user", "content": "fixture"}]
    row = SimpleNamespace(as_openai_message=lambda: seed[0])
    messages = SimpleNamespace(read_resume_conversations=lambda _: SimpleNamespace(display=[row]))
    monkeypatch.setattr(server, "_profile_db", lambda _: contextlib.nullcontext(SimpleNamespace(messages=messages)))
    monkeypatch.setattr(server, "_persistence_for", contextlib.nullcontext)
    launch = _request("session.branch_stored", **params, parent_session_id="p")
    worker = _request("session.branch_stored", **params, parent_session_id="p", profile="worker")
    assert launch["session_id"] != worker["session_id"]
    assert worker["messages_omitted"] and "messages" not in worker
    assert worker["info"]["project"]["name"] == "Worker project"
    retry = _request("session.create", **params, parent_session_id="p", profile="worker", messages=seed)
    assert retry["session_id"] == worker["session_id"]
    other = _request("session.branch_stored", **params, parent_session_id="q", profile="worker")
    assert other["session_id"] != worker["session_id"]


def test_live_branch_retry_is_scoped_to_parent_home(workspace, monkeypatch):
    params, _, _ = workspace
    history = [{"role": "user", "content": "fixture"}]
    monkeypatch.setattr(server, "_session_db", lambda _: contextlib.nullcontext(object()))
    monkeypatch.setattr(server, "_branch_source_history", lambda *args: history)
    monkeypatch.setattr(server, "_persist_branch", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_session_control_info", lambda _: {})
    monkeypatch.setattr(server, "_session_live_title", lambda *_: "branch")

    def build(parent, sid, key, history, source):
        agent = SimpleNamespace(model="test-model", session_id=key)
        server._sessions[sid] = {**parent, "agent": agent, "session_key": key,
                                 "parent_session_id": parent["session_key"], "history": history}
        return agent

    monkeypatch.setattr(server, "_build_branch_agent", build)
    args = {"idempotency_key": params["idempotency_key"], "name": "branch"}
    launch = {"session_key": "shared", "source": "desktop", "cwd": params["cwd"]}
    worker = {**launch, "profile_home": str(server._profile_home("worker"))}
    first = server._branch_live("a", args, launch)["result"]
    second = server._branch_live("b", args, worker, omit_messages=True)["result"]
    assert first["session_id"] != second["session_id"]
    assert second["messages_omitted"] and "messages" not in second
    retry = server._branch_live("c", args, worker)["result"]
    assert retry["session_id"] == second["session_id"]
    assert first["info"]["project"]["name"] == "Launch project"
    assert second["info"]["project"]["name"] == retry["info"]["project"]["name"] == "Worker project"
