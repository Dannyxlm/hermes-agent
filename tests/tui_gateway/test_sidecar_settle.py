"""U2 sidecar tests: server_requests human-ask disarm, sidecar auto-unsettle, and prompt_turn queued-settle commit."""

from __future__ import annotations

import os
import sqlite3
import threading
from types import SimpleNamespace

from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence.sqlite.authority._settle import format_lease_fence
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import server_requests
from tui_gateway.methods_prompt import _unsettle_on_sidecar_submit
from tui_gateway.prompt_turn import _TurnRun, _finalize_sidecar_settle_after_run


def _row(db_path, sid: str) -> dict:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        assert r is not None
        return dict(r)


def _create(store, sid: str) -> None:
    store.sessions.create(NewSession(session_id=SessionId(sid), source="gui"))


def test_sidecar_server_requests_disarms_only_human_methods(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = open_persistence(profile_scope(home=tmp_path))
    db_path = tmp_path / "state.db"
    try:
        _create(store, "s-human")
        _create(store, "s-bridge")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE sessions SET settled = 1, settled_at = 100.0, settle_after_run = 'lease:h:1.0' "
                "WHERE id IN ('s-human', 's-bridge')"
            )

        # Machine-answered bridge method (e.g. preview.read) MUST NOT disarm settled state!
        bridge_req = server_requests.ServerRequest("s-bridge", "preview.read", {"session_id": "s-bridge"})
        bridge_req.profile_home = str(tmp_path)
        server_requests._disarm_settled_for_human_request(bridge_req)
        assert _row(db_path, "s-bridge")["settled"] == 1
        assert _row(db_path, "s-bridge")["settle_after_run"] == "lease:h:1.0"

        # Human-answered method (clarify) MUST disarm settled + settle_after_run!
        human_req = server_requests.ServerRequest(
            "s-human", "clarify", {"questions": [{"qid": "q1", "question": "Which?"}]},
        )
        human_req.profile_home = str(tmp_path)
        server_requests._disarm_settled_for_human_request(human_req)
        row = _row(db_path, "s-human")
        assert row["settled"] == 0
        assert row["settled_at"] is None
        assert row["settle_after_run"] is None
    finally:
        store.close()


def test_sidecar_submit_auto_unsettle_mirrors_truth_table(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    db_path = tmp_path / "state.db"
    try:
        _create(store, "s-sub")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE sessions SET settled = 1, settled_at = 200.0, settle_after_run = 'lease:h:2.0' WHERE id = 's-sub'"
            )

        # Quiet automation stays settled.
        _unsettle_on_sidecar_submit(store, "s-sub", principal_id="local_automation_v1", request_id="automation:tick-1")
        assert _row(db_path, "s-sub")["settled"] == 1

        # Human submit reopens and clears settle_after_run.
        _unsettle_on_sidecar_submit(store, "s-sub", principal_id="", request_id="")
        row = _row(db_path, "s-sub")
        assert row["settled"] == 0
        assert row["settled_at"] is None
        assert row["settle_after_run"] is None
    finally:
        store.close()


