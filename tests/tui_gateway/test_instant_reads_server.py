"""Regression tests for Ava 3.31.2 Instant-Reads Server PR (S1a/S1b/S1c, Step 1, S3, S4, S5a, S5b)."""

from __future__ import annotations

import json
import threading
import time
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway import test_protocol
from tests.tui_gateway.test_mobile_push import Sender
from tests.tui_gateway.test_protocol import _restore_stdout
from tui_gateway import mobile_history_cache
from tui_gateway.mobile_push import PushService, Scope
from tui_gateway.mobile_push_payloads import (
    AlertPreview,
    MAX_APNS_INLINE_PAYLOAD_BYTES,
    MAX_INLINE_REPLY_BYTES,
    alert_payload,
)

server = pytest.fixture()(test_protocol.server.__wrapped__)


# ── S1a: Bounded paged display read in _live_session_payload ─────────────────


def test_s1a_live_payload_pages_display_preserves_row_ids_tool_calls_and_live_tail(
    server, monkeypatch, tmp_path
):
    """_live_session_payload(message_limit=...) must page via read_transcript_page(DISPLAY, latest=True)
    instead of calling full-history read_conversation, preserving _row_id, decoded tool_calls,
    _reconcile_display_with_live unflushed tail, and accurate total message_count + has_more."""
    sid = "sid-s1a"
    key = "sess-s1a"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        persistence.sessions.create(NewSession(session_id=key, source="desktop"))
        with SessionDB(db_path=tmp_path / "state.db") as writer:
            for i in range(12):
                writer.append_message(key, "user", f"prompt {i}", timestamp=100.0 + i * 3)
                writer.append_message(
                    key,
                    "assistant",
                    "",
                    tool_calls=[
                        {
                            "id": f"call-{i}",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": f"/tmp/f{i}.txt"}),
                            },
                        }
                    ],
                    timestamp=100.0 + i * 3 + 1,
                )
                writer.append_message(
                    key,
                    "tool",
                    f"file body {i}",
                    tool_call_id=f"call-{i}",
                    tool_name="read_file",
                    timestamp=100.0 + i * 3 + 1.5,
                )
                writer.append_message(key, "assistant", f"answer {i}", timestamp=100.0 + i * 3 + 2)

        # Compute reference full-scan projection before forbidding read_conversation.
        full_history = [
            m.as_openai_message()
            for m in persistence.messages.read_conversation(
                key,
                __import__("persistence.conversation.messages", fromlist=["ConversationRequest"]).ConversationRequest(
                    view=__import__("persistence.conversation.messages", fromlist=["TranscriptView"]).TranscriptView.DISPLAY,
                    include_lineage=True,
                    include_row_ids=True,
                ),
            )
        ]
        # Append an unflushed live turn after the DB tip.
        live_history = list(full_history[-4:]) + [
            {"role": "user", "content": "unflushed follow-up"},
            {"role": "assistant", "content": "unflushed reply"},
        ]
        expected_all = server._history_to_messages(
            server._reconcile_display_with_live(full_history, live_history),
            profile_home=str(tmp_path),
            image_urls=False,
        )

        # Forbid full-history read_conversation to prove bounded paging runs.
        def _forbid_full_read(*_args, **_kwargs):
            raise AssertionError("read_conversation must not run when message_limit is set")

        monkeypatch.setattr(persistence.messages, "read_conversation", _forbid_full_read)
        monkeypatch.setattr(server, "_get_db", lambda: persistence)

        session = {
            "agent": None,
            "created_at": 100.0,
            "history": live_history,
            "history_lock": threading.Lock(),
            "profile_home": None,
            "running": False,
            "session_key": key,
        }
        server._sessions[sid] = session

        payload = server._live_session_payload(
            sid, session, omit_messages=False, inline_images=False, include_info=False, message_limit=6
        )

    assert payload["has_more"] is True
    assert payload["messages"] == expected_all[-6:]
    assert payload["message_count"] == len(expected_all)
    # Verify decoded tool call args and durable row_ids survived TranscriptRow conversion.
    tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[-1]["args"] == {"path": "/tmp/f11.txt"}
    persisted_assistant = [m for m in payload["messages"] if m.get("role") == "assistant" and m.get("text") == "answer 11"]
    assert persisted_assistant and isinstance(persisted_assistant[0].get("row_id"), int)
    assert payload["messages"][-1]["text"] == "unflushed reply"


