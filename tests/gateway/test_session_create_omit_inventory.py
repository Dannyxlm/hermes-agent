"""Opening a chat that shows no banner must not wait for the banner.

Dec 25 2026: ``session.create`` committed a thread's row at once, then answered 46 s later (the client gives up
at 30) because it scanned every skill for a banner the thread tool never reads.
"""
from types import SimpleNamespace

import pytest

from tests.gateway.test_reconnect_inventory_reuse import _make_authority, _rpc


@pytest.mark.asyncio
async def test_a_create_without_the_banner_skips_only_the_banner(tmp_path, monkeypatch):
    from gateway import session_local_inventory, session_policy
    from gateway.session_controls import AuthorityConnection
    from tools import skills_tool

    scans, hooks = [], []
    real_catalog = skills_tool._skill_catalog
    monkeypatch.setattr(skills_tool, "_skill_catalog", lambda **k: (scans.append(1), real_catalog(**k))[1])
    real_inventory, real_hooks = session_local_inventory.session_inventory, session_policy.refresh_profile_hooks
    monkeypatch.setattr(session_local_inventory, "session_inventory",
                        lambda *a, **k: (scans.append(1), real_inventory(*a, **k))[1])
    monkeypatch.setattr(session_policy, "refresh_profile_hooks", lambda p: (hooks.append(1), real_hooks(p))[1])
    _home, store, _runner, authority = await _make_authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, SimpleNamespace(), {"user_id": "human"})
    try:
        assert "omit_inventory" in (await _rpc(connection, "runtime.describe"))["session_create"]["parameters"]
        asked = dict(source="tui", cwd=str(tmp_path), model="m-1", title="Named")
        light = await _rpc(connection, "session.create", request_id="r1", omit_inventory=True, **asked)
        assert scans == []
        assert hooks, "a new chat still brings the profile's shell hooks in step"
        assert (light["info"]["title"], light["info"]["model"], light["info"]["created"]) == ("Named", "m-1", True)
        assert "tools" not in light["info"]

        full = await _rpc(connection, "session.create", request_id="r2", source="tui", cwd=str(tmp_path))
        assert scans and "tools" in full["info"]
    finally:
        await connection.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_an_exact_retry_matches_whichever_answer_it_asks_for(tmp_path, monkeypatch):
    from gateway.session_controls import AuthorityConnection

    _home, store, _runner, authority = await _make_authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, SimpleNamespace(), {"user_id": "human"})
    try:
        asked = dict(request_id="same", source="tui", cwd=str(tmp_path))
        first = await _rpc(connection, "session.create", omit_inventory=True, **asked)
        again = await _rpc(connection, "session.create", **asked)
        assert first["session_id"] == again["session_id"]
        refused = await connection.dispatch({"id": 1, "method": "session.create",
                                             "params": {"source": "tui", "omit_inventory": "yes"}})
        assert refused["error"]["data"]["field"] == "omit_inventory"
    finally:
        await connection.close()
        store.close_all_db_handles()
