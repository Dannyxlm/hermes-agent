"""Callers keep the same store handle and profile across optional provenance writes."""

from hermes_state import SessionDB
from hermes_state_background import finish_background, reserve_background
from persistence import SessionId
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


def test_cli_borrows_writer_and_declines_read_only_handles(tmp_path):
    db_path = tmp_path / "state.db"
    with SessionDB(db_path) as db:
        db.create_session("owner", "cli", profile_name="owner")
        launch_id = reserve_background(db, "owner", "child", "fixture")
        assert launch_id == "background:child"
        finish_background(db, launch_id, cause="success")
        assert db.get_session("child")["profile_name"] == "owner"
    with SessionDB(db_path, read_only=True) as reader:
        assert reserve_background(reader, "owner", "blocked", "fixture") is None
        assert reader.get_session("blocked") is None
        assert reader.get_session("owner")["id"] == "owner"


def test_delegation_and_tui_share_the_owning_profile(tmp_path):
    from tools.delegate_launches import launch_metadata, reserve_local_child
    from tui_gateway.methods_prompt import _finish_tui_background, _reserve_tui_background

    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession(SessionId("owner"), "cli", profile_name="owner"))
        metadata = launch_metadata(title="fixture")
        helper = reserve_local_child(store, "owner", metadata)
        assert helper
        assert store.sessions.thread_launch(metadata["launch_id"])["child_session_id"] == helper
        launch = _reserve_tui_background(store, "owner", "background", "fixture")
        assert launch == (store, "background:background")
        _finish_tui_background(launch, {"completed": True})
        assert store.sessions.get("background").profile_name == store.sessions.get(helper).profile_name == "owner"