def test_s1a_live_payload_backfills_hidden_rows_and_exact_has_more(server, monkeypatch, tmp_path):
    """Hidden rows (display_kind='hidden' / '[System: ...]') must be backfilled across pages so
    the returned visible page and has_more match full-scan semantics."""
    sid = "sid-s1a-hidden"
    key = "sess-s1a-hidden"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        persistence.sessions.create(NewSession(session_id=key, source="desktop"))
        with SessionDB(db_path=tmp_path / "state.db") as writer:
            # 6 visible turns at the start, then 40 hidden markers at the tail.
            for i in range(6):
                writer.append_message(key, "user", f"visible {i}", timestamp=10.0 + i)
            for i in range(40):
                writer.append_message(
                    key,
                    "user",
                    f"[System: hidden notice {i}]",
                    display_kind="hidden" if i % 2 == 0 else None,
                    timestamp=100.0 + i,
                )

        monkeypatch.setattr(persistence.messages, "read_conversation", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full read")))
        monkeypatch.setattr(server, "_get_db", lambda: persistence)

        session = {
            "agent": None,
            "created_at": 10.0,
            "history": [],
            "history_lock": threading.Lock(),
            "profile_home": None,
            "running": False,
            "session_key": key,
        }
        server._sessions[sid] = session

        # Request 5 visible messages -> must backfill past all 40 hidden rows and still report has_more=True.
        page5 = server._live_session_payload(
            sid, session, omit_messages=False, inline_images=False, include_info=False, message_limit=5
        )
        assert [m["text"] for m in page5["messages"]] == [f"visible {i}" for i in range(1, 6)]
        assert page5["has_more"] is True
        assert page5["message_count"] == 6

        # Request 6 visible messages -> all 6 fit, so has_more must be False.
        page6 = server._live_session_payload(
            sid, session, omit_messages=False, inline_images=False, include_info=False, message_limit=6
        )
        assert [m["text"] for m in page6["messages"]] == [f"visible {i}" for i in range(6)]
        assert "has_more" not in page6
        assert page6["message_count"] == 6


# ── S1b: defer_history skips DB history read even without resume_message_count ──


@pytest.mark.parametrize("stored_count", [0, 42])
@pytest.mark.parametrize("omit_messages", [False, True])
def test_s1b_live_resume_defer_history_skips_read_and_preserves_counts(
    server, monkeypatch, tmp_path, stored_count, omit_messages
):
    sid = "sid-s1b"
    key = "sess-s1b"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        persistence.sessions.create(NewSession(session_id=key, source="desktop"))
        with SessionDB(db_path=tmp_path / "state.db") as writer:
            writer._conn.execute("UPDATE sessions SET message_count = ? WHERE id = ?", (stored_count, key))

        def _forbid_read(*_args, **_kwargs):
            raise AssertionError("DB history read must be skipped when defer_history=True")

        monkeypatch.setattr(persistence.messages, "read_conversation", _forbid_read)
        monkeypatch.setattr(persistence.messages, "read_transcript_page", _forbid_read)
        monkeypatch.setattr(server, "_get_db", lambda: persistence)
        monkeypatch.setattr(server, "_session_info", lambda _a, _s=None: {"model": "test"})

        session = {
            "agent": SimpleNamespace(session_id=key),
            "created_at": 100.0,
            "history": [],
            "history_lock": threading.Lock(),
            "running": False,
            "resume_hydrating": True,
            # Deliberately omit resume_message_count (or set 0 on stored_count=0)
            "session_key": key,
        }
        server._sessions[sid] = session

        resp = server.handle_request(
            {
                "id": "r-s1b",
                "method": "session.resume",
                "params": {
                    "session_id": key,
                    "defer_history": True,
                    "omit_messages": omit_messages,
                    "omit_info": True,
                },
            }
        )

    result = resp["result"]
    assert result["messages"] == []
    assert result["messages_omitted"] is omit_messages
    assert result["hydrating"] is True
    assert result["message_count"] == stored_count


# ── S1c + Step 1: Non-blocking per-owning-profile skills warm & control info ──


def test_s1c_session_info_does_not_block_on_cold_skills_and_isolates_profiles(
    server, monkeypatch, tmp_path
):
    """Cold _session_info() must return immediately without waiting on get_available_skills(),
    preserve metadata mirror skills, and warm asynchronously strictly per owning profile."""
    import tools.mcp.manager as mcp_manager
    from hermes_cli import banner
    from hermes_constants import get_hermes_home

    home_default = tmp_path / "default"
    home_atlas = tmp_path / "profiles" / "atlas"
    home_default.mkdir(parents=True)
    home_atlas.mkdir(parents=True)

    monkeypatch.setattr(server, "_hermes_home", home_default)
    monkeypatch.setattr(banner, "_available_skills_cache", None)
    server._invalidate_profile_skills_cache(None)

    gate = threading.Event()
    default_warm_started = threading.Event()
    warmed_homes: list[str] = []

    def slow_skills():
        cur = str(get_hermes_home().resolve())
        warmed_homes.append(cur)
        if cur == str(home_default.resolve()):
            default_warm_started.set()
            gate.wait(timeout=5.0)
            return {"core": ["default-skill"]}
        return {"ops": ["atlas-skill"]}

    monkeypatch.setattr(banner, "get_available_skills", slow_skills)
    monkeypatch.setattr(server.git_probe, "branch", lambda _cwd: "")
    monkeypatch.setattr(server, "_session_project_info", lambda _s, _c: None)
    monkeypatch.setattr(mcp_manager, "get_mcp_status", list)

    agent_default = SimpleNamespace(model="m1", provider="p1", tools=[], session_id="s-def")
    sess_default = {
        "agent": agent_default,
        "session_key": "s-def",
        "profile_home": str(home_default),
        "history_lock": threading.Lock(),
        "_metadata_mirror": {"skills": {"cached": ["mirror-skill"]}},
    }

    # The first call in a process imports modules, which takes seconds on a slow machine. The limit is for the scan.
    server._session_info(SimpleNamespace(model="m0", provider="p0", tools=[], session_id="s-imports"), {
        "session_key": "s-imports", "profile_home": str(tmp_path / "profiles" / "imports"),
        "history_lock": threading.Lock()})
    t0 = time.perf_counter()
    info_cold = server._session_info(agent_default, sess_default)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 2500.0, f"_session_info waited on slow_skills ({elapsed_ms:.1f}ms)"
    assert not gate.is_set()
    assert default_warm_started.wait(timeout=2.0)
    # Preserves existing metadata mirror skills while cold.
    assert info_cold["skills"] == {"cached": ["mirror-skill"]}

    # Release the background warm for default and wait briefly for it to populate.
    gate.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        info_warm = server._session_info(agent_default, sess_default)
        if info_warm["skills"] == {"core": ["default-skill"]}:
            break
        time.sleep(0.02)
    assert info_warm["skills"] == {"core": ["default-skill"]}

    # Now query a ROUTED profile (atlas): MUST NOT inherit default's cached skills!
    agent_atlas = SimpleNamespace(model="m2", provider="p2", tools=[], session_id="s-atlas")
    sess_atlas = {
        "agent": agent_atlas,
        "session_key": "s-atlas",
        "profile_home": str(home_atlas),
        "history_lock": threading.Lock(),
    }
    info_atlas_cold = server._session_info(agent_atlas, sess_atlas)
    assert info_atlas_cold["skills"] != {"core": ["default-skill"]}

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        info_atlas_warm = server._session_info(agent_atlas, sess_atlas)
        if info_atlas_warm["skills"] == {"ops": ["atlas-skill"]}:
            break
        time.sleep(0.02)
    assert info_atlas_warm["skills"] == {"ops": ["atlas-skill"]}
    assert str(home_default.resolve()) in warmed_homes
    assert str(home_atlas.resolve()) in warmed_homes


def test_step1_control_info_skips_redundant_lineage_when_no_unsettled_queue(server, monkeypatch, tmp_path):
    """_session_control_info must skip calling persistence.lineage.lineage() when _unsettled_local_queue is empty."""
    lineage_calls: list[str] = []
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        persistence.sessions.create(NewSession(session_id="s-ctrl", source="desktop"))
        orig_lineage = persistence.lineage.lineage

        def track_lineage(sid):
            lineage_calls.append(sid)
            return orig_lineage(sid)

        monkeypatch.setattr(persistence.lineage, "lineage", track_lineage)
        monkeypatch.setattr(server, "_get_db", lambda: persistence)

        session = {
            "session_key": "s-ctrl",
            "history_lock": threading.Lock(),
            "profile_home": None,
        }
        info = server._session_control_info(session)
        assert info["queue_receipts"] == []
        assert lineage_calls == []

        # When _unsettled_local_queue IS populated, lineage lookup runs as before.
        session["_unsettled_local_queue"] = {
            "inp-1": {"_queue_receipt": {"input_id": "inp-1", "session_id": "s-ctrl", "status": "queued"}}
        }
        info2 = server._session_control_info(session)
        assert lineage_calls == ["s-ctrl"]
        assert any(r["input_id"] == "inp-1" for r in info2["queue_receipts"])


# ── S3: HistoryPageCache full sqlite_data_version_token + prompt_turn invalidation ──


def test_s3_history_page_cache_detects_writes_edits_reactions_and_none_token(tmp_path, monkeypatch):
    """Without ANY manual cache.invalidate(), HistoryPageCache must immediately observe new commits,
    in-place edits (same MAX(id)), reaction metadata updates (same MAX(id)), racing writes before
    publication, and bypass caching whenever sqlite_data_version_token returns None."""
    from tui_gateway import server

    cache = mobile_history_cache.HistoryPageCache()
    monkeypatch.setattr(mobile_history_cache, "history_pages", cache)

    def read_page():
        with server._mobile_read_db(tmp_path) as reader:
            return server._mobile_history_page(reader, "root", ["root"], {"limit": 50})

    path = tmp_path / "state.db"
    with SessionDB(db_path=path) as writer:
        writer.create_session("root", "desktop")
        writer.append_message("root", "user", "hello", timestamp=10)
        writer.append_message("root", "assistant", "first reply", timestamp=20)

        p1 = read_page()
        assert [m["text"] for m in p1["messages"]] == ["hello", "first reply"]
        # Second read is a warm hit.
        assert read_page() == p1

        # 1. New assistant reply committed with NO manual cache.invalidate().
        writer.append_message("root", "assistant", "second reply", timestamp=30)
        p2 = read_page()
        assert [m["text"] for m in p2["messages"]] == ["hello", "first reply", "second reply"]

        # 2. In-place edit (same MAX(id)!) with NO manual cache.invalidate().
        writer._conn.execute("UPDATE messages SET content='edited reply' WHERE timestamp=30")
        p3 = read_page()
        assert p3["messages"][-1]["text"] == "edited reply"

        # 3. Reaction / display_metadata update (same MAX(id)!) with NO manual cache.invalidate().
        writer._conn.execute(
            "UPDATE messages SET display_metadata=? WHERE timestamp=30",
            (json.dumps({"reactions": [{"emoji": "👍", "author": "user", "at": 31.0}]}),),
        )
        p4 = read_page()
        assert p4["messages"][-1]["display_metadata"]["reactions"][0]["emoji"] == "👍"

        # 4. Racing write between lookup and publish (with NO manual invalidate) must NOT publish stale data.
        real_publish = cache.publish

        def race_before_publish(token, key, rows):
            writer._conn.execute("UPDATE messages SET content='post-race edit' WHERE timestamp=30")
            real_publish(token, key, rows)

        writer._conn.execute("UPDATE messages SET content='pre-race edit' WHERE timestamp=30")
        monkeypatch.setattr(cache, "publish", race_before_publish)
        assert read_page()["messages"][-1]["text"] == "pre-race edit"
        monkeypatch.setattr(cache, "publish", real_publish)
        assert read_page()["messages"][-1]["text"] == "post-race edit"

        # 5. Token None bypasses cache completely.
        monkeypatch.setattr(mobile_history_cache, "sqlite_data_version_token", lambda _p: None)
        tok, cached_rows = cache.lookup(path, writer._db_file_identity, ("root", ("root",), 2**63 - 1, 50))
        assert tok is None and cached_rows is None


def test_s3_and_s4_prompt_turn_invalidates_owning_profile_cache_and_defers_completion_apns(
    server, monkeypatch, tmp_path
):
    """End-to-end prompt_turn.py verification:
    - S3: HistoryPageCache.invalidate is called for the OWNING profile BEFORE message.complete even
      with no WS client attached (detached transport).
    - S4: WS message.complete fires BEFORE settle_after_run and lease release; completion APNs
      service.record(..., 'complete') fires EXACTLY ONCE AFTER settle_after_run, lease release,
      and session['running'] = False; _mobile_push_finish is an idempotent no-op.
    - S4 exception resilience: if a post-complete hook raises, completion APNs still delivers once in finally."""
    order: list[tuple] = []
    profile_a = tmp_path / "profiles" / "alpha"
    profile_a.mkdir(parents=True)

    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "outbox.sqlite3", sender, clock=lambda: now[0])
    scope = Scope("native", "alpha", "root-alpha")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    service.register("p", scope, **ids, token="aa" * 32, environment="production", preview_enabled=True)
    run = service.start_run(scope)

    real_record = service.record
    lease_released = [False]

    def tracked_record(sc, rid, eid, status, *, preview=None, category=None):
        order.append((
            "push_record",
            status,
            eid,
            session.get("running"),
            lease_released[0],
            getattr(preview, "reply_row_id", None) if preview is not None else None,
        ))
        return real_record(sc, rid, eid, status, preview=preview, category=category)

    service.record = tracked_record

    invalidated: list[Path] = []
    monkeypatch.setattr(
        mobile_history_cache.history_pages,
        "invalidate",
        lambda target=None: invalidated.append(Path(target) if target is not None else None),
    )

    class FakeAgent:
        session_id = "tip-alpha"
        model = "m"
        provider = "p"
        interim_assistant_callback = None

    agent = FakeAgent()
    session = {
        "agent": agent,
        "session_key": "tip-alpha",
        "profile_home": str(profile_a),
        "history": [],
        "history_lock": threading.Lock(),
        "running": True,
        "transport": server._detached_ws_transport,  # No WS client attached!
        "_mobile_push_scope": scope,
        "_mobile_push_run_id": run["run_id"],
        "_mobile_push_status": "responding",
        "_mobile_push_title": "Alpha",
    }
    server._sessions["sid-s4"] = session

    monkeypatch.setattr(server, "_mobile_push_service", lambda: service)
    monkeypatch.setattr(server, "_mobile_push_scope_for_session", lambda s, refresh=False: scope)
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda s: True)
    monkeypatch.setattr(server, "_admit_prompt_turn", lambda *a, **k: ([], agent))
    monkeypatch.setattr(server, "_record_turn_marker", lambda *a, **k: "mk")
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *a, **k: ("hi", "hi", "hi", 80, None))
    monkeypatch.setattr(server, "_invoke_agent", lambda *a, **k: None)
    monkeypatch.setattr(server, "_absorb_turn_result", lambda *a, **k: "")
    monkeypatch.setattr(
        server,
        "_complete_turn_payload",
        lambda sess, st, note, cols: (
            setattr(st, "result", {"final_response": "All done!", "completed": True}) or (
                {
                    "text": "All done!",
                    "status": "complete",
                    "persisted_turn": {
                        "row_ids": [9190, 9191],
                        "user_row_id": 9190,
                        "final_assistant_row_id": 9191,
                        "complete": True,
                    },
                },
                "All done!",
                "complete",
            )
        ),
    )
    orig_emit = server._emit

    def tracked_emit(ev, sid, payload=None):
        if ev == "message.complete":
            order.append(("ws_complete", list(invalidated)))
        return orig_emit(ev, sid, payload)

    monkeypatch.setattr(server, "_emit", tracked_emit)
    monkeypatch.setattr(server, "_goal_followup_after_turn", lambda *a, **k: (order.append(("goal_followup",)), None)[1])
    monkeypatch.setattr(server, "_after_complete_turn", lambda *a, **k: order.append(("after_complete",)))
    monkeypatch.setattr(
        server,
        "_finalize_sidecar_settle_after_run",
        lambda sid, sess, st, **k: (setattr(st, "sidecar_settle_finalized", True), order.append(("settle_after_run",))),
    )
    monkeypatch.setattr(
        server,
        "_release_sidecar_turn_lease",
        lambda st: (lease_released.__setitem__(0, True), order.append(("release_lease",))),
    )
    monkeypatch.setattr(server, "_release_turn_scopes", lambda *a, **k: None)
    monkeypatch.setattr(server, "_retire_turn_marker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_emit_settled_session_info", lambda *a, **k: None)
    monkeypatch.setattr(server, "_post_turn_housekeeping", lambda *a, **k: None)
    monkeypatch.setattr(server, "_run_post_turn_followups", lambda *a, **k: None)
    # Run synchronously on this thread for deterministic ordering assertions.
    monkeypatch.setattr(server, "_start_session_work", lambda target, **k: target())

    try:
        server._run_prompt_submit("r1", "sid-s4", session, "hi")
        service.drain_once()

        # S3: owning profile invalidated BEFORE message.complete even with detached WS transport.
        assert invalidated == [profile_a]
        ws_idx = next(i for i, e in enumerate(order) if e[0] == "ws_complete")
        assert order[ws_idx][1] == [profile_a]

        # S4: WS complete -> goal_followup -> after_complete -> settle_after_run -> release_lease -> push_record(complete)
        settle_idx = next(i for i, e in enumerate(order) if e[0] == "settle_after_run")
        lease_idx = next(i for i, e in enumerate(order) if e[0] == "release_lease")
        push_records = [(i, e) for i, e in enumerate(order) if e[0] == "push_record"]
        # First call is deferred completion push (running=False, lease_released=True, reply_row_id=9191);
        # second is turn-finally which is an idempotent no-op in outbox.
        first_push_idx, first_push = push_records[0]
        assert ws_idx < settle_idx < lease_idx < first_push_idx
        assert first_push[1] == "complete"
        assert first_push[3] is False  # session["running"] is False!
        assert first_push[4] is True   # sidecar lease already released!
        assert first_push[5] == 9191   # captured reply_row_id preserved!

        # Exactly ONE APNs alert delivered with reply_row_id and inline hermex.reply!
        assert len(sender.jobs) == 1
        payload = sender.jobs[0]["payload"]
        assert payload["hermex.destination"]["reply_row_id"] == 9191
        assert payload["hermex.destination"]["stored_session_id"] == "tip-alpha"
        assert payload["hermex.reply"]["text"] == "All done!"
        assert payload["hermex.reply"]["row_id"] == 9191
        assert payload["hermex.reply"]["truncated"] is False
    finally:
        service.close()


