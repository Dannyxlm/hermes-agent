"""Regression contracts for Track 1B B3: SWR cache keys, inbox batch auth, /api/status split,
family index & per-profile caching, skills.changes ledger memo + live Undo, model.options auth churn,
provider/accounts/usage non-blocking SWR, and context_breakdown prompt-tier caching."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest


def test_inbox_list_is_classified_as_slow_lane():
    from tui_gateway import ws_read_lane

    assert ws_read_lane.READ_METHODS["inbox.list"] == ws_read_lane.SLOW


def test_inbox_list_batches_cold_auth_preserves_cross_scope_counts_and_respects_mutation_epochs(tmp_path, monkeypatch):
    from cron.inbox import INBOX_MARKER
    from gateway import session_inbox, session_inbox_chats
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    session_inbox.invalidate_inbox_cache()

    with open_persistence(profile_scope(home=home), eager=True) as store:
        # Seed 1 scheduled cron inbox item and 12 unread user chats.
        store.sessions.create(NewSession(
            session_id="cron-1", source="cron",
            model_config={INBOX_MARKER: {"job_id": "j1", "job_name": "Brief", "delivered_at": 500.0, "preview": "hi"}},
        ))
        store.sessions.set_title("cron-1", "Morning Brief")
        store.messages.append("cron-1", NewMessage(role="assistant", content="Daily brief"))
        for i in range(12):
            sid = f"chat-{i:02d}"
            store.sessions.create(NewSession(session_id=sid, source="telegram"))
            store.sessions.set_title(sid, f"Chat {i}")
            store.sessions.set_read(sid, False)
            store.messages.append(sid, NewMessage(role="assistant", content=f"Reply {i}"))

        actor = SimpleNamespace(
            profile_id=str(home),
            subject="owner",
            capabilities=frozenset({"session:read", "session:control", "session:operator"}),
            transport_id="t1",
        )
        live_snap = session_inbox_chats.LiveInboxSnapshot(
            profile_id=str(home),
            native_transport=True,
            wake_transport=False,
            live_ids=frozenset(),
            live_running=frozenset(),
            live_open_asks=frozenset(),
            live_attention={},
            live_readable=frozenset(),
            live_controllable=frozenset(),
        )

        # Verify cold_inbox_auth_batch is called ONCE (no N+1 per-row lineage_owner calls).
        batch_calls = 0
        per_row_calls = 0
        orig_batch = store.bindings.cold_inbox_auth_batch
        orig_lineage_owner = store.bindings.lineage_owner

        def _counted_batch(ids):
            nonlocal batch_calls
            batch_calls += 1
            return orig_batch(ids)

        def _counted_lineage(sid):
            nonlocal per_row_calls
            per_row_calls += 1
            return orig_lineage_owner(sid)

        monkeypatch.setattr(store.bindings, "cold_inbox_auth_batch", _counted_batch)
        monkeypatch.setattr(store.bindings, "lineage_owner", _counted_lineage)

        # scope='scheduled' MUST still report accurate cross-scope counts['chats'] == 12!
        sched = session_inbox._list_scoped(
            store, actor, live_snap, limit=50, known_revision=None, scope="scheduled", scope_explicit=True,
        )
        assert sched["counts"] == {"all": 13, "chats": 12, "scheduled": 1}
        assert len(sched["items"]) == 1
        assert batch_calls == 1
        assert per_row_calls == 0

        # Calling scope='chats' immediately reuses the cached chat projection (zero extra batch calls)!
        chats = session_inbox._list_scoped(
            store, actor, live_snap, limit=50, known_revision=None, scope="chats", scope_explicit=True,
        )
        assert chats["counts"] == {"all": 13, "chats": 12, "scheduled": 1}
        assert len(chats["items"]) == 12
        assert batch_calls == 1

        # Mutation epoch invalidates the cache cleanly (e.g. marking a chat read drops counts['chats']).
        store.sessions.set_read("chat-00", True)
        session_inbox._bump_inbox_mutation_epoch(store)
        after = session_inbox._list_scoped(
            store, actor, live_snap, limit=50, known_revision=None, scope="scheduled", scope_explicit=True,
        )
        assert after["counts"] == {"all": 12, "chats": 11, "scheduled": 1}
        assert batch_calls == 2


def test_family_admissions_index_eliminates_temp_btree_and_preserves_200_node_default(tmp_path):
    import hermes_family as family
    from persistence_assembly import open_persistence, profile_scope

    home = tmp_path / "hermes"
    home.mkdir()
    with open_persistence(profile_scope(home=home), eager=True) as store:
        db_path = home / "state.db"
        assert store is not None

    with closing(sqlite3.connect(db_path)) as conn:
        indexes = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_session_admissions_target_seq" in indexes
        plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT CASE WHEN status='terminal' THEN outcome ELSE status END "
                "FROM session_admissions WHERE target_session_id=? ORDER BY seq DESC LIMIT 1",
                ("s1",),
            ).fetchall()
        )
        assert "idx_session_admissions_target_seq" in plan
        assert "TEMP B-TREE" not in plan.upper()

    # Verify default session_family limit stays 200 (not 40).
    import inspect

    sig = inspect.signature(family.Family.session_family)
    assert sig.parameters["limit"].default == 200


def test_family_per_profile_cache_isolates_profile_writes_and_caches_session_family(tmp_path, monkeypatch):
    import hermes_family as family
    from tests.test_hermes_family import fixture_db, launch, session
    from tui_gateway import methods_family, server

    family.invalidate_profile_cache()
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    p1.mkdir()
    p2.mkdir()
    for path, name in ((p1 / "state.db", "p1"), (p2 / "state.db", "p2")):
        with closing(fixture_db(path)) as db, db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id, role, content, tool_calls)")
            session(db, f"{name}-root")
            session(db, f"{name}-child")
            launch(db, f"{name}-child", profile=name, launcher_profile=name, launcher=f"{name}-root",
                   kind="lane", finished=1000.0, cause="success")
            db.execute("INSERT INTO messages(session_id,role,content) VALUES (?,'assistant','ok')", (f"{name}-child",))

    monkeypatch.setattr("hermes_cli.profiles.list_profile_names", lambda: ["p1", "p2"])
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: p1 if name == "p1" else p2)
    monkeypatch.setattr("tui_gateway.ws_legacy_fallback.connection_profile_home", lambda: None)
    monkeypatch.setattr(family, "mtime_is_racy", lambda _: False)

    reads: list[str] = []
    orig_read_meta = family.read_metadata

    def _counted_meta(conn, name, *args, **kwargs):
        reads.append(name)
        return orig_read_meta(conn, name, *args, **kwargs)

    monkeypatch.setattr(family, "read_metadata", _counted_meta)

    # First session.family read populates cache; second identical call hits cache with 0 SQLite reads.
    profs1, failed1 = methods_family._family_profiles(root=("p1", "p1-root"), since=900.0)
    assert not failed1
    assert reads == ["p1"]
    profs2, failed2 = methods_family._family_profiles(root=("p1", "p1-root"), since=900.0)
    assert not failed2
    assert reads == ["p1"]
    # Mutating returned snapshot must NEVER corrupt cached snapshot!
    profs1["p1"].sessions.clear()
    assert "p1-root" in profs2["p1"].sessions

    # Overview reads p1 & p2, then writing ONLY to p1 re-reads ONLY p1 (p2 stays cached!).
    reads.clear()
    methods_family._family_profiles(since=900.0)
    assert sorted(reads) == ["p1", "p2"]
    reads.clear()
    with closing(sqlite3.connect(p1 / "state.db")) as db, db:
        session(db, "p1-extra")
    methods_family._family_profiles(since=900.0)
    assert reads == ["p1"], f"expected only mutated profile p1 to re-read, got {reads}"


def test_skills_changes_memoizes_ledger_off_state_db_while_keeping_live_undo_eligibility(tmp_path, monkeypatch):
    from tools import skill_ledger
    import hermex_skill_changes as hsc
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    home = tmp_path / "hermes"
    skill_dir = home / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text("# v1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    skill_ledger._LEDGER_PARSE_CACHE.clear()
    hsc._DIFF_CACHE.clear()

    before = skill_ledger.snapshot_paths(skill_dir)
    skill_file.write_text("# v2\n", encoding="utf-8")
    after = skill_ledger.snapshot_paths(skill_dir)
    entry_id = skill_ledger.append_entry(
        "patch", "demo-skill", before=before, after=after,
        evidence={"review_committed": True, "capture_complete": True, "session_id": "s-skill", "title": "Updated demo"},
    )
    assert entry_id
    # Age mtime so it is settled (non-racy).
    lpath = skill_ledger.ledger_path()
    old_ns = time.time_ns() - 10_000_000_000
    os.utime(lpath, ns=(old_ns, old_ns))

    parse_calls = 0
    orig_parse = skill_ledger._parse_ledger_lines

    def _counted_parse(text):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(text)

    monkeypatch.setattr(skill_ledger, "_parse_ledger_lines", _counted_parse)

    with open_persistence(profile_scope(home=home), eager=True) as db:
        db.sessions.create(NewSession(session_id="s-skill", source="desktop"))
        first = hsc.list_changes(db, {"profile": "default", "session_id": "s-skill"}, "principal-1")
        assert len(first["items"]) == 1
        assert first["items"][0]["can_undo"] is True
        assert parse_calls == 1

        # Unrelated state.db write MUST NOT trigger ledger re-parse!
        db.sessions.create(NewSession(session_id="s-unrelated", source="desktop"))
        second = hsc.list_changes(db, {"profile": "default", "session_id": "s-skill"}, "principal-1")
        assert second["items"][0]["can_undo"] is True
        assert parse_calls == 1

        # External edit to SKILL.md on disk MUST immediately flip can_undo -> False WITHOUT re-parsing ledger!
        skill_file.write_text("# externally edited\n", encoding="utf-8")
        third = hsc.list_changes(db, {"profile": "default", "session_id": "s-skill"}, "principal-1")
        assert third["items"][0]["can_undo"] is False
        assert parse_calls == 1


def test_model_options_ignores_auth_json_token_churn_but_rebuilds_on_inventory_or_model_change(tmp_path, monkeypatch):
    from tui_gateway import server

    home = tmp_path / "work"
    home.mkdir()
    auth_path = home / "auth.json"
    auth_path.write_text(json.dumps({
        "active_provider": "anthropic",
        "providers": {"anthropic": {"access_token": "tok-1", "expires_at": 1000, "request_count": 1, "updated_at": 100}},
        "credential_pool": {"anthropic": [{"id": "a1", "priority": 0, "access_token": "tok-1", "last_used": 100}]},
    }))
    context = SimpleNamespace(current_provider="anthropic", current_model="sonnet")
    builds = []
    monkeypatch.setattr(server, "_profile_home", lambda name: home if name == "work" else None)
    monkeypatch.setattr(server, "_model_picker_context", lambda agent: context)
    monkeypatch.setattr(server, "_MODEL_OPTIONS_CACHE", {}, raising=False)
    monkeypatch.setattr(server, "_MODEL_OPTIONS_FILE_REVISIONS", {}, raising=False)
    monkeypatch.setattr("hermes_cli.inventory.build_model_options_payload", lambda ctx, **kw: (
        builds.append(kw) or {"providers": [{"slug": f"b-{len(builds)}"}]}
    ))

    def call():
        return server._methods["model.options"](1, {"profile": "work"})["result"]["providers"][0]["slug"]

    assert call() == "b-1"
    # Token refresh / request_count / updated_at churn in auth.json MUST stay cached!
    auth_path.write_text(json.dumps({
        "active_provider": "anthropic",
        "providers": {"anthropic": {"access_token": "tok-2-refreshed", "expires_at": 9999, "request_count": 42, "updated_at": 999}},
        "credential_pool": {"anthropic": [{"id": "a1", "priority": 0, "access_token": "tok-2-refreshed", "last_used": 999}]},
    }))
    assert call() == "b-1"

    # Structural change (adding a new provider / pool account) MUST rebuild!
    auth_path.write_text(json.dumps({
        "active_provider": "anthropic",
        "providers": {
            "anthropic": {"access_token": "tok-2-refreshed"},
            "openai-codex": {"access_token": "codex-1"},
        },
        "credential_pool": {"anthropic": [{"id": "a1", "priority": 0, "access_token": "tok-2-refreshed"}]},
    }))
    assert call() == "b-2"

    # Model selection change MUST rebuild!
    context.current_model = "opus"
    assert call() == "b-3"


def test_status_caches_static_reads_across_ticking_heartbeat_without_hiding_live_transitions(tmp_path, monkeypatch):
    from hermes_cli.web_routers import status as status_mod
    from hermes_cli.web_swr_cache import WEB_SWR_CACHE

    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: test\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    WEB_SWR_CACHE.clear()
    status_mod._CONFIGURED_PLATFORMS_CACHE.clear()

    batch_calls = 0
    pressure_calls = 0
    gw_state = {"updated_at": "2026-12-22T18:00:00Z", "running": True, "state": "running", "pid": 1234, "stale_s": None}
    db_status = {"status": "ok"}

    async def _fake_gw(_profile_dir, _health_url):
        return {
            "runtime": {"active_agents": 1},
            "gateway_running": gw_state["running"],
            "gateway_pid": gw_state["pid"],
            "gateway_state": gw_state["state"],
            "gateway_platforms": {},
            "gateway_exit_reason": None,
            "gateway_updated_at": gw_state["updated_at"],
            "gateway_heartbeat_stale_s": gw_state["stale_s"],
            "gateway_shared_with": None,
        }

    def _fake_batch(**_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        return {
            "local": {"version": "3.31.3", "config_version": 1, "latest_config_version": 1,
                      "can_update_hermes": True, "nous_session_valid": "valid"},
            "topology": {"profiles": [], "parked_profiles": [], "gateway_mode": "single",
                         "multiplex_standalone_reason": None, "gateways": {}, "profile_platforms": {}},
            "restart_drain_timeout": 30,
            "install_id": "inst-1",
            "shared_warning": False,
            "verified_extras": {},
            "hosted_move": None,
        }

    def _fake_pressure(_home):
        nonlocal pressure_calls
        pressure_calls += 1
        return {"memory": {"pressure": "ok"}, "disk": {"pressure": "ok"}}

    async def _fake_active_sessions():
        return 3

    monkeypatch.setattr(status_mod, "_resolve_gateway_status", _fake_gw)
    monkeypatch.setattr(status_mod, "_status_batch_reads_sync", _fake_batch)
    monkeypatch.setattr(status_mod, "_collect_advisory_pressure_sync", _fake_pressure)
    monkeypatch.setattr(status_mod, "_status_active_sessions", _fake_active_sessions)
    monkeypatch.setattr("gateway.readiness._probe_state_db", lambda _home: dict(db_status))

    r1 = asyncio.run(status_mod.get_status(request=None))
    assert r1["gateway_updated_at"] == "2026-12-22T18:00:00Z"
    assert r1["overall"] == "ok"
    assert batch_calls == 1 and pressure_calls == 1

    # Heartbeat ticks AND state.db changes: static batch + pressure MUST stay cached, while
    # the live updated_at ticks cleanly in the response!
    gw_state["updated_at"] = "2026-12-22T18:00:05Z"
    (home / "state.db").write_bytes(b"tick")
    r2 = asyncio.run(status_mod.get_status(request=None))
    assert r2["gateway_updated_at"] == "2026-12-22T18:00:05Z"
    assert batch_calls == 1 and pressure_calls == 1

    # Live readiness & heartbeat-stale transitions MUST surface IMMEDIATELY (never hidden by SWR)!
    gw_state["stale_s"] = 120.0
    gw_state["running"] = False
    gw_state["state"] = "stopped"
    db_status["status"] = "degraded"
    r3 = asyncio.run(status_mod.get_status(request=None))
    assert r3["gateway_running"] is False
    assert r3["gateway_heartbeat_stale_s"] == 120.0
    assert r3["components"]["storage"]["status"] == "degraded"
    assert r3["overall"] == "degraded"


def test_context_breakdown_reuses_prompt_tiers_across_turns_and_invalidates_on_real_input_change(tmp_path, monkeypatch):
    from agent import context_breakdown as cb

    home = tmp_path / "hermes"
    home.mkdir()
    (home / "SOUL.md").write_text("base soul")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))

    build_calls = 0

    def _fake_build_parts(agent):
        nonlocal build_calls
        build_calls += 1
        return {"stable": f"Identity {agent.model}", "context": "Rules", "volatile": ""}

    monkeypatch.setattr("agent.system_prompt.build_system_prompt_parts", _fake_build_parts)

    agent = SimpleNamespace(
        model="claude-sonnet", provider="anthropic", base_url="", platform="cli",
        session_id="s-ctx", tools=[], valid_tool_names=set(),
        _cached_system_prompt="cached-v1", _memory_enabled=False, _user_profile_enabled=False,
        skip_context_files=False, _context_cwd_is_launch_artifact=False,
    )
    b1 = cb.compute_session_context_breakdown(agent, [{"role": "user", "content": "turn 1"}])
    b2 = cb.compute_session_context_breakdown(agent, [{"role": "user", "content": "turn 1"}, {"role": "assistant", "content": "reply 1"}])
    assert build_calls == 1
    assert b2["estimated_total"] > b1["estimated_total"]

    # Changing a real prompt input (without any synthetic revision token!) MUST rebuild!
    agent._cached_system_prompt = "cached-v2"
    cb.compute_session_context_breakdown(agent, [{"role": "user", "content": "turn 1"}])
    assert build_calls == 2


def test_provider_accounts_usage_non_blocking_swr_when_refresh_false(tmp_path, monkeypatch):
    from plugins.cloudseed_mobile import provider_accounts as pa

    home = tmp_path / "hermes"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps({
        "credential_pool": {
            "anthropic": [{"id": "acc-1", "priority": 0, "access_token": "tok", "source": "oauth"}],
        },
    }))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("plugins.cloudseed_mobile.scope.profile_id", lambda: "default")
    monkeypatch.setattr("hermes_cli.auth._auth_file_path", lambda: home / "auth.json")
    monkeypatch.setattr("hermes_cli.auth._global_auth_file_path", lambda: None)

    pa._usage_cache.clear()
    pa._usage_jobs.clear()
    pa._usage_epochs.clear()

    # Seed a cached entry that is 120s old (> 60s TTL, < 900s SWR stale window).
    from agent.credential_pool import PooledCredential
    entry = PooledCredential.from_dict("anthropic", {"id": "acc-1", "priority": 0, "access_token": "tok", "source": "oauth"})
    key = pa._usage_key(home.resolve(), "anthropic", entry)
    stale_ts = time.monotonic() - 120.0
    pa._usage_cache[key] = (
        stale_ts,
        {"status": "available", "fetched_at": "2026-12-22T18:00:00Z", "stale": False,
         "refreshing": False, "windows": [{"kind": "session", "label": "Session", "used_percent": 12.0}], "message": None},
        stale_ts,
    )

    gate = threading.Event()
    started = threading.Event()

    def _slow_probe(_provider, _entry):
        started.set()
        gate.wait(timeout=3.0)
        return {"status": "available", "fetched_at": "2026-12-22T18:02:00Z", "stale": False,
                "refreshing": False, "windows": [{"kind": "session", "label": "Session", "used_percent": 25.0}], "message": None}

    monkeypatch.setattr(pa, "_probe_usage", _slow_probe)

    t0 = time.monotonic()
    res = pa.get_account_usage("anthropic", refresh=False)
    elapsed = time.monotonic() - t0
    try:
        # MUST return immediately (non-blocking SWR) while the slow probe runs in background!
        assert elapsed < 1.0, f"expected non-blocking SWR return, took {elapsed:.2f}s"
        assert started.wait(timeout=1.0)
        anth = next(p for p in res["providers"] if p["id"] == "anthropic")
        usage = anth["accounts"][0]["usage"]
        assert usage["stale"] is True
        assert usage["refreshing"] is True
    finally:
        gate.set()
        with pa._usage_lock:
            futs = [f for _, f in pa._usage_jobs.values()]
        if futs:
            from concurrent.futures import wait
            wait(futs, timeout=2.0)
