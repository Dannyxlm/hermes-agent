"""A cut in a chat whose turns run in the compute host: what the parent reads, and what the host is told.

The whole path on real processes is ``tests/e2e/core/history/test_isolated_rewind.py``; these are the states it
cannot stage.
"""

from __future__ import annotations

import json
import threading
import types

import pytest

from persistence.conversation.messages import TranscriptRead, TranscriptView
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.tui_gateway._compute_host_frames import FrameSink
from tui_gateway import server
from tui_gateway.compute_host import ComputeHost

KEY, SID = "hosted-rewind", "hosted-rewind-sid"


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    """The parent's record of a two-turn chat the host ran: its own history is still the empty one it opened with."""
    db = storage_handle(tmp_path / "store")
    seed_session(db, KEY, "desktop")
    ids = seed_messages(
        db, KEY, {"role": "user", "content": "one"}, {"role": "assistant", "content": "re: one"},
        {"role": "user", "content": "two"}, {"role": "assistant", "content": "re: two"})
    session = {
        "agent": None, "agent_ready": threading.Event(), "session_key": KEY, "history": [], "history_version": 0,
        "history_lock": threading.Lock(), "running": False, "attached_images": [], "image_counter": 0, "cols": 80,
        "source": "desktop", "_compute_host_active": True}
    frames = []
    supervisor = types.SimpleNamespace(submit_turn=lambda frame, on_complete=None: frames.append(frame))
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_load_dashboard_process_isolation_config", lambda *_a: {"turn_isolation": True})
    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda *_a: supervisor)
    server._sessions[SID] = session
    yield types.SimpleNamespace(db=db, ids=ids, session=session, frames=frames)
    server._release_active_session_slot(session)
    server._sessions.pop(SID, None)


def _submit(text: str, **params) -> dict:
    return server.handle_request(
        {"id": "r", "method": "prompt.submit", "params": {"session_id": SID, "text": text, **params}})


def test_a_cut_is_handed_to_the_host_once(hosted):
    reply = _submit("two, edited", truncate_before_row_id=hosted.ids[2], confirm_truncate=True,
                    rebind_survivor_row_ids=hosted.ids)
    first, second, third, fourth = hosted.ids
    assert reply["result"] == {
        "status": "streaming", "turn_isolation": True,
        "survivor_row_id_map": {str(first): first, str(second): second, str(third): None, str(fourth): None}}
    [cut] = hosted.frames
    assert cut["history_cut"] is True and [m["content"] for m in json.loads(json.dumps(cut["history"]))] == [
        "one", "re: one"]
    hosted.session["running"] = False
    _submit("an ordinary turn")
    assert "history_cut" not in hosted.frames[-1]  # by then the parent's copy is the stale one again


def test_a_prewarmed_parent_agent_does_not_pick_the_store_session(hosted):
    """The parent pre-warms an agent the host's turns never use; a host-side rotation leaves it on the old id."""
    seed_session(hosted.db, "rotated-away", "desktop")
    hosted.session["agent"] = types.SimpleNamespace(session_id="rotated-away")
    reply = _submit("two, edited", truncate_before_row_id=hosted.ids[2], confirm_truncate=True)
    assert reply["result"]["status"] == "streaming"
    assert [m["content"] for m in conversation(hosted.db, KEY)] == ["one", "re: one"]


def test_an_unreadable_store_refuses_the_cut(hosted, monkeypatch):
    before = transcript_rows(hosted.db, KEY, TranscriptRead(view=TranscriptView.ALL))
    monkeypatch.setattr(server, "_load_durable_truncation_history", lambda *_a, **_k: None)
    reply = _submit("two, edited", truncate_before_row_id=hosted.ids[2], confirm_truncate=True)
    assert reply["error"]["code"] == 5008
    assert not hosted.frames and hosted.session["running"] is False and hosted.session["history"] == []
    assert transcript_rows(hosted.db, KEY, TranscriptRead(view=TranscriptView.ALL)) == before


@pytest.mark.parametrize("method, params", [
    ("command.dispatch", {"name": "retry", "arg": ""}), ("command.dispatch", {"name": "undo", "arg": ""}),
    ("session.undo", {})])
def test_undo_and_retry_refuse_an_unreadable_store(hosted, monkeypatch, method, params):
    before = transcript_rows(hosted.db, KEY, TranscriptRead(view=TranscriptView.ALL))
    hosted.session["agent_ready"].set()
    monkeypatch.setattr(server, "_load_durable_truncation_history", lambda *_a, **_k: None)
    reply = server.handle_request({"id": "r", "method": method, "params": {"session_id": SID, **params}})
    assert reply["error"]["code"] == 5008 and "could not be read" in reply["error"]["message"]
    assert transcript_rows(hosted.db, KEY, TranscriptRead(view=TranscriptView.ALL)) == before


@pytest.mark.parametrize("cut", [True, False])
def test_the_host_drops_the_cut_turns_even_when_the_edited_turn_dies(monkeypatch, tmp_path, cut):
    """Each turn re-reads the store, so the model is safe either way; ``/compress`` summarizes the host's own list,
    and a turn that raised before committing would leave the dropped turns in it."""
    stale = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "re: one"},
             {"role": "user", "content": "two"}, {"role": "assistant", "content": "re: two"}]

    def dies(*_a, **_k):
        raise RuntimeError("the turn died before it committed")

    for name, value in (("_wire_callbacks", lambda sid: None), ("_sync_agent_model_with_config", lambda *_a: None),
                        ("_session_cwd", lambda _s: str(tmp_path)), ("_register_session_cwd", lambda _s: None),
                        ("_tts_stream_begin", lambda: None), ("_get_usage", lambda _a: {})):
        monkeypatch.setattr(server, name, value)
    session = {
        "agent": types.SimpleNamespace(session_id=KEY, run_conversation=dies, clear_interrupt=lambda: None),
        "session_key": KEY, "history": list(stale), "history_lock": threading.Lock(), "history_version": 4,
        "running": False, "attached_images": [], "image_counter": 0, "cols": 80, "slash_worker": None,
        "show_reasoning": False, "tool_progress_mode": "all", "inflight_turn": None, "active_session_lease": object()}
    out = FrameSink()
    host = ComputeHost(stdout=out, heartbeat_secs=0)
    server._sessions[SID] = session
    try:
        host.handle_frame({"type": "turn.start", "sid": SID, "request_id": "turn", "text": "two, edited",
                           "session_key": KEY, "history": stale[:2], **({"history_cut": True} if cut else {})})
        out.wait_for(lambda f: f["type"] in {"turn.end", "turn.error"})
    finally:
        server._sessions.pop(SID, None)
        host.close()
    # Without the mark the frame's history is the parent's old copy: the host keeps its own.
    assert [m["content"] for m in session["history"]] == [m["content"] for m in (stale[:2] if cut else stale)]