def test_s4_deferred_completion_apns_still_delivers_once_when_post_hook_raises(server, monkeypatch, tmp_path):
    """If _after_complete_turn raises after message.complete, the real _recover_turn_exception runs
    and emits an error frame, yet the completion APNs still flushes first and delivers once (never
    turned into a bogus 'failed' push)."""
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "outbox2.sqlite3", sender, clock=lambda: now[0])
    scope = Scope("native_session", "default", "sess-err-hook")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    service.register("p", scope, **ids, token="bb" * 32, environment="production", preview_enabled=True)
    run = service.start_run(scope)

    agent = SimpleNamespace(
        session_id="sess-err-hook", model="m", provider="p", interim_assistant_callback=None, messages=[]
    )
    session = {
        "agent": agent,
        "session_key": "sess-err-hook",
        "profile_home": None,
        "history": [],
        "history_lock": threading.Lock(),
        "running": True,
        "transport": server._detached_ws_transport,
        "_mobile_push_scope": scope,
        "_mobile_push_run_id": run["run_id"],
        "_mobile_push_status": "responding",
        "_mobile_push_title": "Chat",
    }
    server._sessions["sid-s4-err"] = session

    monkeypatch.setattr(server, "_CRASH_LOG", str(tmp_path / "crash.log"))
    monkeypatch.setattr(server, "_mobile_push_service", lambda: service)
    monkeypatch.setattr(server, "_mobile_push_scope_for_session", lambda s, refresh=False: scope)
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda s: True)
    monkeypatch.setattr(server, "_admit_prompt_turn", lambda *a, **k: ([], agent))
    monkeypatch.setattr(server, "_record_turn_marker", lambda *a, **k: "mk")
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *a, **k: ("hi", "hi", "hi", 80, None))
    monkeypatch.setattr(server, "_invoke_agent", lambda *a, **k: None)
    monkeypatch.setattr(server, "_absorb_turn_result", lambda *a, **k: "")
    monkeypatch.setattr(
        server,
        "_complete_turn_payload",
        lambda sess, st, note, cols: (
            setattr(st, "result", {"final_response": "Saved answer", "completed": True}) or (
                {
                    "text": "Saved answer",
                    "status": "complete",
                    "persisted_turn": {
                        "row_ids": [403, 404],
                        "user_row_id": 403,
                        "final_assistant_row_id": 404,
                        "complete": True,
                    },
                },
                "Saved answer",
                "complete",
            )
        ),
    )
    monkeypatch.setattr(server, "_goal_followup_after_turn", lambda *a, **k: None)
    monkeypatch.setattr(
        server, "_after_complete_turn", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("hook boom"))
    )
    monkeypatch.setattr(server, "_finalize_sidecar_settle_after_run", lambda *a, **k: None)
    monkeypatch.setattr(server, "_release_sidecar_turn_lease", lambda *a, **k: None)
    monkeypatch.setattr(server, "_release_turn_scopes", lambda *a, **k: None)
    monkeypatch.setattr(server, "_retire_turn_marker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_emit_settled_session_info", lambda *a, **k: None)
    monkeypatch.setattr(server, "_post_turn_housekeeping", lambda *a, **k: None)
    monkeypatch.setattr(server, "_run_post_turn_followups", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_session_work", lambda target, **k: target())

    try:
        server._run_prompt_submit("r2", "sid-s4-err", session, "hi")
        service.drain_once()
        assert session["running"] is False
        assert len(sender.jobs) == 1
        payload = sender.jobs[0]["payload"]
        assert payload["hermex.status"] == "complete"
        assert payload["hermex.destination"]["reply_row_id"] == 404
        assert payload["hermex.reply"]["text"] == "Saved answer"
    finally:
        service.close()


def test_s4_deferred_completion_apns_flushes_in_innermost_finally_when_cleanup_raises(
    server, monkeypatch, tmp_path
):
    """If a cleanup step inside finally raises before the normal flush site, the innermost finally
    backstop still flushes the deferred completion APNs once."""
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "outbox3.sqlite3", sender, clock=lambda: now[0])
    scope = Scope("native_session", "default", "sess-cleanup-err")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    service.register("p", scope, **ids, token="dd" * 32, environment="production", preview_enabled=True)
    run = service.start_run(scope)

    agent = SimpleNamespace(
        session_id="sess-cleanup-err", model="m", provider="p", interim_assistant_callback=None, messages=[]
    )
    session = {
        "agent": agent,
        "session_key": "sess-cleanup-err",
        "profile_home": None,
        "history": [],
        "history_lock": threading.Lock(),
        "running": True,
        "transport": server._detached_ws_transport,
        "_mobile_push_scope": scope,
        "_mobile_push_run_id": run["run_id"],
        "_mobile_push_status": "responding",
        "_mobile_push_title": "Chat",
    }
    server._sessions["sid-s4-cleanup-err"] = session

    monkeypatch.setattr(server, "_mobile_push_service", lambda: service)
    monkeypatch.setattr(server, "_mobile_push_scope_for_session", lambda s, refresh=False: scope)
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda s: True)
    monkeypatch.setattr(server, "_admit_prompt_turn", lambda *a, **k: ([], agent))
    monkeypatch.setattr(server, "_record_turn_marker", lambda *a, **k: "mk")
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *a, **k: ("hi", "hi", "hi", 80, None))
    monkeypatch.setattr(server, "_invoke_agent", lambda *a, **k: None)
    monkeypatch.setattr(server, "_absorb_turn_result", lambda *a, **k: "")
    monkeypatch.setattr(
        server,
        "_complete_turn_payload",
        lambda sess, st, note, cols: (
            setattr(st, "result", {"final_response": "Cleanup survived", "completed": True}) or (
                {
                    "text": "Cleanup survived",
                    "status": "complete",
                    "persisted_turn": {
                        "row_ids": [501, 502],
                        "user_row_id": 501,
                        "final_assistant_row_id": 502,
                        "complete": True,
                    },
                },
                "Cleanup survived",
                "complete",
            )
        ),
    )
    monkeypatch.setattr(server, "_goal_followup_after_turn", lambda *a, **k: None)
    monkeypatch.setattr(server, "_after_complete_turn", lambda *a, **k: None)
    monkeypatch.setattr(server, "_finalize_sidecar_settle_after_run", lambda *a, **k: None)
    monkeypatch.setattr(server, "_publish_session_control_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(server, "_release_sidecar_turn_lease", lambda *a, **k: None)
    monkeypatch.setattr(server, "_release_turn_scopes", lambda *a, **k: None)
    monkeypatch.setattr(
        server, "_release_hosted_room_turn_slot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cleanup boom"))
    )
    monkeypatch.setattr(server, "_post_turn_housekeeping", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_session_work", lambda target, **k: target())

    try:
        with pytest.raises(RuntimeError, match="cleanup boom"):
            server._run_prompt_submit("r3", "sid-s4-cleanup-err", session, "hi")
        service.drain_once()
        assert len(sender.jobs) == 1
        payload = sender.jobs[0]["payload"]
        assert payload["hermex.status"] == "complete"
        assert payload["hermex.destination"]["reply_row_id"] == 502
        assert payload["hermex.reply"]["text"] == "Cleanup survived"
    finally:
        service.close()


# ── S5a: Scrub-before-truncate, <= 3,800 B budget, outbox claim strip, home_alert row_id ──


def test_s5a_inline_reply_scrubs_secrets_before_truncation_and_enforces_3800b_budget():
    sub = {
        "installation_id": str(uuid.uuid4()),
        "connection_id": str(uuid.uuid4()),
        "preview_enabled": True,
    }
    run = {"run_id": str(uuid.uuid4()), "status": "complete", "started_at": 1800000000.0, "updated_at": 1800000010.0}
    scope = Scope("native", "default", "root-bot")

    # Secret straddling byte 1,800 AND another secret past 8,200 bytes.
    secret_boundary = "sk-ant-api03-SUPERSECRETTOKEN1234567890ABCDEF"
    secret_late = "ghp_LATESECRETTOKEN0987654321XYZ"
    prefix = "A" * (MAX_INLINE_REPLY_BYTES - 10)
    reply_text = f"{prefix} {secret_boundary} " + ("B" * 7000) + f" {secret_late}"

    preview = AlertPreview(
        title="Ava",
        reply=reply_text,
        reply_row_id=777,
        stored_session_id="tip-bot-2",
    )
    payload = alert_payload(sub, run, scope, preview=preview)
    payload["event_id"] = "a" * 64  # simulate outbox enqueue event_id

    # Destination v1 + canonical root + stored_session_id + reply_row_id preserved.
    dest = payload["hermex.destination"]
    assert dest["version"] == 1
    assert dest["canonical_root_id"] == "root-bot"
    assert dest["stored_session_id"] == "tip-bot-2"
    assert dest["reply_row_id"] == 777

    inline = payload["hermex.reply"]
    assert inline["role"] == "assistant"
    assert inline["row_id"] == 777
    assert inline["stored_session_id"] == "tip-bot-2"
    assert inline["truncated"] is True
    assert len(inline["text"].encode("utf-8")) <= MAX_INLINE_REPLY_BYTES
    # Zero partial secret prefix leaked across truncation boundary!
    assert "sk-ant" not in inline["text"]
    assert "SUPERSECRET" not in inline["text"]
    assert "ghp_" not in inline["text"]

    # Enforce <= 3,800 B under BOTH UTF-8 and ASCII-escaped JSON encodings.
    utf8_size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    ascii_size = len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
    assert utf8_size <= MAX_APNS_INLINE_PAYLOAD_BYTES
    assert ascii_size <= MAX_APNS_INLINE_PAYLOAD_BYTES


def test_s5a_inline_reply_emoji_multibyte_still_respects_3800b_budget():
    sub = {
        "installation_id": str(uuid.uuid4()),
        "connection_id": str(uuid.uuid4()),
        "preview_enabled": True,
    }
    run = {"run_id": str(uuid.uuid4()), "status": "complete", "started_at": 1800000000.0, "updated_at": 1800000010.0}
    scope = Scope("native_session", "default", "sess-emoji")
    preview = AlertPreview(title="Chat", reply="🎉✨🚀\n" * 600, reply_row_id=88, stored_session_id="sess-emoji")
    payload = alert_payload(sub, run, scope, preview=preview)
    payload["event_id"] = "b" * 64
    assert payload["hermex.reply"]["truncated"] is True
    assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_APNS_INLINE_PAYLOAD_BYTES
    assert len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) <= MAX_APNS_INLINE_PAYLOAD_BYTES


