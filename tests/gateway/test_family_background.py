"""The canonical shared-owner /bg path creates a launch before starting its thread."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.session_controls import AuthorityConnection
from hermes_family import read_profile
from persistence_assembly import close_stores_under, store_location
from tests.gateway.test_local_source_labels import _authority


@pytest.mark.asyncio
async def test_shared_owner_background_records_bound_session_before_run(tmp_path, monkeypatch):
    from gateway import session_tui_side as side
    authority, _ = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': 'owner'})
    done, seen = threading.Event(), []

    def build(authority, policy, live, task_id, **kw):
        path = store_location(authority.persistence.scope)
        assert path is not None
        launches = read_profile("default", path).launches
        row, = [item for item in launches if item["child_session_id"] == task_id]
        seen.append(row)
        return SimpleNamespace(run_conversation=lambda **kw: {'completed': True, 'final_response': 'ok'}, close=lambda: done.set())

    monkeypatch.setattr(side, '_side_agent', build)
    try:
        created = await connection.dispatch({'id': 1, 'method': 'session.create',
                                             'params': dict(request_id='bg-parent', source='cli', cwd=str(tmp_path))})
        sid = created['result']['stored_session_id']
        spawned = await connection.dispatch({'id': 2, 'method': 'prompt.background',
                                             'params': {'session_id': sid, 'text': 'background task'}})
        assert 'result' in spawned, spawned
        assert await asyncio.to_thread(done.wait, 5), seen
        task = spawned['result']['task_id']
        assert seen[0]['launcher_session_id'] == sid
        assert seen[0]['child_session_id'] == task
        assert seen[0]['kind'] == 'background'
        assert seen[0]['title'] == 'background task'
        child = authority.persistence.sessions.get(task)
        assert child is not None and child.parent_session_id is None
    finally:
        await connection.close()
        close_stores_under(authority.persistence.scope.profile_dir)