def test_sidecar_prompt_turn_finalizer_commits_before_lease_release_and_respects_asks_and_queue(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    db_path = tmp_path / "state.db"
    try:
        _create(store, "s-pt")
        holder = f"pid={os.getpid()}:sidecar=s-pt"
        assert store.coordination.try_acquire_turn_lease(session_id=SessionId("s-pt"), holder=holder, ttl_seconds=120.0)
        acquired_at, _ = store.coordination.turn_lease_info(session_id=SessionId("s-pt"), holder=holder)
        fence = format_lease_fence(holder, acquired_at)
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE sessions SET settle_after_run = ? WHERE id = 's-pt'", (fence,))

        # 1. Queued prompt prevents settling and clears fence.
        session_q = {"session_key": "s-pt", "history_lock": threading.Lock(), "queued_prompts": [{"text": "next"}]}
        st_q = _TurnRun(
            agent=SimpleNamespace(session_id="s-pt"),
            one_turn_restore=None,
            terminal_callback=None,
            receipt_committed=True,
            sidecar_lease=SimpleNamespace(holder=holder, session_id="s-pt", persistence=store),
            sidecar_lease_acquired_at=acquired_at,
        )
        assert not _finalize_sidecar_settle_after_run("s-pt", session_q, st_q, status="complete", goal_followup=None)
        assert _row(db_path, "s-pt")["settled"] == 0
        assert _row(db_path, "s-pt")["settle_after_run"] is None

        # 2. Re-arm and complete cleanly with zero queued prompts, zero goal_followup, zero human asks -> settles!
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE sessions SET settle_after_run = ? WHERE id = 's-pt'", (fence,))
        session_clean = {"session_key": "s-pt", "history_lock": threading.Lock(), "queued_prompts": []}
        st_clean = _TurnRun(
            agent=SimpleNamespace(session_id="s-pt"),
            one_turn_restore=None,
            terminal_callback=None,
            receipt_committed=True,
            sidecar_lease=SimpleNamespace(holder=holder, session_id="s-pt", persistence=store),
            sidecar_lease_acquired_at=acquired_at,
        )
        assert _finalize_sidecar_settle_after_run("s-pt", session_clean, st_clean, status="complete", goal_followup=None)
        row = _row(db_path, "s-pt")
        assert row["settled"] == 1
        assert row["settled_at"] > 0
        assert row["settle_after_run"] is None

        # 3. Error / interrupt unsets settled and clears armed fence!
        st_err = _TurnRun(
            agent=SimpleNamespace(session_id="s-pt"),
            one_turn_restore=None,
            terminal_callback=None,
            receipt_committed=True,
            sidecar_lease=SimpleNamespace(holder=holder, session_id="s-pt", persistence=store),
            sidecar_lease_acquired_at=acquired_at,
        )
        assert not _finalize_sidecar_settle_after_run("s-pt", session_clean, st_err, status="error", goal_followup=None)
        assert _row(db_path, "s-pt")["settled"] == 0
        store.coordination.release_turn_lease(session_id=SessionId("s-pt"), holder=holder)
    finally:
        store.close()


def test_has_pending_human_for_stored_resolves_sidecar_runtime_handle(monkeypatch):
    import sys
    from types import ModuleType

    from persistence.sqlite.authority._settle import _has_open_sidecar_human_ask

    server_requests.reset_for_tests()
    fake_server = ModuleType("tui_gateway.server")
    fake_server._sessions = {  # type: ignore[attr-defined]
        "a1b2c3d4": {
            "session_key": "stored-key-1",
            "agent": SimpleNamespace(session_id="stored-agent-1"),
        },
        "e5f60708": {
            "session_key": "stored-bridge-1",
            "agent": SimpleNamespace(session_id="stored-bridge-agent"),
        },
    }
    monkeypatch.setitem(sys.modules, "tui_gateway.server", fake_server)
    try:
        human_req = server_requests.ServerRequest(
            "a1b2c3d4", "clarify", {"questions": [{"qid": "q1", "question": "Proceed?"}]},
        )
        bridge_req = server_requests.ServerRequest("e5f60708", "preview.read", {"session_id": "e5f60708"})
        with server_requests._lock:
            server_requests._open[human_req.id] = human_req
            server_requests._open[bridge_req.id] = bridge_req

        assert server_requests.has_pending_human_for_stored(["stored-key-1"]) is True
        assert server_requests.has_pending_human_for_stored(["stored-agent-1"]) is True
        assert _has_open_sidecar_human_ask(["stored-key-1"]) is True
        # Machine-answered bridge method does not count as pending human input.
        assert server_requests.has_pending_human_for_stored(["stored-bridge-1"]) is False
        assert server_requests.has_pending_human_for_stored(["unrelated-sid"]) is False
    finally:
        fake_server._sessions.clear()
        server_requests.reset_for_tests()