def test_s5a_outbox_claim_strips_hermex_reply_when_preview_disabled_after_enqueue(tmp_path):
    """If preview_enabled was turned off AFTER enqueue and BEFORE outbox claim, claim() must strip
    hermex.reply and redact aps.alert."""
    now = [1800000000.0]
    sender = Sender()
    service = PushService(tmp_path / "push-strip.sqlite3", sender, clock=lambda: now[0])
    scope = Scope("native", "default", "root-strip")
    ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
    try:
        service.register("p", scope, **ids, token="cc" * 32, environment="production", preview_enabled=True)
        run = service.start_run(scope)
        now[0] += 3
        preview = AlertPreview(
            title="Private Title",
            reply="Top secret inline body",
            reply_row_id=321,
            stored_session_id="tip-strip",
        )
        service.record(scope, run["run_id"], "done-1", "complete", preview=preview)

        # User disables previews BEFORE daemon claims the pending outbox job.
        service.refresh(
            "p", **ids, token="cc" * 32, environment="production",
            accepts_scope=lambda _: True, preview_enabled=False,
        )
        service.drain_once()
        assert len(sender.jobs) == 1
        delivered = sender.jobs[0]["payload"]
        assert "hermex.reply" not in delivered
        assert "Top secret" not in json.dumps(delivered)
        assert "Private Title" not in json.dumps(delivered)
        assert delivered["hermex.destination"]["reply_row_id"] == 321
        assert delivered["hermex.destination"]["stored_session_id"] == "tip-strip"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_s5a_session_home_alert_passes_exact_committed_row_id_and_never_infers_on_fallback(
    tmp_path, monkeypatch
):
    """session_home_alert attaches reply_row_id ONLY when an assistant reply row was genuinely
    committed via persisted_turn, and NEVER infers reply_row_id when emitting producer fallback text."""
    from gateway import session_home_alert
    from tests.gateway.test_session_home_alert import DECISION, _home

    home = await _home(tmp_path, monkeypatch, categories=("attention",))
    try:
        # Pre-seed an earlier assistant message in state.db so an inferring implementation would wrongly pick it.
        with SessionDB(db_path=tmp_path / "state.db") as writer:
            old_row_id = writer.append_message(home.ref.session_id, "assistant", "older message")

        # Case 1: Committed assistant reply opening with [NEEDS YOU] carries exact final_assistant_row_id.
        committed_result = {
            "final_response": "[NEEDS YOU] Approve Q3 budget.",
            "failed": False,
            "persisted_turn": {"final_assistant_row_id": 6543, "complete": True},
        }
        await session_home_alert.alert_for_producer_turn(
            home.authority, home.ref, {"payload": {}}, "[NEEDS YOU] Approve Q3 budget.", committed_result
        )
        home.service.drain_once()
        assert len(home.sender.jobs) == 1
        p1 = home.sender.jobs[0]["payload"]
        assert p1["hermex.destination"]["reply_row_id"] == 6543
        assert p1["hermex.destination"]["stored_session_id"] == home.ref.session_id
        assert p1["hermex.destination"]["canonical_root_id"] == home.ref.session_id
        assert p1["hermex.reply"]["row_id"] == 6543
        assert p1["hermex.reply"]["text"] == "Approve Q3 budget."

        # Case 2: Producer attention turn emitting fallback text (failed OR reply without [NEEDS YOU])
        # MUST NOT attach any reply_row_id (never inferred from old_row_id or mismatched reply).
        attention_row = {
            "request_id": "bot:cron-1",
            "payload": {
                "text": DECISION,
                "local_automation_v1": {"notification_category": "attention"},
            },
        }
        # 2a: Failed attention turn -> fallback attention_text, NO reply_row_id.
        await session_home_alert.alert_for_producer_turn(
            home.authority, home.ref, attention_row, "internal error", {"failed": True, "error": "boom"}
        )
        # 2b: Succeeded attention turn whose reply lacked [NEEDS YOU] -> fallback attention_text, NO reply_row_id.
        await session_home_alert.alert_for_producer_turn(
            home.authority,
            home.ref,
            attention_row,
            "Reviewed and noted.",
            {"failed": False, "persisted_turn": {"final_assistant_row_id": old_row_id + 10}},
        )
        home.service.drain_once()
        assert len(home.sender.jobs) == 3
        for fallback_job in home.sender.jobs[1:]:
            dest = fallback_job["payload"]["hermex.destination"]
            assert "reply_row_id" not in dest
            assert "hermex.reply" not in fallback_job["payload"]
    finally:
        home.service.close()
        home.db.close()


