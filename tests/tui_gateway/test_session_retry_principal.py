"""Retry identity is narrower than row ownership."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tui_gateway import server


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_idempotency_keys", {})
    for name in ("_register_session_cwd", "_schedule_agent_build", "_schedule_session_cap_enforcement",
                 "_enable_gateway_prompts", "_seed_row", "_invalidate_gateway_caches"):
        monkeypatch.setattr(server, name, lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_create_info", lambda *a: {})


def _create(identity, *, seeded=False):
    params = {"source": "desktop", "idempotency_key": "fixture"}
    if seeded:
        params["messages"] = [{"role": "user", "content": "synthetic turn"}]
    transport = SimpleNamespace(auth_identity=identity)
    frame = {"id": "fixture", "method": "session.create", "params": params}
    reply = server.dispatch(frame, transport, on_caller_thread=True)
    assert reply is not None and "result" in reply
    return reply["result"]


@pytest.mark.parametrize("different", [{"user_id": "two"}, {"issuer": "two"}, {"provider": "two"}, None])
def test_retry_is_per_verified_caller_even_on_one_machine_owner(isolated, different):
    first = {"provider": "basic", "issuer": "one", "user_id": "one"}
    a = _create(first, seeded=True)
    b = _create({**first, **different} if different is not None else None)
    assert not b["messages"]
    assert a["session_id"] != b["session_id"]
    if different is not None:
        assert server._sessions[a["session_id"]]["auth_user_id"] == server._sessions[b["session_id"]]["auth_user_id"]
    assert _create(dict(first))["session_id"] == a["session_id"]
    assert len(server._sessions) == 2


def test_saved_branch_receipt_belongs_to_its_original_login(isolated):
    first = {"provider": "basic", "issuer": "one", "user_id": "one"}
    _create(first)
    (key, (_, ts)), = server._idempotency_keys.items()
    server._idempotency_keys[key] = (server._SavedBranch("saved"), ts)
    assert _create({**first, "user_id": "two"})["stored_session_id"] != "saved"
    frame = {"id": "retry", "method": "session.create", "params": {"idempotency_key": "fixture"}}
    reply = server.dispatch(frame, SimpleNamespace(auth_identity=first), on_caller_thread=True)
    assert reply is not None and "error" in reply
    assert reply["error"]["data"]["stored_session_id"] == "saved"


def test_a_different_login_can_create_while_first_login_seeds(isolated, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    first = {"provider": "basic", "user_id": "one"}
    second = {"provider": "basic", "user_id": "two"}

    def hold_seed(*args, **kwargs):
        entered.set()
        assert release.wait(8)

    monkeypatch.setattr(server, "_seed_row", hold_seed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(_create, first, seeded=True)
        try:
            assert entered.wait(4)
            right = pool.submit(_create, second).result(timeout=4)
            assert not right["messages"]
        finally:
            release.set()
        assert left.result(timeout=4)["session_id"] != right["session_id"]
