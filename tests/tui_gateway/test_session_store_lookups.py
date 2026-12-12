"""Keep one profile handle and preserve the fork's precise session lookup semantics."""
import pytest

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_admission, seed_session
from tui_gateway import methods_session, server, session_lifecycle


def _bound(fn):
    # The gateway rebuilds each handler with server globals when binding a split module.
    handler = vars(server)[fn.__name__]
    assert handler.__code__ is fn.__code__ and handler.__globals__ is vars(server)
    return handler


def test_birth_tracking_never_moves_an_existing_watermark(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "new", "desktop")
        assert store.sessions.get("new").last_read_at is None
        store.sessions.track_read_from_birth("new")
        assert store.sessions.get("new").last_read_at == 0
        store.sessions.set_read("new")
        stamp = store.sessions.get("new").last_read_at
        assert stamp > 0
        store.sessions.track_read_from_birth("new")
        assert store.sessions.get("new").last_read_at == stamp


def test_strict_resume_rejects_ambiguous_registry_even_if_other_row_archived(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "root", "desktop", title="Bot Chat")
        seed_session(store, "other", "desktop", archived=True)
        assert _bound(methods_session._mobile_resume_identity)(store, "root")[0]["id"] == "root"
        # Simulate a legacy database with conflicting titles and no unique index.
        def duplicate(conn):
            conn.execute("DROP INDEX idx_sessions_title_unique")
            conn.execute("UPDATE sessions SET title='Bot Chat' WHERE id='other'")
        raw_holder(store)._execute_write(duplicate)
        with pytest.raises(ValueError, match="identity mismatch"):
            _bound(methods_session._mobile_resume_identity)(store, "root")


def test_legacy_barrier_preserves_unknown_admission_receipt(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "chat", "desktop")
        receipt = seed_admission(store, "chat", "first", status="unknown")
        assert _bound(session_lifecycle._prioritized_ledger_status)(store, "chat") == ("unknown", receipt)
        assert _bound(session_lifecycle._prioritized_ledger_status)(store, "unused") == (None, None)


def test_legacy_barrier_prefers_registered_worker_without_changing_generic_read(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "chat", "desktop")
        epoch = store.runtime.begin_epoch(instance_id="owner")
        store.worker_executions.register(epoch=epoch, execution_id="child", session_id="chat",
                                         generation=0, kind="child", adoption_secret="fixture")
        store.admissions.admit(epoch=epoch, principal_id="owner", session_id="chat",
                               request_id="first", payload={"text": "queued"})
        assert store.runtime.pending_ledger_status("chat") == "queued"
        assert _bound(session_lifecycle._prioritized_ledger_status)(store, "chat") == ("registered", None)