def test_s5a_inline_reply_omitted_when_reply_row_id_absent():
    """Fallback text without a committed assistant reply_row_id must never attach hermex.reply."""
    sub = {
        "installation_id": str(uuid.uuid4()),
        "connection_id": str(uuid.uuid4()),
        "preview_enabled": True,
    }
    run = {"run_id": str(uuid.uuid4()), "status": "complete", "started_at": 1800000000.0, "updated_at": 1800000010.0}
    scope = Scope("native", "default", "root-fallback")
    preview = AlertPreview(title="Ava", reply="Producer fallback notice", reply_row_id=None, stored_session_id="tip-1")
    payload = alert_payload(sub, run, scope, preview=preview)
    assert "reply_row_id" not in payload["hermex.destination"]
    assert "hermex.reply" not in payload


def test_s1a_live_payload_sanitizes_memory_context_and_trailing_whitespace(server, monkeypatch, tmp_path):
    """Paged live resume must apply sanitize_context(...).strip() on user/assistant rows like full read."""
    sid = "sid-s1a-sanitize"
    key = "sess-s1a-sanitize"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        persistence.sessions.create(NewSession(session_id=key, source="desktop"))
        with SessionDB(db_path=tmp_path / "state.db") as writer:
            writer.append_message(
                key,
                "user",
                "<memory-context>secret recalled note</memory-context>\n\nReal question   \n",
                timestamp=10.0,
            )
            writer.append_message(
                key,
                "assistant",
                "<memory-context>leaked block</memory-context>\nClean answer   \n",
                timestamp=11.0,
            )

        monkeypatch.setattr(
            persistence.messages, "read_conversation",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("full read")),
        )
        monkeypatch.setattr(server, "_get_db", lambda: persistence)

        session = {
            "agent": None,
            "created_at": 10.0,
            "history": [],
            "history_lock": threading.Lock(),
            "profile_home": None,
            "running": False,
            "session_key": key,
        }
        server._sessions[sid] = session

        payload = server._live_session_payload(
            sid, session, omit_messages=False, inline_images=False, include_info=False, message_limit=10
        )

    texts = [m["text"] for m in payload["messages"]]
    assert texts == ["Real question", "Clean answer"]
    for t in texts:
        assert "<memory-context>" not in t


