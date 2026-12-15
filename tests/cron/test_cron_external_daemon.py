"""Tests for the exclusive standalone cron daemon and gateway opt-out flag."""

from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from cron.daemon import (
    LEASE_FILENAME,
    CronDaemonLeaseError,
    cron_daemon_lease,
    resolve_cron_daemon_profile_homes,
    run_cron_daemon,
)


def test_cron_daemon_exclusive_flock_lease_blocks_second_process(tmp_path):
    with cron_daemon_lease(tmp_path) as lock_path:
        assert lock_path == tmp_path.resolve() / LEASE_FILENAME
        assert lock_path.read_text(encoding="utf-8").strip().isdigit()

        # Real second process must fail non-blocking immediately with CronDaemonLeaseError
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys; "
                    "from cron.daemon import CronDaemonLeaseError, cron_daemon_lease\n"
                    "try:\n"
                    "    with cron_daemon_lease(pathlib.Path(sys.argv[1])):\n"
                    "        sys.exit(0)\n"
                    "except CronDaemonLeaseError:\n"
                    "    sys.exit(42)\n"
                ),
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert probe.returncode == 42, f"expected lease conflict (42), got {probe.returncode}: {probe.stderr}"

    # After release, another process can acquire cleanly
    probe_ok = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, sys; "
                "from cron.daemon import cron_daemon_lease\n"
                "with cron_daemon_lease(pathlib.Path(sys.argv[1])):\n"
                "    pass\n"
            ),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert probe_ok.returncode == 0, probe_ok.stderr


def test_gateway_bootstrap_skips_cron_ticker_but_keeps_housekeeping_when_external(monkeypatch):
    import gateway.run as gateway_run
    from gateway import run_bootstrap, runtime_ownership

    monkeypatch.setenv("HERMES_CRON_EXTERNAL_SERVICE", "1")
    ticker_started = []
    housekeeping_calls = []

    monkeypatch.setattr(run_bootstrap, "_start_cron_ticker", lambda *a, **kw: ticker_started.append((a, kw)))
    monkeypatch.setattr(gateway_run, "_cron_tick_profile_homes", lambda _cfg: [])
    monkeypatch.setattr(
        gateway_run,
        "_start_gateway_housekeeping",
        lambda stop_ev, **kw: housekeeping_calls.append((stop_ev, kw)),
    )
    monkeypatch.setattr(runtime_ownership.process_ownership, "start_writer", lambda thread: thread.start())

    runner = SimpleNamespace(config=SimpleNamespace(), adapters={"telegram": object()})

    async def _run():
        cron_stop, _provider, cron_thread, housekeeping_thread = (
            run_bootstrap._start_gateway_start_cron_and_housekeeping(runner)
        )
        housekeeping_thread.join(timeout=5)
        cron_stop.set()
        return cron_thread, housekeeping_thread

    cron_thread, housekeeping_thread = asyncio.run(_run())
    assert cron_thread is None
    assert runner._cron_thread is None
    assert ticker_started == []
    assert housekeeping_thread is not None
    assert len(housekeeping_calls) == 1
    _stop_ev, hk_kwargs = housekeeping_calls[0]
    # DeliveryQueueWatch stays active because adapters + loop + runner are still handed to housekeeping!
    assert hk_kwargs["adapters"] is runner.adapters
    assert hk_kwargs["runner"] is runner
    assert hk_kwargs["loop"] is not None
    assert hk_kwargs["cron_thread"] is None
    assert hk_kwargs["cron_provider"] is None


