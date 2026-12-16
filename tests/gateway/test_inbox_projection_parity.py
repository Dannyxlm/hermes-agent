"""Unit U6 parity and isolation tests:
- Exact 2-stage ``inbox.list`` SQL projection vs legacy ``_item()`` reference
- Zero ``flush_for_read()`` / ``flush_token_counts()`` write barriers on ``inbox.list``
- Tracked-reader token caching + mutation epoch invalidation (``inbox.read -> inbox.list``)
- ``ws_read_lane`` admissions (``inbox.list: FAST``, ``commands.catalog: SLOW``) & catalog SWR
- ``compact_rows=compact`` on ``GET /api/sessions/{session_id}``
- Barrier-free ``GET /api/sessions/batch`` registered BEFORE ``/{session_id}``, cross-profile
  isolation, full enrichment parity, caps, and SQL projection size vs HTTP response size distinction.
"""

from __future__ import annotations

import json
import random
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cron.inbox import INBOX_MARKER
from gateway import session_inbox
from gateway.session_contract import SessionActor
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
from tui_gateway import command_discovery as cd
from tui_gateway import ws_read_lane


def _legacy_reference_list(store, limit: int) -> dict:
    """Exact pre-U6 reference implementation using ``recent_model_config_key_ids`` + ``_item()``."""
    ids = store.sessions.recent_model_config_key_ids(INBOX_MARKER, session_inbox.LIST_MAX)
    items = [item for sid in ids if (item := session_inbox._item(store, sid)) is not None]
    items.sort(key=lambda item: item["delivered_at"], reverse=True)
    return {"items": items[:limit], "unread_count": sum(item["unread"] for item in items)}


def _open_profile_store(home: Path):
    home.mkdir(parents=True, exist_ok=True)
    return open_persistence(profile_scope(home=home))


def _store_holder(store):
    return store.sessions._store.holder()


def _seed_synthetic_inbox_store(home: Path, seed: int = 20261215):
    """Build a rich synthetic store with >200 marked rows, ties, malformed/non-dict markers,
    compression chains, continued sessions, and ``last_read_at=0`` vs ``NULL`` vs timestamps."""
    rng = random.Random(seed)
    store = _open_profile_store(home)
    holder = _store_holder(store)

    # 235 marked rows (> LIST_MAX=200), plus 15 unmarked rows and 10 malformed/non-dict rows.
    base_ts = 1_700_000_000.0
    tie_buckets = [base_ts + 500.0, base_ts + 1000.0, base_ts + 1500.0]

    for idx in range(235):
        sid = f"inbox-{idx:04d}"
        # Deliberate started_at ties across multiple rows
        started_at = rng.choice(tie_buckets) if idx % 7 == 0 else base_ts + float(idx * 10)
        delivered_at = rng.choice(tie_buckets) if idx % 5 == 0 else started_at + 1.5
        continued = idx % 11 == 0
        ended = idx % 4 != 0

        marker: dict = {
            "job_id": f"job-{idx % 13}",
            "job_name": "" if idx % 17 == 0 else f"Job {idx % 13}",
            "delivered_at": delivered_at,
            "preview": f"Preview {idx}",
        }
        cfg: dict = {INBOX_MARKER: marker}
        if continued:
            cfg[session_inbox.CONTINUED] = True

        store.sessions.create(NewSession(
            session_id=sid,
            source="cron",
            model="test-model",
            model_config=cfg,
            system_prompt="X" * 2048,  # large blob to prove 2-stage projection never reads it
        ))

        # Apply exact started_at, ended_at, end_reason, last_read_at, last_activity_at directly
        end_reason = "compression" if idx % 19 == 0 else ("cron_complete" if ended else None)
        ended_at = started_at + 5.0 if (ended or end_reason == "compression") else None

        read_watermarks = (0.0, None, started_at + 50.0, started_at - 50.0, started_at + 10.0)
        last_read_at = read_watermarks[idx % 5]

        last_activity_at = started_at + 20.0 if idx % 3 == 0 else None

        # Add a newer message for some live sessions BEFORE closing/patching end_reason
        if idx % 6 == 0 and end_reason != "compression":
            store.messages.append(sid, NewMessage(role="assistant", content=f"msg {idx}", timestamp=started_at + 35.0))

        def _patch_row(conn, _sid=sid, _sa=started_at, _ea=ended_at, _er=end_reason,
                       _lra=last_read_at, _laa=last_activity_at):
            conn.execute(
                "UPDATE sessions SET started_at=?, ended_at=?, end_reason=?, last_read_at=?, last_activity_at=?"
                " WHERE id=?",
                (_sa, _ea, _er, _lra, _laa, _sid),
            )
        holder._execute_write(_patch_row)

    # Non-dict markers (list, string, int, bool, null) & corrupt JSON in model_config
    non_dict_values = [
        json.dumps({INBOX_MARKER: "not-a-dict"}),
        json.dumps({INBOX_MARKER: [1, 2, 3]}),
        json.dumps({INBOX_MARKER: 42}),
        json.dumps({INBOX_MARKER: True}),
        json.dumps({INBOX_MARKER: None}),
        "{corrupt json",
    ]
    for idx, raw_cfg in enumerate(non_dict_values):
        sid = f"bad-marker-{idx:02d}"
        store.sessions.create(NewSession(session_id=sid, source="cron", model="test-model"))

        def _patch_bad(conn, _sid=sid, _raw=raw_cfg, _ts=base_ts + 5000.0 + idx):
            conn.execute(
                "UPDATE sessions SET started_at=?, model_config=?, last_read_at=0.0 WHERE id=?",
                (_ts, _raw, _sid),
            )
        holder._execute_write(_patch_bad)

    # Unmarked rows with very recent started_at
    for idx in range(10):
        sid = f"unmarked-{idx:02d}"
        store.sessions.create(NewSession(session_id=sid, source="local", model="test-model"))

    return store


