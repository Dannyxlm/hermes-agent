"""Regression tests for live session.resume lock release and session.context_breakdown caching."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from tui_gateway import context_breakdown_cache as cb_cache
from tui_gateway import server


def _make_live_session(sid: str, key: str, *, history=None, agent=None) -> dict:
    return {
        "session_key": key,
        "agent": agent,
        "history": list(history or [{"role": "user", "content": "hi"}]),
        "display_history_prefix": [],
        "history_lock": threading.Lock(),
        "transport": server._stdio_transport,
        "created_at": time.time(),
        "last_active": time.time(),
        "running": False,
        "cols": 80,
        "profile_home": None,
        "cwd": "/tmp",
    }


def _make_resume_ctx(rid: str, target: str) -> SimpleNamespace:
    return SimpleNamespace(
        rid=rid,
        target=target,
        cols=100,
        omit_messages=False,
        inline_images=True,
        defer_history=False,
        omit_info=True,
        profile_home=None,
        resume_mode="cold",
        message_limit=None,
    )


def test_live_resume_releases_global_resume_lock_before_history_read_and_serialization(monkeypatch):
    """A slow SQLite read in _live_visible_history on one live session must NOT block
    concurrent live resumes on other sessions behind _session_resume_lock."""
    slow_sid, slow_key = "sid-slow", "key-slow"
    fast_sid, fast_key = "sid-fast", "key-fast"
    slow_session = _make_live_session(slow_sid, slow_key)
    fast_session = _make_live_session(fast_sid, fast_key)

    monkeypatch.setitem(server._sessions, slow_sid, slow_session)
    monkeypatch.setitem(server._sessions, fast_sid, fast_session)
    monkeypatch.setattr(server, "_reattach_refusal", lambda rid, sid, sess: None)
    monkeypatch.setattr(server, "_cancel_ws_orphan_reap", lambda sid: None)
    monkeypatch.setattr(server, "_child_run_active", lambda key, home: False)
    monkeypatch.setattr(server, "_pending_approval_request_payload", lambda key: None)
    monkeypatch.setattr(server, "_pending_connection_request_payload", lambda sid: None)
    monkeypatch.setattr(server, "_open_requests", lambda sid: [])

    slow_entered = threading.Event()
    release_slow = threading.Event()
    lock_held_during_read = []
    lock_held_during_serialize = []

    def fake_visible_history(session, db, fallback):
        # Verify _session_resume_lock is NOT held by this thread during SQLite reads.
        acquired = server._session_resume_lock.acquire(blocking=False)
        lock_held_during_read.append(not acquired)
        if acquired:
            server._session_resume_lock.release()
        if session["session_key"] == slow_key:
            slow_entered.set()
            assert release_slow.wait(5), "slow live resume was never released"
        return list(fallback)

    def fake_history_to_messages(history, **kwargs):
        acquired = server._session_resume_lock.acquire(blocking=False)
        lock_held_during_serialize.append(not acquired)
        if acquired:
            server._session_resume_lock.release()
        return [{"role": m["role"], "text": m["content"]} for m in history]

    monkeypatch.setattr(server, "_live_visible_history", fake_visible_history)
    monkeypatch.setattr(server, "_history_to_messages", fake_history_to_messages)

    slow_result = {}

    def run_slow():
        slow_result["resp"] = server._resume_reuse_live(_make_resume_ctx("r-slow", slow_key), slow_sid, slow_session)

    t = threading.Thread(target=run_slow)
    t.start()
    try:
        assert slow_entered.wait(5)
        started = time.monotonic()
        fast_resp = server._resume_reuse_live(_make_resume_ctx("r-fast", fast_key), fast_sid, fast_session)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"concurrent live resume convoyed for {elapsed:.2f}s"
        assert fast_resp["result"]["session_id"] == fast_sid
        assert fast_resp["result"]["resumed"] == fast_key
        assert fast_resp["result"]["message_count"] == 1
    finally:
        release_slow.set()
        t.join(timeout=5)

    assert slow_result["resp"]["result"]["session_id"] == slow_sid
    assert lock_held_during_read == [False, False]
    assert lock_held_during_serialize == [False, False]


def test_live_resume_does_not_hold_resume_lock_waiting_on_history_lock(monkeypatch):
    """A running turn holding session['history_lock'] must not stall _session_resume_lock for peers."""
    busy_sid, busy_key = "sid-busy", "key-busy"
    busy_session = _make_live_session(busy_sid, busy_key)
    monkeypatch.setitem(server._sessions, busy_sid, busy_session)
    monkeypatch.setattr(server, "_reattach_refusal", lambda rid, sid, sess: None)
    monkeypatch.setattr(server, "_cancel_ws_orphan_reap", lambda sid: None)
    monkeypatch.setattr(server, "_child_run_active", lambda key, home: False)
    monkeypatch.setattr(server, "_pending_approval_request_payload", lambda key: None)
    monkeypatch.setattr(server, "_pending_connection_request_payload", lambda sid: None)
    monkeypatch.setattr(server, "_open_requests", lambda sid: [])

    busy_session["history_lock"].acquire()
    resumed = threading.Event()
    out = {}

    def run_busy():
        out["resp"] = server._resume_reuse_live(_make_resume_ctx("r-busy", busy_key), busy_sid, busy_session)
        resumed.set()

    t = threading.Thread(target=run_busy)
    t.start()
    try:
        # Give the worker time to pass _reattach_live_locked and block on busy_session["history_lock"].
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if server._session_resume_lock.acquire(blocking=False):
                server._session_resume_lock.release()
                break
            time.sleep(0.01)
        assert not resumed.is_set()
        assert server._session_resume_lock.acquire(blocking=False), (
            "_session_resume_lock must already be released before acquiring history_lock"
        )
        server._session_resume_lock.release()
    finally:
        busy_session["history_lock"].release()
        t.join(timeout=5)

    assert out["resp"]["result"]["session_id"] == busy_sid


def test_context_breakdown_cache_hits_and_invalidates(tmp_path, monkeypatch):
    """Repeated session.context_breakdown RPCs reuse cached output and invalidate on
    history, prompt, model/tool/compressor, or context-file changes."""
    cb_cache.clear_context_breakdown_cache()
    agents_file = tmp_path / "AGENTS.md"
    agents_file.write_text("Rule 1\n")

    comp = SimpleNamespace(context_length=200_000, last_prompt_tokens=1000, last_real_prompt_tokens=1000, compression_count=0)
    agent = SimpleNamespace(
        model="claude-opus-5-6",
        provider="anthropic",
        base_url="https://api.anthropic.com",
        platform="desktop",
        tools=[{"type": "function", "function": {"name": "read_file"}}],
        context_compressor=comp,
        _cached_system_prompt="You are Ava.",
        _system_prompt_revision=1,
        _memory_enabled=True,
        _user_profile_enabled=True,
        _memory_store=None,
        _turn_base_usage_anchor=None,
        _usage_anchor=None,
        skip_context_files=False,
        _context_cwd_is_launch_artifact=False,
    )
    sid = "sid-ctx-cache"
    session = _make_live_session(sid, "key-ctx-cache", history=[{"role": "user", "content": "hello"}], agent=agent)
    session["cwd"] = str(tmp_path)
    monkeypatch.setitem(server._sessions, sid, session)
    monkeypatch.setattr(server, "_set_session_context", lambda key: None)
    monkeypatch.setattr(server, "_clear_session_context", lambda tok: None)

    calls = {"breakdown": 0, "files": 0}

    def fake_breakdown(a, hist):
        calls["breakdown"] += 1
        return {
            "categories": [{"id": "conversation", "tokens": len(hist) * 10}],
            "context_max": a.context_compressor.context_length,
            "context_used": a.context_compressor.last_prompt_tokens,
            "context_percent": 1,
            "estimated_total": len(hist) * 10,
            "context_source": "provider_usage",
            "context_estimated": False,
            "model": a.model,
            "prompt_cache": None,
        }

    def fake_sources(a):
        calls["files"] += 1
        return [{"label": "AGENTS.md", "path": str(agents_file), "chars": agents_file.stat().st_size,
                 "est_tokens": 5, "loaded": True, "status": "loaded"}]

    monkeypatch.setattr("agent.context_breakdown.compute_session_context_breakdown", fake_breakdown)
    monkeypatch.setattr("agent.context_file_sources.context_file_sources_for_agent", fake_sources)
    monkeypatch.setattr("agent.prompt_cache_clock.cache_window_payload", lambda a: None)

    handler = server._methods["session.context_breakdown"]
    r1 = handler("r1", {"session_id": sid})["result"]
    r2 = handler("r2", {"session_id": sid})["result"]
    assert calls == {"breakdown": 1, "files": 1}
    assert r1 == r2
    # Mutating the returned copy must not corrupt the cached entry.
    r1["categories"].append({"id": "mutated", "tokens": 999})
    r3 = handler("r3", {"session_id": sid})["result"]
    assert calls == {"breakdown": 1, "files": 1}
    assert len(r3["categories"]) == 1

    # 1. History append invalidates.
    session["history"].append({"role": "assistant", "content": "world"})
    r4 = handler("r4", {"session_id": sid})["result"]
    assert calls == {"breakdown": 2, "files": 2}
    assert r4["estimated_total"] == 20

    # 2. Prompt revision change invalidates.
    agent._cached_system_prompt = "You are Ava v2."
    handler("r5", {"session_id": sid})
    assert calls == {"breakdown": 3, "files": 3}

    # 3. Model / config change invalidates.
    agent.model = "claude-sonnet-5-6"
    r6 = handler("r6", {"session_id": sid})["result"]
    assert calls == {"breakdown": 4, "files": 4}
    assert r6["model"] == "claude-sonnet-5-6"

    # 4. Context file edit on disk invalidates.
    agents_file.write_text("Rule 1\nRule 2 — updated on disk!\n")
    r7 = handler("r7", {"session_id": sid})["result"]
    assert calls == {"breakdown": 5, "files": 5}
    assert r7["context_files"][0]["chars"] == agents_file.stat().st_size


def test_context_breakdown_cache_is_bounded(monkeypatch):
    """Cache evicts LRU entries at _CACHE_MAX instead of growing unbounded."""
    cb_cache.clear_context_breakdown_cache()
    monkeypatch.setattr(cb_cache, "_CACHE_MAX", 4)
    agent = SimpleNamespace(model="m", provider="p", tools=[])
    for i in range(10):
        sess = {"session_key": f"s-{i}", "cwd": "/tmp", "profile_home": None}
        cb_cache.cached_context_breakdown(sess, agent, [], lambda i=i: {"estimated_total": i, "context_files": []})
    assert len(cb_cache._CACHE) == 4