def test_run_cron_daemon_multiplexes_profiles_and_shuts_down_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    p_home = tmp_path / "profiles" / "alpha"
    (p_home / "cron").mkdir(parents=True, exist_ok=True)
    (p_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (p_home / "cron" / "jobs.json").write_text('{"jobs": []}\n', encoding="utf-8")

    # Parked profile MUST NOT be added when profiles_to_serve succeeds (include_parked=False).
    parked_home = tmp_path / "profiles" / "parked_prof"
    parked_home.mkdir(parents=True, exist_ok=True)
    (parked_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (parked_home / "gateway.parked").write_text("{}\n", encoding="utf-8")

    seen: dict = {}
    stop_event = threading.Event()

    class _FakeScheduler:
        def start(
            self,
            stop,
            *,
            adapters=None,
            loop=None,
            interval=60,
            profile_homes=None,
            profile_gate=None,
            default_profile=None,
            can_dispatch=None,
        ):
            seen["adapters"] = adapters
            seen["loop"] = loop
            seen["interval"] = interval
            seen["homes"] = profile_homes() if callable(profile_homes) else profile_homes
            seen["profile_gate"] = profile_gate
            seen["default_profile"] = default_profile
            seen["can_dispatch"] = can_dispatch
            stop.wait(5.0)

    def _stop_soon():
        stop_event.set()

    timer = threading.Timer(0.05, _stop_soon)
    timer.start()
    try:
        rc = run_cron_daemon(
            home=tmp_path,
            interval=15,
            stop_event=stop_event,
            install_signals=False,
            scheduler_factory=_FakeScheduler,
        )
    finally:
        timer.cancel()

    assert rc == 0
    assert seen["adapters"] is None
    assert seen["loop"] is None
    assert seen["interval"] == 15
    names = [name for name, _path in seen["homes"]]
    assert "default" in names
    assert "alpha" in names
    assert "parked_prof" not in names
    assert callable(seen["profile_gate"])
    assert seen["default_profile"] == "default"
    assert callable(seen["can_dispatch"])
    # Direct helper also returns default + alpha and excludes parked_prof
    resolved = resolve_cron_daemon_profile_homes(tmp_path)
    assert any(n == "alpha" and p == p_home.resolve() for n, p in resolved)
    assert all(n != "parked_prof" for n, _p in resolved)


def test_cli_cron_daemon_parser():
    from hermes_cli.main import _build_cli_parser, cmd_cron

    parser, _subparsers = _build_cli_parser()
    args_default = parser.parse_args(["cron", "daemon"])
    assert args_default.cron_command == "daemon"
    assert args_default.interval == 60
    assert args_default.func is cmd_cron

    args_custom = parser.parse_args(["cron", "daemon", "--interval", "12"])
    assert args_custom.cron_command == "daemon"
    assert args_custom.interval == 12


def test_cron_daemon_profile_gate_stands_down_for_standalone_gateway_and_respects_drain(tmp_path, monkeypatch):
    """P1-4: hermes-cron stands down for standalone gateways (e.g. atlas/nuru), respects drain, and only falls back on error."""
    from cron.daemon import _cron_daemon_can_dispatch, _cron_daemon_profile_gate
    from gateway import drain_control, run_sessions_only, status as gw_status
    from hermes_cli import profiles as profiles_mod

    root = tmp_path / "hermes"
    atlas = root / "profiles" / "atlas"
    muxed = root / "profiles" / "muxed"
    idle = root / "profiles" / "idle"
    for d in (root, atlas, muxed, idle):
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.yaml").write_text("{}\n", encoding="utf-8")

    host_pid = 11111
    atlas_pid = 22222

    def fake_running_pid(pid_path, cleanup_stale=True):
        p = Path(pid_path).resolve()
        if p == (root / "gateway.pid").resolve():
            return host_pid
        if p == (atlas / "gateway.pid").resolve():
            return atlas_pid
        return None

    def fake_liveness(*, profile_dir=None, **_kw):
        p = Path(profile_dir).resolve()
        if p == atlas.resolve():
            return SimpleNamespace(running=True, pid=atlas_pid, source="pid")
        if p == muxed.resolve():
            return SimpleNamespace(running=True, pid=host_pid, source="multiplexer")
        return SimpleNamespace(running=False, pid=None, source="none")

    monkeypatch.setattr(gw_status, "get_running_pid", fake_running_pid)
    monkeypatch.setattr(gw_status, "resolve_gateway_liveness", fake_liveness)
    monkeypatch.setattr(run_sessions_only, "owner_is_sessions_only", lambda _h, _p=None: False)

    # Default root and multiplexed satellites stay ticked; standalone atlas stands down!
    assert _cron_daemon_profile_gate("default", root, root_home=root) is True
    assert _cron_daemon_profile_gate("muxed", muxed, root_home=root) is True
    assert _cron_daemon_profile_gate("idle", idle, root_home=root) is True
    assert _cron_daemon_profile_gate("atlas", atlas, root_home=root) is False

    # If standalone gateway is --sessions-only, cron daemon takes over cleanly.
    monkeypatch.setattr(run_sessions_only, "owner_is_sessions_only", lambda _h, _p=None: True)
    assert _cron_daemon_profile_gate("atlas", atlas, root_home=root) is True

    # can_dispatch pauses during external drain or stop_event.
    stop = threading.Event()
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: False)
    assert _cron_daemon_can_dispatch(stop, root) is True
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: True)
    assert _cron_daemon_can_dispatch(stop, root) is False
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: False)
    stop.set()
    assert _cron_daemon_can_dispatch(stop, root) is False

    # Fallback directory scan runs ONLY when profiles_to_serve raises.
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(
        profiles_mod,
        "profiles_to_serve",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("registry broken")),
    )
    fallback = resolve_cron_daemon_profile_homes(root)
    fallback_names = {name for name, _p in fallback}
    assert {"default", "atlas", "muxed", "idle"} <= fallback_names
