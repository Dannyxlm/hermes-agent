"""Concurrent Family probes with a local, controlled process boundary."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import threading
from types import SimpleNamespace

import pytest

from hermes_family import Profile
import hermes_family_systemd as service
from terminal_backends import local


@pytest.fixture
def runner(monkeypatch, tmp_path):
    env = {"PATH": str(tmp_path)}
    monkeypatch.setattr(local, "hermes_subprocess_env", lambda: dict(env))
    return env


def _read(*names, profile="main"):
    rows = [{"kind": "process", "backend_ref": "systemd:" + name} for name in names]
    return service.systemd_signals({profile: Profile(profile, {}, rows)})


def _reply(*units):
    text = "\n\n".join(f"Id={u}.service\nLoadState=loaded\nActiveState=active\nDescription={u}"
                       for u in units)
    return subprocess.CompletedProcess([], 0, text, "")


def test_unrelated_units_do_not_queue_behind_a_probe(runner, monkeypatch):
    began, done, overlap = threading.Event(), threading.Event(), threading.Event()
    batches = []

    def run(args, **kwargs):
        units = args[args.index("--") + 1:]
        batches.append(units)
        if "slow" in units:
            began.set()
            assert done.wait(10)
        if "another" in units:
            overlap.set()
        return _reply(*units)

    monkeypatch.setattr(service.subprocess, "run", run)
    original = _read("ready")
    with ThreadPoolExecutor(4) as pool:
        slow = pool.submit(_read, "slow")
        assert began.wait(5)
        warm = pool.submit(_read, "ready")
        mixed = pool.submit(_read, "slow", "another", profile="other")
        try:
            assert warm.result(5) == original
            assert overlap.wait(5)
            assert not mixed.done()
        finally:
            done.set()
        assert set(slow.result(5)) == {("main", "systemd:slow")}
        signals = mixed.result(5)
    assert set(signals) == {("other", "systemd:slow"), ("other", "systemd:another")}
    signals[("other", "systemd:slow")]["running"] = False
    assert _read("slow")[("main", "systemd:slow")]["running"]
    assert batches == [["ready"], ["slow"], ["another"]]


def test_manager_scoped_timeout_expiry_and_recovery(runner, monkeypatch):
    now = [3.0]
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: now[0]))
    calls = []

    def run(args, *, env, timeout, **kwargs):
        assert timeout == 2
        calls.append(env["DBUS_SYSTEM_BUS_ADDRESS"])
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(args, timeout)
        return _reply("unit")

    monkeypatch.setattr(service.subprocess, "run", run)
    runner["DBUS_SYSTEM_BUS_ADDRESS"] = "manager-one"
    first = _read("unit")
    assert first[("main", "systemd:unit")]["can_stop"] is False
    runner["DBUS_SYSTEM_BUS_ADDRESS"] = "manager-two"
    assert _read("unit") == {}
    assert _read("unit") == {}
    now[0] += 2
    assert _read("unit") == first
    assert calls == ["manager-one", "manager-two", "manager-two"]


def test_unexpected_poll_error_releases_followers_and_allows_retry(runner, monkeypatch):
    began, resolved = threading.Event(), threading.Event()
    count = 0

    def run(args, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            began.set()
            assert resolved.wait(10)
            raise RuntimeError("synthetic failure")
        return _reply("unit")

    monkeypatch.setattr(service.subprocess, "run", run)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_read, "unit")
        assert began.wait(5)
        follower = pool.submit(_read, "unit")
        try:
            assert follower.result(5) == {}
            assert count == 1
        finally:
            resolved.set()
        with pytest.raises(RuntimeError, match="synthetic failure"):
            first.result(5)
    assert _read("unit")
    assert count == 2


def test_slow_batch_never_revives_an_expired_signal(runner, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def run(args, **kwargs):
        if "slow" in args:
            now[0] += 2
            raise subprocess.TimeoutExpired(args, 2)
        return _reply("fast")

    monkeypatch.setattr(service.subprocess, "run", run)
    assert _read("fast")
    assert _read("fast", "slow") == {}
    assert _read("fast")


def test_parser_scopes_partial_results_and_keeps_failed_status_read_only(runner, monkeypatch):
    output = """Id=finished.service
LoadState=loaded
ActiveState=failed
ExecMainStatus=23
Description=finished

Id=unknown.service
LoadState=not-found
ActiveState=active

Id=unrequested.service
LoadState=loaded
ActiveState=active
"""
    calls = []

    def run(args, **kwargs):
        calls.append(args[args.index("--") + 1:])
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(service.subprocess, "run", run)
    assert _read("finished", "unknown", "invalid name") == {
        ("main", "systemd:finished"): {
            "running": False, "can_stop": False, "terminal_cause": "error",
            "exit_code": 23, "command": "finished",
        }}
    assert calls == [["finished", "unknown"]]
