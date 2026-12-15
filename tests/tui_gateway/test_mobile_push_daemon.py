"""Tests for the exclusive standalone mobile-push daemon and enqueue-only gateway mode."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid

import pytest

from tui_gateway import mobile_push
from tui_gateway.mobile_push import PushService, Scope, service_for_home, wake_socket_path
from tui_gateway.mobile_push_daemon import (
    LEASE_FILENAME,
    mobile_push_daemon_lease,
    run_mobile_push_daemon,
)
from tui_gateway.mobile_push_provider import DeliveryResult


class _RecordingSender:
    def __init__(self, delivered_event: threading.Event | None = None):
        self.jobs: list[dict] = []
        self.closed = False
        self._delivered = delivered_event

    def send(self, job):
        self.jobs.append(job)
        if self._delivered is not None:
            self._delivered.set()
        return DeliveryResult("accepted")

    def close(self):
        self.closed = True


def test_external_mobile_push_service_mode_is_enqueue_only_and_pings_wake_socket(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("mobile_push:\n  enabled: true\n  environments:\n    - production\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MOBILE_PUSH_EXTERNAL_SERVICE", "1")
    monkeypatch.delenv("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", raising=False)
    monkeypatch.setattr(mobile_push, "_services", {})
    monkeypatch.setattr(
        mobile_push,
        "APNsProvider",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("APNsProvider must not be instantiated in external mode")),
    )

    sock_path = wake_socket_path(tmp_path)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(str(sock_path))
    listener.settimeout(1.0)
    try:
        service = service_for_home(tmp_path)
        assert service is not None
        try:
            assert service.sender is None
            assert service._thread is not None
            assert service._thread.name == "mobile-push-maintenance"
            assert service._external_wake_socket == sock_path
            assert service.drain_once() == 0

            scope = Scope("native", "default", "sess-ext-1")
            service.register(
                "user-1",
                scope,
                installation_id=str(uuid.uuid4()),
                connection_id=str(uuid.uuid4()),
                token="bb" * 32,
                environment="production",
            )
            data = listener.recv(16)
            assert data == b"\x01"
        finally:
            service.close()
    finally:
        listener.close()
        sock_path.unlink(missing_ok=True)


def test_mobile_push_daemon_exclusive_flock_blocks_second_process(tmp_path):
    with mobile_push_daemon_lease(tmp_path) as lock_path:
        assert lock_path == tmp_path.resolve() / "mobile-push" / LEASE_FILENAME
        assert lock_path.read_text(encoding="utf-8").strip().isdigit()

        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys; "
                    "from tui_gateway.mobile_push_daemon import MobilePushDaemonLeaseError, mobile_push_daemon_lease\n"
                    "try:\n"
                    "    with mobile_push_daemon_lease(pathlib.Path(sys.argv[1])):\n"
                    "        sys.exit(0)\n"
                    "except MobilePushDaemonLeaseError:\n"
                    "    sys.exit(43)\n"
                ),
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert probe.returncode == 43, f"expected lease conflict (43), got {probe.returncode}: {probe.stderr}"


def test_mobile_push_daemon_wakes_immediately_on_wake_socket_and_drains(tmp_path):
    delivered = threading.Event()
    ready = threading.Event()
    stop_event = threading.Event()
    sender = _RecordingSender(delivered_event=delivered)
    ready_sock_paths: list[Path] = []
    daemon_rc: list[int] = []

    def _run_daemon():
        rc = run_mobile_push_daemon(
            home=tmp_path,
            poll_interval=15.0,  # long fallback poll proves wakeup came from wake.sock!
            stop_event=stop_event,
            install_signals=False,
            sender=sender,
            environments=("production",),
            on_ready=lambda sp: (ready_sock_paths.append(sp), ready.set()),
        )
        daemon_rc.append(rc)

    thread = threading.Thread(target=_run_daemon, daemon=True)
    thread.start()
    assert ready.wait(timeout=3.0), "mobile-push daemon did not bind wake.sock in time"
    sock_path = ready_sock_paths[0]
    assert sock_path.exists()
    assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

    # Gateway-side enqueue-only service writes into the shared outbox.sqlite3 and pings wake.sock
    enqueuer = PushService(
        tmp_path / "mobile-push" / "outbox.sqlite3",
        sender=None,
        environments=("production",),
        external_wake_socket=sock_path,
    )
    try:
        scope = Scope("native", "default", "sess-wake-1")
        enqueuer.register(
            "principal-1",
            scope,
            installation_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            token="cc" * 32,
            environment="production",
        )
        run = enqueuer.start_run(scope)
        t0 = time.monotonic()
        enqueuer.record(scope, run["run_id"], "evt-1", "complete")
        assert delivered.wait(timeout=3.0), "daemon did not wake and drain alert promptly"
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"expected wake.sock drain well under 15s poll, took {elapsed:.3f}s"
        assert len(sender.jobs) >= 1
    finally:
        enqueuer.close()
        stop_event.set()
        mobile_push._ping_external_wake(sock_path)
        thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert daemon_rc == [0]
    assert sender.closed is True
    assert not sock_path.exists()


def test_mobile_push_daemon_exits_cleanly_when_disabled(tmp_path):
    (tmp_path / "config.yaml").write_text("mobile_push:\n  enabled: false\n", encoding="utf-8")
    rc = run_mobile_push_daemon(home=tmp_path, install_signals=False)
    assert rc == 0


def test_cli_mobile_push_daemon_parser():
    from hermes_cli.main import _build_cli_parser
    from hermes_cli.subcommands.mobile_push import cmd_mobile_push

    parser, _subparsers = _build_cli_parser()
    args_default = parser.parse_args(["mobile-push", "daemon"])
    assert args_default.command == "mobile-push"
    assert args_default.mobile_push_command == "daemon"
    assert args_default.poll_interval == 2.0
    assert args_default.func is cmd_mobile_push

    args_custom = parser.parse_args(["mobile-push", "daemon", "--poll-interval", "0.5"])
    assert args_custom.poll_interval == 0.5


def test_external_mobile_push_maintenance_loop_heartbeats_and_reconciles_with_wake_ping(tmp_path, monkeypatch):
    """P1-5: external-service mode runs maintenance+reconcile on 30s cadence (zero claim/APNs) and pings wake.sock."""
    sock_path = wake_socket_path(tmp_path)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(str(sock_path))
    listener.settimeout(1.0)

    now = [10_000.0]
    service = PushService(
        tmp_path / "mobile-push" / "outbox.sqlite3",
        sender=None,
        clock=lambda: now[0],
        environments=("production",),
        external_wake_socket=sock_path,
    )
    # Claim must NEVER be called by gateway-side maintenance mode.
    monkeypatch.setattr(
        service.store,
        "claim",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("gateway maintenance loop must never claim()")),
    )

    try:
        scope = Scope("native", "default", "sess-maint-1")
        ids = {"installation_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}
        run = service.start_run(scope)
        service.register(
            "principal-1",
            scope,
            **ids,
            token="dd" * 32,
            environment="production",
            kind="activity",
            activity_id="act-maint-1",
            run_id=run["run_id"],
        )
        # Drain initial registration wake datagrams.
        while True:
            listener.setblocking(False)
            try:
                listener.recv(64)
            except BlockingIOError:
                break
        listener.setblocking(True)
        listener.settimeout(1.0)

        # 1. Live run stays active past heartbeat window (>120s) -> maintain() emits heartbeat & pings wake.sock!
        service.live_runs = lambda: ({run["run_id"]}, {run["run_id"]})
        service.reconcile_runs = lambda: ({run["run_id"]}, {run["run_id"]})
        now[0] += 130.0
        assert service._maintain_once() is True
        assert listener.recv(16) == b"\x01"

        # 2. Run disappears from gateway live snapshot -> reconcile() closes orphan and pings wake.sock!
        service.live_runs = lambda: (set(), set())
        service.reconcile_runs = lambda: (set(), set())
        now[0] += 65.0
        assert service._maintain_once() is True
        assert listener.recv(16) == b"\x01"
    finally:
        service.close()
        listener.close()
        sock_path.unlink(missing_ok=True)