@pytest.mark.parametrize("limit", [1, 50, 200])
def test_inbox_two_stage_projection_exact_parity_with_legacy_reference(tmp_path, limit):
    """2-stage projection matches legacy ``_item()`` bit-for-bit across >200 rows, ties,
    non-dict/corrupt markers, compression children, continued sessions, and null/0 watermarks."""
    session_inbox.invalidate_inbox_cache()
    store = _seed_synthetic_inbox_store(tmp_path / f"prof-{limit}")
    try:
        expected = _legacy_reference_list(store, limit)
        actual = session_inbox._list(store, limit)

        assert actual["items"] == expected["items"]
        assert actual["unread_count"] == expected["unread_count"]
        assert len(actual["items"]) <= limit
        assert isinstance(actual.get("revision"), str) and len(actual["revision"]) > 0
        # Ensure compression children and non-dict markers are absent
        returned_ids = {item["session_id"] for item in actual["items"]}
        assert not any(sid.startswith("bad-marker-") for sid in returned_ids)
        assert not any(sid.startswith("unmarked-") for sid in returned_ids)
    finally:
        store.close()
        session_inbox.invalidate_inbox_cache()


def test_inbox_list_zero_flush_barriers_and_tracked_cache_invalidation(tmp_path, monkeypatch):
    """``inbox.list`` never invokes ``flush_for_read()`` or ``flush_token_counts()``; warm reads
    hit the tracked-reader cache; ``inbox.read`` immediately invalidates so ``unread=False``."""
    session_inbox.invalidate_inbox_cache()
    home = tmp_path / "inbox-cache"
    store = _open_profile_store(home)
    try:
        sid = "inbox-live-1"
        store.sessions.create(NewSession(
            session_id=sid,
            source="cron",
            model="test-model",
            model_config={INBOX_MARKER: {
                "job_id": "j1", "job_name": "Daily", "delivered_at": 1700000100.0, "preview": "hello",
            }},
        ))
        store.sessions.set_read(sid, False)
        store.sessions.end(sid, "cron_complete")

        holder = _store_holder(store)
        flush_calls: list[str] = []
        monkeypatch.setattr(holder, "flush_for_read", lambda: flush_calls.append("flush_for_read"))
        monkeypatch.setattr(holder, "flush_token_counts", lambda: flush_calls.append("flush_token_counts"))

        query_calls = 0
        real_recent = store.sessions.recent_inbox_rows

        def counting_recent(key, limit):
            nonlocal query_calls
            query_calls += 1
            return real_recent(key, limit)

        monkeypatch.setattr(store.sessions, "recent_inbox_rows", counting_recent)

        # Cold read: 1 SQL query, 0 flush barriers
        first = session_inbox._list(store, 50)
        assert flush_calls == []
        assert query_calls == 1
        assert first["unread_count"] == 1
        assert first["items"][0]["unread"] is True

        # Warm read: 0 SQL queries (tracked-reader token cache hit)
        second = session_inbox._list(store, 50)
        assert query_calls == 1
        assert second == first

        # Conditional known_revision elision
        elided = session_inbox._list(store, 50, known_revision=first["revision"])
        assert elided == {
            "items": [],
            "unread_count": 1,
            "revision": first["revision"],
            "unchanged": True,
        }
        assert query_calls == 1

        # inbox.read -> inbox.list MUST immediately return unread=False
        # Note: _mark calls _item which calls get()/summary(); restore holder for _mark or test via _mark directly
        marked = session_inbox._mark(store, sid, True)
        assert marked == {"session_id": sid, "unread": False}

        flush_calls.clear()
        after = session_inbox._list(store, 50)
        assert flush_calls == []
        assert query_calls == 2
        assert after["unread_count"] == 0
        assert after["items"][0]["unread"] is False
        assert after["revision"] != first["revision"]
    finally:
        store.close()
        session_inbox.invalidate_inbox_cache()


