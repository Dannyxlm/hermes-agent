"""Regression tests for gateway.systemd_scope probe timeout and asymmetric failure TTL."""
from __future__ import annotations

import subprocess

import pytest


@pytest.mark.platforms("linux")
def test_systemd_scope_probe_uses_8s_timeout_and_5s_failure_cache_ttl(monkeypatch):
    from gateway import systemd_scope

    assert systemd_scope._SYSTEMD_SCOPE_PROBE_TIMEOUT_SECONDS == 8
    assert systemd_scope._SYSTEMD_SCOPE_FAILURE_PROBE_TTL_SECONDS == 5.0
    assert systemd_scope._SYSTEMD_SCOPE_PROBE_TTL_SECONDS == 60.0

    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_PROBED_AT", 0.0)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_RUN_NO_EXPAND", False)
    clock = [100.0]
    outcomes = [1, 0, 1]
    seen_timeouts = []

    def fake_run(*args, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        return subprocess.CompletedProcess(args=args[0], returncode=outcomes.pop(0))

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    monkeypatch.setattr("gateway.systemd_scope.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("subprocess.run", fake_run)

    # First probe fails -> cached False for only 5s, NOT 60s.
    assert systemd_scope._systemd_run_user_scope_available() is False
    assert seen_timeouts == [8]
    clock[0] += 4.5
    assert systemd_scope._systemd_run_user_scope_available() is False
    assert len(seen_timeouts) == 1

    # At +5.0s total, failure cache expires -> re-probes and recovers to True.
    clock[0] += 0.5
    assert systemd_scope._systemd_run_user_scope_available() is True
    assert seen_timeouts == [8, 8]

    # Successful verdict remains cached across 59s, expires at 60s.
    clock[0] += 59.0
    assert systemd_scope._systemd_run_user_scope_available() is True
    assert len(seen_timeouts) == 2