def test_s1c_profile_skills_cache_refreshes_in_background_after_ttl(server, monkeypatch, tmp_path):
    """Cached profile skills older than 300s return immediately AND trigger an async background refresh."""
    from hermes_cli import banner

    home_prof = tmp_path / "profiles" / "ttl-prof"
    home_prof.mkdir(parents=True)
    server._invalidate_profile_skills_cache(None)

    calls = [0]
    refresh_gate = threading.Event()
    refresh_started = threading.Event()

    def scan_skills():
        calls[0] += 1
        if calls[0] == 1:
            return {"v1": ["old-skill"]}
        refresh_started.set()
        refresh_gate.wait(timeout=5.0)
        return {"v2": ["new-skill"]}

    monkeypatch.setattr(banner, "get_available_skills", scan_skills)
    sess = {"profile_home": str(home_prof)}

    # Cold miss kicks off initial warm. Watch the cache itself: a second read that crosses the end of
    # the scan may start another one, which is not what this test is about.
    resolved = str(home_prof.resolve())
    assert server._cached_profile_skills(sess) is None
    deadline = time.monotonic() + 3.0
    while resolved not in server._profile_skills_cache and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server._cached_profile_skills(sess) == {"v1": ["old-skill"]}
    assert calls[0] == 1

    # Age the entry past the 300s TTL: call MUST return stale snapshot immediately (no stall) AND trigger background refresh
    with server._profile_skills_lock:
        old_ts, old_skills = server._profile_skills_cache[resolved]
        server._profile_skills_cache[resolved] = (old_ts - server._PROFILE_SKILLS_TTL_SECONDS - 1.0, old_skills)

    t0 = time.perf_counter()
    immediate = server._cached_profile_skills(sess)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert immediate == {"v1": ["old-skill"]}
    assert elapsed_ms < 500.0
    assert refresh_started.wait(timeout=2.0)

    refresh_gate.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        refreshed = server._cached_profile_skills(sess)
        if refreshed == {"v2": ["new-skill"]}:
            break
        time.sleep(0.02)
    assert refreshed == {"v2": ["new-skill"]}
    assert calls[0] == 2


