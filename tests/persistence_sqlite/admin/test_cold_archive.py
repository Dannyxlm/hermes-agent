"""Physical archive maintenance must respect existing holders and the admin's write boundary."""

import pytest

from hermes_cli.sessions_archive_cold import export_and_compact_cold_archive
from hermes_cli.sqlite_safe_read import connect_tracked
from persistence.core.admin import StoreAdmin
from persistence_assembly import open_store_admin
from persistence import PermanentStoreError


def test_read_only_admin_rejects_live_compaction(tmp_path):
    store = open_store_admin(tmp_path / "state.db")
    assert isinstance(store, StoreAdmin)
    with pytest.raises(PermanentStoreError, match="writable"):
        store.export_and_compact_cold_archive(offline=True, archive_out=tmp_path / "out.db")
    assert not (tmp_path / "state.db").exists()


def test_offline_export_refuses_live_in_process_reader(tmp_path):
    db = tmp_path / "state.db"
    reader = connect_tracked(db)
    try:
        with pytest.raises(RuntimeError, match="active process"):
            export_and_compact_cold_archive(db, archive_out=tmp_path / "out.db", offline=True)
        assert not (tmp_path / "out.db").exists()
        assert not (tmp_path / "out.pre-backup.db").exists()
    finally:
        reader.close()