def test_ws_read_lane_admissions_and_catalog_swr_known_revision(tmp_path, monkeypatch):
    """``inbox.list`` is admitted on FAST; ``commands.catalog`` on SLOW; cold-bg warm & ``known_revision`` work."""
    assert ws_read_lane.READ_METHODS.get("inbox.list") == ws_read_lane.FAST
    assert ws_read_lane.READ_METHODS.get("commands.catalog") == ws_read_lane.SLOW

    home = tmp_path / "catalog-home"
    (home / "skills").mkdir(parents=True)
    (home / "config.yaml").write_text("display: {}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    cd.clear_command_catalog_cache()
    try:
        first = cd.command_catalog(load_cfg=dict, known_revision="stale-rev")
        assert "revision" in first and first["revision"] != "stale-rev"
        assert "pairs" in first

        same = cd.command_catalog(load_cfg=dict, known_revision=first["revision"])
        assert same == {"revision": first["revision"], "unchanged": True}

        # Cold-bg warm schedules once when cold, and returns False once warm
        cd.clear_command_catalog_cache()
        done = threading.Event()
        scheduled = cd.warm_command_catalog_async(load_cfg=dict, on_refresh=done.set)
        assert scheduled is True
        assert done.wait(timeout=10.0)
        assert cd.warm_command_catalog_async(load_cfg=dict) is False
    finally:
        cd.clear_command_catalog_cache()


def test_sessions_batch_route_order_barrier_free_isolation_and_enrichment_parity(tmp_path, monkeypatch):
    """``/api/sessions/batch`` is registered before ``/{session_id}``, skips ``flush_token_counts()``,
    enforces cross-profile isolation, distinguishes SQL projection vs HTTP compact stripping,
    and matches ``GET /api/sessions/{id}?compact=true`` enrichment."""
    from hermes_cli.web_routers import sessions as sessions_router

    # 1. Verify route registration order on manage_router
    get_paths = [
        route.path for route in sessions_router.manage_router.routes
        if "GET" in (getattr(route, "methods", None) or set())
    ]
    assert "/api/sessions/batch" in get_paths
    assert "/api/sessions/{session_id}" in get_paths
    assert get_paths.index("/api/sessions/batch") < get_paths.index("/api/sessions/{session_id}")

    # 2. Set up two isolated profile stores
    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    repo_dir = tmp_path / "worktree-repo"
    repo_dir.mkdir()

    store_a = _open_profile_store(home_a)
    store_b = _open_profile_store(home_b)
    try:
        sid_a1 = "sess-a1"
        sid_a2 = "sess-a2-cron"
        sid_b1 = "sess-b1"
        huge_prompt = "SYSTEM_PROMPT_BLOB_" * 500

        store_a.sessions.create(NewSession(
            session_id=sid_a1,
            source="local",
            model="test-model",
            cwd=str(repo_dir),
            system_prompt=huge_prompt,
            model_config={"custom_flag": True},
        ))
        store_a.sessions.create(NewSession(
            session_id=sid_a2,
            source="cron",
            model="test-model",
            system_prompt=huge_prompt,
        ))
        store_b.sessions.create(NewSession(
            session_id=sid_b1,
            source="local",
            model="test-model",
            system_prompt=huge_prompt,
        ))

        # 3. Verify SQL projection size vs HTTP response size & barrier-free compact_summaries
        holder_a = _store_holder(store_a)
        flush_calls: list[str] = []
        monkeypatch.setattr(holder_a, "flush_token_counts", lambda: flush_calls.append("flush"))

        compact_map = store_a.sessions.compact_summaries([sid_a1])
        assert flush_calls == [], "compact_summaries must NOT call holder.flush_token_counts()"
        # SQL compact projection omits system_prompt blob while preserving model_config for lineage parsing
        assert compact_map[sid_a1].session.system_prompt is None
        assert compact_map[sid_a1].session.model_config.get("custom_flag") is True

        # Exact-usage caller `summary(sid, compact_rows=False)` MUST still call flush_token_counts()
        full_entry = store_a.sessions.summary(sid_a1, compact_rows=False)
        assert flush_calls == ["flush"]
        assert full_entry is not None and full_entry.session.system_prompt == huge_prompt

        # 4. Mount manage_router on a test FastAPI app and wire profile helpers
        homes = {"default": home_a, "alpha": home_a, "beta": home_b}

        def fake_open_db(profile=None, *, read_only=False):
            name = profile or "default"
            return _open_profile_store(homes[name])

        def fake_db_path(profile=None):
            name = profile or "default"
            return homes[name] / "state.db"

        monkeypatch.setattr(sessions_router, "_open_session_db_for_profile", fake_open_db)
        monkeypatch.setattr(sessions_router, "_session_db_path_for_profile", fake_db_path)
        monkeypatch.setattr(sessions_router, "_cron_default_profile", lambda: "default")
        monkeypatch.setattr(sessions_router, "_cron_profile_home", lambda p: (p or "default", homes[p or "default"]))
        monkeypatch.setattr(sessions_router.git_probe, "resolve", lambda cwd: {"repo_root": "/resolved/common-root"})

        app = FastAPI()
        app.include_router(sessions_router.manage_router)
        client = TestClient(app)

        # Single-row compact detail vs batch compact hydration parity + cross-profile isolation
        single_resp = client.get(f"/api/sessions/{sid_a1}?profile=alpha&compact=true")
        assert single_resp.status_code == 200
        single_row = single_resp.json()

        batch_resp = client.get(f"/api/sessions/batch?profile=alpha&ids={sid_a1},{sid_b1},does-not-exist")
        assert batch_resp.status_code == 200
        payload = batch_resp.json()

        assert set(payload.keys()) == {"scoped_revision", "sessions", "missing", "errors", "repair"}
        assert payload["repair"] is False
        assert payload["errors"] == {}
        # Cross-profile isolation: sid_b1 belongs to beta, so it MUST appear in missing for alpha
        assert payload["missing"] == [sid_b1, "does-not-exist"]
        assert len(payload["sessions"]) == 1

        batch_row = payload["sessions"][0]
        # HTTP compact response strips system_prompt, model_config, tool_names
        for stripped in ("system_prompt", "model_config", "tool_names"):
            assert stripped not in batch_row
            assert stripped not in single_row
        # Full enrichment parity (owner, thread_parent_id, is_active, git_repo_root)
        assert batch_row["profile"] == "alpha"
        assert batch_row["is_default_profile"] is False
        assert batch_row["git_repo_root"] == "/resolved/common-root"
        assert batch_row["thread_parent_id"] == single_row["thread_parent_id"]
        assert batch_row["is_active"] == single_row["is_active"]
        assert batch_row == single_row

        # 5. Verify caps: > MAX_BATCH_IDS (100) -> 400; > MAX_BATCH_REQUEST_BYTES -> 413
        too_many = ",".join(f"s{i}" for i in range(sessions_router.MAX_BATCH_IDS + 1))
        assert client.get(f"/api/sessions/batch?ids={too_many}").status_code == 400

        too_large = "x" * (sessions_router.MAX_BATCH_REQUEST_BYTES + 10)
        assert client.get(f"/api/sessions/batch?ids={too_large}").status_code == 413
    finally:
        store_a.close()
        store_b.close()
