"""Regression contracts for Track 1B B4, B5, and B7:
- B4: Off-loop prewarm of the server-bound compute_host HostSupervisor (respecting shutdown,
      crash-loop halt, and in-flight async respawn; keeping prompt.submit serial).
- B5: Bounded negative cache for agent.checkpoints.manager skipped_max_files covering BOTH
      checkpoint skip paths (_maybe_start_off_turn_seed and _take) + ensure_checkpoint fast path,
      invalidating on nested directory deletions even when the root directory mtime is unchanged.
- B7: HermexWidgetSync default page_size=100 compatibility for shipped Ava 3.31.2, opt-in
      negotiated page_size up to 500, and weak If-None-Match / if_revision+if_epoch 304
      validation across epoch, coverage, and page_size boundaries.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer, rpc  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tests.tui_gateway.test_mobile_widget_inbox import register


# =========================================================================
# B4: compute_host off-loop prewarm
# =========================================================================


def test_b4_prewarm_noop_when_turn_isolation_disabled_or_in_child(monkeypatch):
    from tui_gateway import server

    monkeypatch.setattr(server, "_compute_host_supervisor", None, raising=False)
    monkeypatch.setattr(server, "_compute_host_prewarm_inflight", False, raising=False)
    created = []
    monkeypatch.setattr(
        "tui_gateway.host_supervisor.HostSupervisor",
        lambda **kw: created.append(kw) or SimpleNamespace(is_running=lambda: True),
    )

    # Default turn_isolation=False -> strict no-op, no thread, no supervisor.
    monkeypatch.setattr(server, "_load_dashboard_process_isolation_config", lambda cfg=None: {"turn_isolation": False})
    assert server.prewarm_compute_host_async() is None
    assert server.prewarm_compute_host() is False
    assert created == []
    assert server._compute_host_supervisor is None

    # Inside compute-host child -> strict no-op even when config says turn_isolation=True.
    monkeypatch.setenv("HERMES_COMPUTE_HOST_CHILD", "1")
    monkeypatch.setattr(server, "_load_dashboard_process_isolation_config", lambda cfg=None: {"turn_isolation": True})
    assert server.prewarm_compute_host_async() is None
    assert server.prewarm_compute_host() is False
    assert created == []


def test_b4_prewarm_warms_server_bound_supervisor_off_loop_and_coalesces(monkeypatch):
    from tui_gateway import server

    monkeypatch.delenv("HERMES_COMPUTE_HOST_CHILD", raising=False)
    monkeypatch.setattr(server, "_compute_host_supervisor", None, raising=False)
    monkeypatch.setattr(server, "_compute_host_prewarm_inflight", False, raising=False)
    monkeypatch.setattr(
        server,
        "_load_dashboard_process_isolation_config",
        lambda cfg=None: {"turn_isolation": True, "compute_host_heartbeat_secs": 15, "compute_host_respawn_max": 3},
    )

    caller_tid = threading.get_ident()
    spawn_tids: list[int] = []
    gate = threading.Event()
    started = threading.Event()

    class FakeSupervisor:
        def __init__(self, **_kwargs):
            spawn_tids.append(threading.get_ident())
            started.set()
            gate.wait(timeout=3.0)
            self._running = True
            self.closing = False
            self.stopped_respawning = False
            self.respawn_pending = False

        def is_running(self) -> bool:
            return self._running

        def start(self) -> None:
            self._running = True

    monkeypatch.setattr("tui_gateway.host_supervisor.HostSupervisor", FakeSupervisor)

    t1 = server.prewarm_compute_host_async()
    assert t1 is not None
    assert started.wait(timeout=2.0)
    # Concurrent second call coalesces while first prewarm is in flight.
    t2 = server.prewarm_compute_host_async()
    assert t2 is None

    gate.set()
    t1.join(timeout=3.0)
    assert not t1.is_alive()
    assert len(spawn_tids) == 1
    assert spawn_tids[0] != caller_tid
    assert server._compute_host_supervisor is not None
    assert server._get_compute_host_supervisor() is server._compute_host_supervisor
    # Already warm -> fast no-op.
    assert server.prewarm_compute_host_async() is None
    assert server.prewarm_compute_host() is True


@pytest.mark.parametrize("flag", ["closing", "stopped_respawning", "respawn_pending"])
def test_b4_prewarm_respects_closing_crash_loop_and_async_respawn(monkeypatch, flag):
    from tui_gateway import server

    monkeypatch.delenv("HERMES_COMPUTE_HOST_CHILD", raising=False)
    monkeypatch.setattr(server, "_compute_host_prewarm_inflight", False, raising=False)
    monkeypatch.setattr(server, "_load_dashboard_process_isolation_config", lambda cfg=None: {"turn_isolation": True})

    starts = []
    sup = SimpleNamespace(
        is_running=lambda: False,
        start=lambda: starts.append(1),
        closing=(flag == "closing"),
        stopped_respawning=(flag == "stopped_respawning"),
        respawn_pending=(flag == "respawn_pending"),
    )
    monkeypatch.setattr(server, "_compute_host_supervisor", sup, raising=False)

    assert server.prewarm_compute_host_async() is None
    assert server.prewarm_compute_host() is False
    assert starts == []


def test_b4_http_lifespan_triggers_off_loop_prewarm_and_keeps_prompt_submit_serial(monkeypatch):
    from hermes_cli import web_server_app
    from tui_gateway import ws_read_lane

    assert "prompt.submit" not in ws_read_lane.READ_METHODS

    called = threading.Event()
    caller_tids: list[int] = []
    loop_tid = threading.get_ident()

    def _spy_prewarm():
        caller_tids.append(threading.get_ident())
        called.set()

    from tui_gateway import inbox_summaries

    monkeypatch.setattr(web_server_app, "_prewarm_compute_host_at_boot", _spy_prewarm)
    monkeypatch.setattr("hermes_cli.cloud_agents.machines.start_discovery", lambda _name: None)
    monkeypatch.setattr(inbox_summaries, "ensure_widget_attention_publisher", lambda: None)
    monkeypatch.setattr(inbox_summaries, "stop_widget_attention_publisher", lambda: None)

    async def _run():
        app = FastAPI()
        app.state.gateway_runner = object()
        async with web_server_app.http_lifespan(app):
            assert called.wait(timeout=2.0)

    asyncio.run(_run())
    assert caller_tids and caller_tids[0] != loop_tid


# =========================================================================
# B5: agent.checkpoints.manager negative cache
# =========================================================================


@pytest.mark.parametrize("off_turn_seed", [None, True, False])
def test_b5_negative_cache_covers_both_skip_paths_and_avoids_repeated_walks(tmp_path, monkeypatch, off_turn_seed):
    import agent.checkpoints.manager as cm

    cm.clear_max_files_skip_cache()
    proj = tmp_path / "huge_proj"
    sub = proj / "sub"
    sub.mkdir(parents=True)
    for i in range(8):
        (sub / f"f_{i}.txt").write_text(f"payload {i}\n", encoding="utf-8")

    monkeypatch.setattr(cm, "_MAX_FILES", 5)

    walk_calls = 0
    byte_calls = 0
    orig_walk = cm.count_dir_files_with_witnesses
    orig_bytes = cm.measure_non_excluded_bytes

    def _spy_walk(*args, **kwargs):
        nonlocal walk_calls
        walk_calls += 1
        return orig_walk(*args, **kwargs)

    def _spy_bytes(*args, **kwargs):
        nonlocal byte_calls
        byte_calls += 1
        return orig_bytes(*args, **kwargs)

    monkeypatch.setattr(cm, "count_dir_files_with_witnesses", _spy_walk)
    monkeypatch.setattr(cm, "measure_non_excluded_bytes", _spy_bytes)

    mgr1 = cm.CheckpointManager(enabled=True, off_turn_seed=off_turn_seed, background_seed_threshold_files=3)
    assert mgr1.ensure_checkpoint(str(proj), "turn-1") is False
    assert mgr1.last_status(str(proj))["status"] == "skipped_max_files"
    walks_after_first = walk_calls
    bytes_after_first = byte_calls
    assert walks_after_first >= 1

    # Turn 2 on same manager AND a brand-new manager instance MUST hit the negative cache
    # with ZERO filesystem walks and ZERO byte-measurement walks!
    mgr1.new_turn()
    assert mgr1.ensure_checkpoint(str(proj), "turn-2") is False
    assert mgr1.last_status(str(proj))["status"] == "skipped_max_files"
    assert walk_calls == walks_after_first
    assert byte_calls == bytes_after_first

    mgr2 = cm.CheckpointManager(enabled=True, off_turn_seed=off_turn_seed, background_seed_threshold_files=3)
    assert mgr2.ensure_checkpoint(str(proj), "turn-3") is False
    assert mgr2.last_status(str(proj))["status"] == "skipped_max_files"
    assert walk_calls == walks_after_first
    assert byte_calls == bytes_after_first

    # Direct calls to BOTH skip paths also hit the negative cache without walking!
    assert mgr2._maybe_start_off_turn_seed(str(proj), "direct-off-turn") is False
    assert mgr2._take(str(proj), "direct-take") is False
    assert walk_calls == walks_after_first


def test_b5_negative_cache_invalidates_on_nested_deletion_with_root_mtime_unchanged(tmp_path, monkeypatch):
    import agent.checkpoints.manager as cm

    cm.clear_max_files_skip_cache()
    proj = tmp_path / "nested_proj"
    deep = proj / "a" / "b" / "bucket"
    deep.mkdir(parents=True)
    files = []
    for i in range(8):
        p = deep / f"item_{i}.txt"
        p.write_text(f"v{i}\n", encoding="utf-8")
        files.append(p)

    # Settle mtimes slightly in the past so deletion produces a distinct mtime_ns.
    past_ns = time.time_ns() - 5_000_000_000
    for directory in (proj, proj / "a", proj / "a" / "b", deep):
        os.utime(directory, ns=(past_ns, past_ns))

    monkeypatch.setattr(cm, "_MAX_FILES", 5)
    root_mtime_before = os.stat(proj).st_mtime_ns

    mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
    assert mgr.ensure_checkpoint(str(proj), "initial-over-cap") is False
    assert mgr.last_status(str(proj))["status"] == "skipped_max_files"
    assert cm._cached_max_files_exceeded(str(proj)) is True

    # Delete 5 files deep inside a/b/bucket/ -> root directory mtime stays IDENTICAL!
    for p in files[:5]:
        p.unlink()
    assert os.stat(proj).st_mtime_ns == root_mtime_before

    # Negative cache MUST still invalidate because the nested witness dir's mtime changed!
    assert cm._cached_max_files_exceeded(str(proj)) is False
    mgr.new_turn()
    assert mgr.ensure_checkpoint(str(proj), "after-nested-delete") is True
    assert len(mgr.list_checkpoints(str(proj))) == 1


def test_b5_negative_cache_respects_ttl_expiration(tmp_path, monkeypatch):
    import agent.checkpoints.manager as cm

    cm.clear_max_files_skip_cache()
    proj = tmp_path / "ttl_proj"
    proj.mkdir()
    for i in range(7):
        (proj / f"f_{i}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(cm, "_MAX_FILES", 5)

    now = [1000.0]
    monkeypatch.setattr(cm.time, "monotonic", lambda: now[0])

    assert cm._check_exceeds_max_files(str(proj)) is True
    assert cm._cached_max_files_exceeded(str(proj)) is True

    now[0] += cm._MAX_FILES_SKIP_TTL_SECONDS + 1.0
    assert cm._cached_max_files_exceeded(str(proj)) is False


# =========================================================================
# B7: HermexWidgetSync negotiated page_size=500 + revision/epoch/coverage 304
# =========================================================================


def _seed_widget_chats(home, count: int) -> None:
    path = home / "profiles" / "ops" / "state.db"
    with SessionDB(db_path=path) as db:
        for n in range(count):
            sid = f"chat-{n:03}"
            db.create_session(sid, "desktop")
            db.append_message(sid, "assistant", f"reply {n}", timestamp=100.0 + n)


def test_b7_default_page_size_stays_100_for_ava_3312_compatibility(push_service, mobile_home, peer, monkeypatch):
    from hermes_cli import web_server

    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_widget_chats(mobile_home, count=125)
    params, _ = register(peer)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    client = TestClient(web_server.app)
    headers = {"Authorization": "Bearer " + params["read_token"]}

    resp = client.get("/api/mobile/widgets/snapshot?inbox=1", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 100
    assert body["next_cursor"] is not None
    # Cursor keeps the exact 4-key 3.31.2 shape when using default page_size=100.
    cursor_payload = json.loads(base64.urlsafe_b64decode(body["next_cursor"].encode()))
    assert set(cursor_payload) == {"offset", "grant", "revision", "epoch"}

    # Capability advertisement preserves widget_inbox == 1 and adds widget_inbox_page_size == 1.
    caps = rpc("mobile.capabilities")["result"]
    assert caps["feature_versions"]["widget_inbox"] == 1
    assert caps["feature_versions"]["widget_inbox_page_size"] == 1
    assert "widget_inbox_page_size" in caps["features"]


def test_b7_negotiated_page_size_up_to_500_and_strict_validation(push_service, mobile_home, peer, monkeypatch):
    from hermes_cli import web_server

    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_widget_chats(mobile_home, count=525)
    params, _ = register(peer)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    client = TestClient(web_server.app)
    headers = {"Authorization": "Bearer " + params["read_token"]}
    route = "/api/mobile/widgets/snapshot"

    # Opt-in page_size=500 fetches 500 items on page 1, remaining 26 (525 + ops-root) on page 2.
    p1_resp = client.get(route + "?inbox=1&page_size=500", headers=headers)
    assert p1_resp.status_code == 200
    p1 = p1_resp.json()
    assert len(p1["items"]) == 500
    assert p1["next_cursor"] is not None
    c1 = json.loads(base64.urlsafe_b64decode(p1["next_cursor"].encode()))
    assert c1["page_size"] == 500

    p2_resp = client.get(route, params={"inbox": "1", "page_size": "500", "cursor": p1["next_cursor"]}, headers=headers)
    assert p2_resp.status_code == 200
    p2 = p2_resp.json()
    assert len(p2["items"]) == 26
    assert p2["next_cursor"] is None
    assert p2["revision"] == p1["revision"]
    all_ids = [item["session_id"] for item in p1["items"] + p2["items"]]
    assert len(all_ids) == len(set(all_ids)) == 526

    # Following a 500-page cursor without repeating page_size adopts the cursor's page_size cleanly.
    p2_implicit = client.get(route, params={"inbox": "1", "cursor": p1["next_cursor"]}, headers=headers)
    assert p2_implicit.status_code == 200
    assert p2_implicit.json()["items"] == p2["items"]

    # Mismatched explicit page_size against cursor -> 400.
    assert client.get(
        route, params={"inbox": "1", "page_size": "200", "cursor": p1["next_cursor"]}, headers=headers
    ).status_code == 400

    # Invalid / out-of-range / duplicate page_size -> 400.
    for bad in (
        "?inbox=1&page_size=0",
        "?inbox=1&page_size=-1",
        "?inbox=1&page_size=501",
        "?inbox=1&page_size=abc",
        "?inbox=1&page_size=+500",
        "?inbox=1&page_size=100&page_size=200",
    ):
        assert client.get(route + bad, headers=headers).status_code == 400, bad


def test_b7_etag_and_if_revision_validate_epoch_and_coverage_before_304(push_service, mobile_home, peer, monkeypatch):
    from hermes_cli import web_server
    from tui_gateway import mobile_widget_inbox, server_requests

    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_widget_chats(mobile_home, count=5)
    params, _ = register(peer)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    client = TestClient(web_server.app)
    headers = {"Authorization": "Bearer " + params["read_token"]}
    route = "/api/mobile/widgets/snapshot"

    r500 = client.get(route + "?inbox=1&page_size=500", headers=headers)
    assert r500.status_code == 200
    body = r500.json()
    etag500 = r500.headers["etag"]
    revision = body["revision"]
    epoch = body["inbox_summary_scope"]["pending_epoch"]

    # Weak ETag comparison (W/"...") matches 304 for matching page_size + epoch + coverage.
    weak_etag = f"W/{etag500}" if not etag500.startswith("W/") else etag500
    r_weak = client.get(route + "?inbox=1&page_size=500", headers={**headers, "If-None-Match": weak_etag})
    assert r_weak.status_code == 304
    assert r_weak.headers["etag"] == etag500

    # Different page_size produces a distinct ETag (no cross-page-size 304 collision).
    r100 = client.get(route + "?inbox=1", headers={**headers, "If-None-Match": etag500})
    assert r100.status_code == 200
    etag100 = r100.headers["etag"]
    assert etag100 != etag500

    # Explicit if_revision + if_epoch is honored ONLY at default page_size (omitted or 100).
    r_rev_default = client.get(
        route,
        params={"inbox": "1", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    )
    assert r_rev_default.status_code == 304
    assert r_rev_default.headers["etag"] == etag100

    r_rev_100 = client.get(
        route,
        params={"inbox": "1", "page_size": "100", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    )
    assert r_rev_100.status_code == 304
    assert r_rev_100.headers["etag"] == etag100

    # Non-default page_size=500 MUST NOT short-circuit via if_revision (must return 200 so a client
    # upgrading from a 100-item snapshot gets the 500-item page & ETag, never a stale 304).
    r_rev_500 = client.get(
        route,
        params={"inbox": "1", "page_size": "500", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    )
    assert r_rev_500.status_code == 200
    assert r_rev_500.headers["etag"] == etag500

    # Bare if_revision WITHOUT if_epoch MUST NOT false-304 (cannot validate epoch!).
    r_bare = client.get(
        route, params={"inbox": "1", "if_revision": revision}, headers=headers
    )
    assert r_bare.status_code == 200

    # Invalid query shapes for if_revision / if_epoch -> 400.
    assert client.get(route, params={"inbox": "1", "if_epoch": epoch}, headers=headers).status_code == 400
    assert client.get(
        route, params={"inbox": "1", "cursor": "x", "if_revision": revision, "if_epoch": epoch}, headers=headers
    ).status_code == 400

    # Epoch change (e.g. gateway restart) MUST invalidate BOTH If-None-Match and if_revision+if_epoch!
    monkeypatch.setattr(server_requests, "inbox_epoch", lambda: "new-epoch-after-restart")
    assert client.get(route + "?inbox=1&page_size=500", headers={**headers, "If-None-Match": etag500}).status_code == 200
    assert client.get(
        route,
        params={"inbox": "1", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    ).status_code == 200

    # Incomplete coverage (pending_complete=False) MUST refuse 304 even with matching revision & epoch!
    monkeypatch.setattr(server_requests, "inbox_epoch", lambda: epoch)
    monkeypatch.setattr(
        mobile_widget_inbox,
        "summary_scope",
        lambda profile, *, replies_complete=None: {
            "profile": profile,
            "pending_scope": "process",
            "pending_complete": False,
            "pending_epoch": epoch,
            "replies_complete": True,
        },
    )
    degraded = client.get(route + "?inbox=1&page_size=500", headers=headers)
    assert degraded.status_code == 200
    degraded_etag = degraded.headers["etag"]
    assert client.get(
        route + "?inbox=1&page_size=500", headers={**headers, "If-None-Match": degraded_etag}
    ).status_code == 200
    assert client.get(
        route,
        params={"inbox": "1", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    ).status_code == 200


def test_b7_upgrade_from_100_snapshot_to_page_size_500_never_gets_stale_304(push_service, mobile_home, peer, monkeypatch):
    """P2-3: a client holding a 100-item snapshot + 4-key cursor upgrading to page_size=500 with
    if_revision+if_epoch must receive 200 with all items (never a stale 304 with an incompatible cursor)."""
    from hermes_cli import web_server

    monkeypatch.setattr("pathlib.Path.home", lambda: mobile_home.parent)
    _seed_widget_chats(mobile_home, count=125)
    params, _ = register(peer)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    client = TestClient(web_server.app)
    headers = {"Authorization": "Bearer " + params["read_token"]}
    route = "/api/mobile/widgets/snapshot"

    # Old client fetches default 100-item page (gets 4-key cursor).
    old_resp = client.get(route + "?inbox=1", headers=headers)
    assert old_resp.status_code == 200
    old_body = old_resp.json()
    assert len(old_body["items"]) == 100
    assert old_body["next_cursor"] is not None
    old_cursor = json.loads(base64.urlsafe_b64decode(old_body["next_cursor"].encode()))
    assert set(old_cursor) == {"offset", "grant", "revision", "epoch"}

    revision = old_body["revision"]
    epoch = old_body["inbox_summary_scope"]["pending_epoch"]

    # Upgraded client requests page_size=500 passing old if_revision + if_epoch -> MUST be 200 with all 126 items!
    upgraded = client.get(
        route,
        params={"inbox": "1", "page_size": "500", "if_revision": revision, "if_epoch": epoch},
        headers=headers,
    )
    assert upgraded.status_code == 200
    upgraded_body = upgraded.json()
    assert len(upgraded_body["items"]) == 126
    assert upgraded_body["next_cursor"] is None
    assert upgraded_body["revision"] == revision

    # Subsequent request with page_size=500 ETag returns 304 cleanly.
    r304 = client.get(
        route + "?inbox=1&page_size=500",
        headers={**headers, "If-None-Match": upgraded.headers["etag"]},
    )
    assert r304.status_code == 304