# ── S5b: Read-plane single-message mount, /messages/around 503 exclusion, keepalive=65, serial prompt.submit ──


def test_s5b_read_plane_single_message_route_excludes_around_and_uses_keepalive_65(tmp_path, monkeypatch):
    from hermes_cli import web_server_read_plane
    from tests.hermes_cli.test_web_server_read_plane import _seed_profile_env
    from tui_gateway import server as gw_server

    root = _seed_profile_env(tmp_path, monkeypatch)
    with SessionDB(db_path=root / "state.db") as db:
        row = db._conn.execute(
            "SELECT id FROM messages WHERE session_id = 'sess-rp-1' AND role = 'assistant' LIMIT 1"
        ).fetchone()
        assistant_id = int(row["id"])

    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "s5b-token")
    app = web_server_read_plane.create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "s5b-token"}

    with TestClient(app) as client:
        # Single-message GET succeeds on :9121
        ok = client.get(f"/api/sessions/sess-rp-1/messages/{assistant_id}", headers=headers)
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["session_id"] == "sess-rp-1"
        assert body["message"]["id"] == assistant_id
        assert body["message"]["content"] == "world from read plane"

        # Missing message returns real 404 (not 503)
        missing = client.get("/api/sessions/sess-rp-1/messages/999999", headers=headers)
        assert missing.status_code == 404

        # /messages/around remains excluded and returns 503 for nginx failover to :9120 (NOT 422!)
        around = client.get("/api/sessions/sess-rp-1/messages/around?row_id=1", headers=headers)
        assert around.status_code == 503

        # Mutating method stays blocked with 405
        post = client.post(f"/api/sessions/sess-rp-1/messages/{assistant_id}", headers=headers)
        assert post.status_code == 405

    # Verify uvicorn timeout_keep_alive=65 in run_read_plane
    captured_uvicorn: dict = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured_uvicorn.update(kw))
    monkeypatch.setattr(web_server_read_plane, "create_read_plane_app", lambda **kw: app)
    monkeypatch.setattr(web_server_read_plane, "_use_existing_home", lambda _h: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    web_server_read_plane.run_read_plane(host="127.0.0.1", port=9121)
    assert captured_uvicorn["timeout_keep_alive"] == 65

    # Verify prompt.submit remains serial (NOT in _LONG_HANDLERS)
    assert "prompt.submit" not in gw_server._LONG_HANDLERS
