"""The dashboard and native Files tab read the same live workspace counts."""

import contextlib
import sqlite3

from plugins.cloudseed_mobile.dashboard.plugin_api import deliverable_store
from tests.plugins.cloudseed_mobile.test_wave2_files_overhaul import _seed_store
from tests.plugins.cloudseed_mobile.test_workspace_files import setup_root
from tests.plugins.test_cloudseed_mobile import P, client as _client

client = _client


def test_workspace_http_counts_observe_visibility_during_pending_scan(client):
    browser, home = client
    root, wid = setup_root(browser, home)
    _seed_store(home, root, 3)
    with contextlib.closing(sqlite3.connect(home / 'state.db', isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("ALTER TABLE sessions ADD COLUMN hidden INTEGER DEFAULT 0")
        index = deliverable_store('default', files_index=True)
        index.refresh(max_sessions=50)

        def visible():
            response = browser.get(P + '/workspaces', params={'profile': 'default'})
            assert response.status_code == 200
            return {entry['id']: entry['indexed_item_count'] for entry in response.json()['items']}

        assert visible()[wid] == 3
        writer.execute("UPDATE sessions SET title='changed' WHERE id='1'")
        assert index.snapshot()['refresh_pending']
        assert visible()[wid] == 3
        writer.execute("UPDATE sessions SET hidden=1 WHERE id='0'")
        assert visible()[wid] == 2
        writer.execute("UPDATE sessions SET archived=1 WHERE id='1'")
        assert visible()[wid] == 1
        writer.execute("DELETE FROM sessions WHERE id='2'")
        assert visible()[wid] == 0
        writer.execute('UPDATE sessions SET archived=0,hidden=0')
        assert visible()[wid] == 2
        root.rename(root.with_name('NewWorkspace'))
        assert wid not in visible()
