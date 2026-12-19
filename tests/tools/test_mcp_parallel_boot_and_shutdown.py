"""Tests for MCP protocol-hint caching and fast concurrent MCP shutdown (PR0D / U17)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from gateway import run as gateway_run
from tools.mcp import protocol_hints
from tools.mcp.connection import MCPServerTask
from tools.mcp.models import get_runtime_store
from tools.mcp.runtime import (
    _ensure_mcp_loop,
    _kill_orphaned_mcp_children,
    _orphan_stdio_pid_servers,
    _orphan_stdio_pids,
    shutdown_mcp_servers,
)


@pytest.fixture(autouse=True)
def _reset_protocol_hint_cache():
    protocol_hints.clear_memory_cache()
    yield
    protocol_hints.clear_memory_cache()


# ── Speedup 2B: MCP protocol hint cache ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_negotiate_session_caches_legacy_hint_and_skips_discover_on_restart(
    tmp_path, monkeypatch
):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    calls: list[str] = []

    class LegacyOnlySession:
        async def discover(self):
            calls.append("discover")
            raise RuntimeError("JSON-RPC -32601 Method not found")

        async def initialize(self):
            calls.append("initialize")
            return SimpleNamespace(capabilities=None)

    cfg = {"url": "https://mcp.example.test/v1", "protocol": "auto"}
    task = MCPServerTask("example_http")
    task._config = cfg

    # Cold boot: tries server/discover, falls back to initialize, persists legacy hint.
    await task._negotiate_session(LegacyOnlySession(), connect_timeout=2.0)
    assert calls == ["discover", "initialize"]
    hint_file = home / "cache" / "mcp_protocol_hints.json"
    assert hint_file.is_file()
    assert protocol_hints.get_protocol_hint("example_http", cfg, home=home) == "legacy"

    # Simulate fresh process boot (clear in-memory cache; read from disk).
    protocol_hints.clear_memory_cache()
    calls.clear()
    task2 = MCPServerTask("example_http")
    task2._config = cfg
    await task2._negotiate_session(LegacyOnlySession(), connect_timeout=2.0)
    assert calls == ["initialize"], "warm restart must skip wasted server/discover round-trip"


@pytest.mark.asyncio
async def test_negotiate_session_clears_stale_legacy_hint_and_falls_back_to_discover(
    tmp_path, monkeypatch
):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    cfg = {"url": "https://upgraded.example.test/v1", "protocol": "auto"}
    protocol_hints.record_protocol_hint("upgraded_srv", cfg, "legacy", home=home)

    calls: list[str] = []

    class DiscoverOnlySession:
        async def initialize(self):
            calls.append("initialize")
            raise RuntimeError("legacy initialize disabled")

        async def discover(self):
            calls.append("discover")
            return SimpleNamespace(capabilities=None)

    task = MCPServerTask("upgraded_srv")
    task._config = cfg
    await task._negotiate_session(DiscoverOnlySession(), connect_timeout=2.0)

    assert calls == ["initialize", "discover"]
    assert protocol_hints.get_protocol_hint("upgraded_srv", cfg, home=home) is None


def test_protocol_hint_isolated_per_profile_and_respects_ttl(tmp_path):
    home_a = tmp_path / "profile_a"
    home_b = tmp_path / "profile_b"
    home_a.mkdir()
    home_b.mkdir()
    cfg = {"url": "https://shared.example.test/mcp"}

    protocol_hints.record_protocol_hint("srv", cfg, "legacy", home=home_a)
    assert protocol_hints.get_protocol_hint("srv", cfg, home=home_a) == "legacy"
    assert protocol_hints.get_protocol_hint("srv", cfg, home=home_b) is None
    assert protocol_hints.get_protocol_hint("srv", cfg, home=home_a, ttl_seconds=-1.0) is None


# ── Speedup 6: Fast concurrent MCP shutdown ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mcp_server_task_shutdown_bounds_stuck_task_within_grace_timeout():
    task = MCPServerTask("stuck_stdio")
    task._shutdown_event = asyncio.Event()
    task._reconnect_event = asyncio.Event()
    task._ready = asyncio.Event()
    task._ready.set()

    never_exits_on_event = asyncio.Event()

    async def stuck_loop():
        await never_exits_on_event.wait()

    task._task = asyncio.create_task(stuck_loop())
    started = time.monotonic()
    await asyncio.wait_for(task.shutdown(timeout=0.25), timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"shutdown exceeded bounded grace window ({elapsed:.2f}s)"
    assert task._task.done()
    assert not task._ready.is_set()
    assert task.session is None


def test_shutdown_mcp_servers_runs_servers_concurrently_within_budget():
    store = get_runtime_store()
    _ensure_mcp_loop()

    entered: set[str] = set()
    all_entered = threading.Event()
    received_timeouts: list[float] = []

    class _StubServer:
        def __init__(self, name: str):
            self.name = name

        async def shutdown(self, *, timeout: float = 1.5):
            received_timeouts.append(timeout)
            entered.add(self.name)
            if len(entered) == 4:
                all_entered.set()
            # Yield briefly until sibling shutdown coroutines have entered concurrently.
            deadline = time.monotonic() + 2.0
            while not all_entered.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0)

    stubs: dict[str, Any] = {f"stub_{i}": _StubServer(f"stub_{i}") for i in range(4)}
    with store.lock:
        for key, srv in stubs.items():
            store.servers[key] = srv
            store.scope_keys[key] = None

    started = time.monotonic()
    shutdown_mcp_servers(timeout=2.0)
    elapsed = time.monotonic() - started

    assert all_entered.is_set(), "all 4 MCP servers must shut down concurrently"
    assert elapsed < 1.8, f"MCP shutdown took too long ({elapsed:.2f}s)"
    assert all(t <= 1.5 for t in received_timeouts)
    with store.lock:
        assert not any(k in store.servers for k in stubs)


@pytest.mark.platforms("posix")
def test_kill_orphaned_mcp_children_returns_promptly_without_2s_sleep():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import signal; signal.pause()"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    store = get_runtime_store()
    try:
        with store.lock:
            _orphan_stdio_pids.add(proc.pid)
            _orphan_stdio_pid_servers[proc.pid] = "test-orphan"
        started = time.monotonic()
        _kill_orphaned_mcp_children(grace_s=1.0)
        elapsed = time.monotonic() - started
        proc.wait(timeout=2.0)
        assert elapsed < 0.8, f"orphan reap waited unnecessarily ({elapsed:.2f}s vs expected < 0.8s)"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


@pytest.mark.asyncio
async def test_shutdown_mcp_servers_nonblocking_tears_down_profiles_concurrently(
    tmp_path, monkeypatch
):
    homes = []
    for name in ("default", "alpha", "beta"):
        p = tmp_path / name
        p.mkdir()
        homes.append((name, p))

    barrier = threading.Barrier(3, timeout=3.0)
    scoped_calls: list[str] = []
    wildcard_calls: list[float] = []
    lock = threading.Lock()

    def fake_shutdown(*, scope=None, names=None, timeout=15.0):
        if scope is not None:
            barrier.wait()
            with lock:
                scoped_calls.append(str(scope))
        else:
            with lock:
                wildcard_calls.append(timeout)

    monkeypatch.setattr(gateway_run, "_multiplex_profile_homes", lambda _cfg: homes)
    monkeypatch.setattr("tools.mcp.runtime.shutdown_mcp_servers", fake_shutdown)

    cfg = SimpleNamespace(multiplex_profiles=True)
    done = await asyncio.wait_for(
        gateway_run._shutdown_mcp_servers_nonblocking(timeout=3.0, config=cfg),
        timeout=5.0,
    )

    assert done is True
    assert len(scoped_calls) == 3, "all 3 profiles must run scoped MCP shutdown concurrently"
    assert len(wildcard_calls) == 1, "trailing wildcard pass must run once after per-profile passes"


def test_protocol_hint_cache_hashes_endpoints_and_never_persists_secrets(tmp_path):
    protocol_hints.clear_memory_cache()
    url_cfg = {"url": "https://mcp.example.com/sse?api_key=super-secret-url-token-xyz"}
    cmd_cfg = {"command": "npx", "args": ["-y", "pkg", "--token=super-secret-cli-arg-999"]}

    protocol_hints.record_protocol_hint("remote", url_cfg, "legacy", home=tmp_path)
    protocol_hints.record_protocol_hint("local", cmd_cfg, "legacy", home=tmp_path)

    cache_file = tmp_path / "cache" / "mcp_protocol_hints.json"
    raw_text = cache_file.read_text(encoding="utf-8")
    assert "super-secret-url-token-xyz" not in raw_text
    assert "mcp.example.com" not in raw_text
    assert "super-secret-cli-arg-999" not in raw_text
    assert "npx" not in raw_text

    protocol_hints.clear_memory_cache()
    assert protocol_hints.get_protocol_hint("remote", url_cfg, home=tmp_path) == "legacy"
    assert protocol_hints.get_protocol_hint("local", cmd_cfg, home=tmp_path) == "legacy"

    # Legacy v1 plaintext cache files are ignored on load.
    cache_file.write_text(
        json.dumps({"version": 1, "entries": {"remote|url:https://mcp.example.com/sse": {"protocol": "legacy", "ts": time.time()}}}),
        encoding="utf-8",
    )
    protocol_hints.clear_memory_cache()
    assert protocol_hints.get_protocol_hint("remote", url_cfg, home=tmp_path) is None
    assert not cache_file.exists(), "legacy v1 plaintext hint cache must be unlinked on version mismatch"


def test_protocol_hint_rejects_future_clock_skew(tmp_path):
    protocol_hints.clear_memory_cache()
    cfg = {"url": "https://skew.example.com/mcp"}
    protocol_hints.record_protocol_hint("skew", cfg, "legacy", home=tmp_path)

    cache_file = tmp_path / "cache" / "mcp_protocol_hints.json"
    payload = json.loads(cache_file.read_text(encoding="utf-8"))
    for entry in payload["entries"].values():
        entry["ts"] = time.time() + 3600.0
    cache_file.write_text(json.dumps(payload), encoding="utf-8")

    protocol_hints.clear_memory_cache()
    assert protocol_hints.get_protocol_hint("skew", cfg, home=tmp_path) is None


@pytest.mark.asyncio
async def test_negotiate_session_survives_protocol_hint_cache_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("tools.mcp.protocol_hints.get_protocol_hint", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("read boom")))
    monkeypatch.setattr("tools.mcp.protocol_hints.record_protocol_hint", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("write boom")))
    monkeypatch.setattr("tools.mcp.protocol_hints.clear_protocol_hint", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("clear boom")))

    class _LegacyOnlySession:
        async def discover(self):
            raise RuntimeError("400 Method Not Found")

        async def initialize(self):
            return SimpleNamespace(protocolVersion="2024-11-05")

    task = MCPServerTask("resilient")
    task._config = {"url": "https://resilient.example.com/mcp"}
    res = await task._negotiate_session(_LegacyOnlySession(), connect_timeout=2.0)
    assert res.protocolVersion == "2024-11-05"


@pytest.mark.asyncio
async def test_mcp_server_task_shutdown_reaps_child_pids_even_when_cancelled_task_exits(monkeypatch):
    reaped: list[set[int]] = []
    monkeypatch.setattr(
        "tools.mcp.runtime._terminate_mcp_pids",
        lambda pids, name, *, grace_s=0.5: reaped.append(set(pids)),
    )

    task = MCPServerTask("leaky-stdio")
    task._config = {"command": "echo", "args": ["hi"]}
    task._stdio_child_pids = {424242}
    never = asyncio.Event()

    async def exits_on_cancel_without_clearing_pids():
        try:
            await never.wait()
        finally:
            # Mirror MCPServerTask._run finally clearing _stdio_child_pids on cancel.
            task._stdio_child_pids = set()

    task._task = asyncio.create_task(exits_on_cancel_without_clearing_pids())
    await asyncio.wait_for(task.shutdown(timeout=0.2), timeout=2.0)

    assert task._task.done()
    assert reaped == [{424242}]
    assert not task._stdio_child_pids


def test_shutdown_mcp_servers_timeout_scaling_preserves_interactive_grace_and_tight_gateway_budget():
    store = get_runtime_store()
    _ensure_mcp_loop()

    seen_timeouts: list[float] = []

    class _RecordServer:
        def __init__(self, name: str):
            self.name = name

        async def shutdown(self, *, timeout: float = 5.0):
            seen_timeouts.append(timeout)

    with store.lock:
        srv_a: Any = _RecordServer("srv_a")
        store.servers["srv_a"] = srv_a
        store.scope_keys["srv_a"] = "scope-a"
    shutdown_mcp_servers(scope="scope-a", timeout=15.0)
    assert len(seen_timeouts) == 1 and seen_timeouts[0] >= 4.0

    seen_timeouts.clear()
    _ensure_mcp_loop()
    with store.lock:
        srv_b: Any = _RecordServer("srv_b")
        store.servers["srv_b"] = srv_b
        store.scope_keys["srv_b"] = None
    shutdown_mcp_servers(timeout=5.0)
    assert len(seen_timeouts) == 1 and seen_timeouts[0] <= 1.5
