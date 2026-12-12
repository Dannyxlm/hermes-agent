"""Install the projection journal only through an explicitly writable file handle."""

from contextlib import closing
import sqlite3

import pytest

from persistence import PermanentStoreError
from persistence.core.admin import AdminUnsupported
from persistence.sqlite._session_changes import SESSION_SIGNATURE_FIELDS, journal_available
from persistence_assembly import open_store_admin


def test_existing_store_journal_install_preserves_rows_and_respects_read_only(tmp_path):
    path = tmp_path / "snapshot #1.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE sessions (" + ", ".join(SESSION_SIGNATURE_FIELDS) + ")")
        writer.execute("INSERT INTO sessions(id, title) VALUES ('one', 'unchanged')")
        writer.commit()
        reader = open_store_admin(path)
        assert not isinstance(reader, AdminUnsupported)
        with pytest.raises(PermanentStoreError):
            reader.ensure_session_change_journal()
        assert not journal_available(writer)
        admin = open_store_admin(path, read_only=False)
        assert not isinstance(admin, AdminUnsupported)
        assert admin.ensure_session_change_journal()
        assert journal_available(writer)
        assert admin.ensure_session_change_journal()
        assert writer.execute("SELECT id,title FROM sessions").fetchall() == [("one", "unchanged")]
        writer.execute("UPDATE sessions SET title='edited'")
        assert writer.execute("SELECT session_id FROM session_projection_changes").fetchall() == [("one",)]
