"""Contract tests for waiting on an already active/activating/reloading systemd unit."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


def _seed_systemd_unit(tmp_path: Path, monkeypatch, *, active_state: str, user_override: str | None = None,
                       hermes_home_override: str | None = None, include_env_file: bool = True,
                       include_exec_start_pre: bool = True):
    from hermes_cli.gateway_runtime_service import service_suffix

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))

    suffix = service_suffix(home)
    unit_name = f"hermes-gateway{'-' + suffix if suffix else ''}.service"
    unit_path = tmp_path / ".config/systemd/user" / unit_name
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text("[Service]\nExecStart=/usr/bin/hermes gateway run\n", encoding="utf-8")

    env_file = tmp_path / "gateway.env"
    env_file.write_text(f"HERMES_HOME={home}\n", encoding="utf-8")

    command = f"{sys.executable} -m hermes_cli.main gateway run"
    configured_home = hermes_home_override if hermes_home_override is not None else str(home)
    props = {
        "LoadState": "loaded",
        "ActiveState": active_state,
        "SubState": "running" if active_state == "active" else "dead",
        "UnitFileState": "enabled",
        "User": str(os.getuid()) if user_override is None else user_override,
        "DynamicUser": "no",
        "Environment": f'"HERMES_HOME={configured_home}" "HERMES_SUPERVISED_CHILD=1"',
        "EnvironmentFiles": f"{env_file} (ignore_errors=no)" if include_env_file else "",
        "PassEnvironment": "",
        "UnsetEnvironment": "",
        "PAMName": "",
        "RootDirectory": "",
        "RootImage": "",
        "ExecStartPre": "{ path=/bin/true ; argv[]=/bin/true ; ignore_errors=no ; }" if include_exec_start_pre else "",
        "ExecCondition": "",
        "ExecStart": f"{{ path={sys.executable} ; argv[]={command} ; ignore_errors=no ; }}",
        "DropInPaths": "",
    }
    show_stdout = "\n".join(f"{k}={v}" for k, v in props.items()) + "\n"
    return home, show_stdout


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("active_state", ["active", "activating", "reloading"])
def test_active_systemd_unit_with_env_files_and_exec_start_pre_polls_to_ready_without_start(
    tmp_path, monkeypatch, active_state,
):
    """An already active/activating/reloading systemd unit with EnvironmentFiles and ExecStartPre
    matching the target home must poll until its verified endpoint becomes ready without raising
    service_identity_unverified or invoking systemctl start."""
    from hermes_cli.gateway_runtime import GatewayDiscovery
    from hermes_cli import gateway_runtime as runtime
    from hermes_cli import gateway_runtime_service as svc

    home, show_stdout = _seed_systemd_unit(tmp_path, monkeypatch, active_state=active_state)
    start_invocations: list[list[str]] = []

    def _fake_run(argv, _deadline, **_kw):
        if "start" in argv:
            start_invocations.append(list(argv))
            raise AssertionError(f"systemctl start must never be called for ActiveState={active_state}: {argv}")
        if "show-environment" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "show" in argv:
            if "--user" not in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=not-found\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=show_stdout, stderr="")
        raise AssertionError(f"unexpected subprocess argv: {argv}")

    monkeypatch.setattr(svc, "_run", _fake_run)
    monkeypatch.setattr(runtime, "_update_fenced", lambda *_a, **_kw: False)
    monkeypatch.setattr(svc, "refresh_ready_owner_launcher", lambda *_a, **_kw: None)

    # First 3 probes see absent/starting while the already-running service finishes booting; 4th is ready!
    probes = iter([
        GatewayDiscovery("absent"),
        GatewayDiscovery("absent"),
        GatewayDiscovery("starting"),
        GatewayDiscovery("ready", reason_code="ok"),
    ])
    last = [GatewayDiscovery("ready", reason_code="ok")]

    def _fake_discover(_home, **_kw):
        try:
            last[0] = next(probes)
        except StopIteration:
            pass
        return last[0]

    monkeypatch.setattr(runtime, "discover_gateway_endpoint", _fake_discover)

    result = runtime.ensure_gateway_runtime(home, timeout=5.0)
    assert result.state == "ready"
    assert start_invocations == []


@pytest.mark.platforms("linux")
def test_inactive_systemd_unit_with_env_files_or_exec_start_pre_still_refuses_start(tmp_path, monkeypatch):
    """Strict verify_systemd remains enforced before ANY systemctl start on an inactive unit."""
    from hermes_cli.gateway_runtime import GatewayDiscovery
    from hermes_cli import gateway_runtime as runtime
    from hermes_cli import gateway_runtime_service as svc

    home, show_stdout = _seed_systemd_unit(tmp_path, monkeypatch, active_state="inactive")
    start_invocations: list[list[str]] = []

    def _fake_run(argv, _deadline, **_kw):
        if "start" in argv:
            start_invocations.append(list(argv))
        if "show-environment" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "show" in argv:
            if "--user" not in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=not-found\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=show_stdout, stderr="")
        raise AssertionError(f"unexpected subprocess argv: {argv}")

    monkeypatch.setattr(svc, "_run", _fake_run)
    monkeypatch.setattr(runtime, "_update_fenced", lambda *_a, **_kw: False)
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *_a, **_kw: GatewayDiscovery("absent"))

    result = runtime.ensure_gateway_runtime(home, timeout=5.0)
    assert result.state == "inaccessible"
    assert result.reason_code == "service_identity_unverified"
    assert start_invocations == []


@pytest.mark.platforms("linux")
@pytest.mark.parametrize(
    "kwargs,expected_reason",
    [
        ({"user_override": str(os.getuid() + 1)}, "service_account_mismatch"),
        ({"hermes_home_override": "__MISMATCH__"}, "profile_mismatch"),
    ],
)
def test_active_systemd_unit_still_enforces_account_and_profile_identity(
    tmp_path, monkeypatch, kwargs, expected_reason,
):
    """Even when ActiveState=active, a wrong account or wrong profile under the same root still fails closed."""
    from hermes_cli.gateway_runtime import GatewayDiscovery
    from hermes_cli import gateway_runtime as runtime
    from hermes_cli import gateway_runtime_service as svc

    resolved_kwargs = dict(kwargs)
    if resolved_kwargs.get("hermes_home_override") == "__MISMATCH__":
        other_profile = tmp_path / ".hermes" / "profiles" / "stranger"
        other_profile.mkdir(parents=True, exist_ok=True)
        resolved_kwargs["hermes_home_override"] = str(other_profile)

    home, show_stdout = _seed_systemd_unit(tmp_path, monkeypatch, active_state="active", **resolved_kwargs)

    def _fake_run(argv, _deadline, **_kw):
        if "show-environment" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "show" in argv:
            if "--user" not in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=not-found\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=show_stdout, stderr="")
        raise AssertionError(f"unexpected subprocess argv: {argv}")

    monkeypatch.setattr(svc, "_run", _fake_run)
    monkeypatch.setattr(runtime, "_update_fenced", lambda *_a, **_kw: False)
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *_a, **_kw: GatewayDiscovery("absent"))

    result = runtime.ensure_gateway_runtime(home, timeout=5.0)
    assert result.state == "inaccessible"
    assert result.reason_code == expected_reason
