"""Tests for read-plane ProtectHome=read-only (EROFS) lock probing and auth audit fallback."""

from __future__ import annotations

import builtins
import errno
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from gateway import status
from hermes_cli.dashboard_auth import audit as auth_audit


def _ro_open_patch(monkeypatch, protected_dir: Path):
    """Simulate a ProtectHome=read-only mount by raising EROFS on any write/create open under *protected_dir*."""
    real_open = builtins.open
    root = protected_dir.resolve()

    def _guarded_open(file, mode="r", *args, **kwargs):
        try:
            target = Path(file).resolve()
            under_root = target == root or root in target.parents
        except Exception:
            under_root = False
        if under_root and any(ch in str(mode) for ch in ("w", "a", "+", "x")):
            raise OSError(errno.EROFS, "Read-only file system", str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_open)


@pytest.mark.platforms("linux")
def test_readonly_lock_probe_handles_absent_unlocked_and_held_under_erofs(tmp_path, monkeypatch):
    """Under simulated EROFS (ProtectHome=read-only), both non-strict and strict lock probes
    never mutate $HOME and accurately distinguish absent, unlocked, and live-held locks."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    lock = tmp_path / "gateway.lock"
    _ro_open_patch(monkeypatch, tmp_path)

    # Absent lockfile: both return False and NEVER create gateway.lock.
    assert status.is_gateway_runtime_lock_active(lock) is False
    assert status._is_gateway_runtime_lock_active_strict(lock) is False
    assert not lock.exists()

    # Create the lockfile before simulating read-only mount (via pathlib write bypassing builtins.open? No, use os.open).
    import os
    fd = os.open(str(lock), os.O_CREAT | os.O_WRONLY, 0o600)
    os.write(fd, b"{}")
    os.close(fd)

    # Unlocked existing file under EROFS: both return False.
    assert status.is_gateway_runtime_lock_active(lock) is False
    assert status._is_gateway_runtime_lock_active_strict(lock) is False

    # Live lock held by another process: both detect held=True even on a 0444 file under EROFS.
    holder = subprocess.Popen(
        [
            sys.executable, "-c",
            (
                f"import fcntl, sys; f = open({str(lock)!r}, 'r+'); "
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
                "print('LOCKED', flush=True); sys.stdin.readline()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        lock.chmod(0o444)
        assert status.is_gateway_runtime_lock_active(lock) is True
        assert status._is_gateway_runtime_lock_active_strict(lock) is True
    finally:
        lock.chmod(0o600)
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=5)

    assert status.is_gateway_runtime_lock_active(lock) is False
    assert status._is_gateway_runtime_lock_active_strict(lock) is False


@pytest.mark.platforms("linux")
def test_unreadable_lock_preserves_unknown_vs_absent_semantics(tmp_path, monkeypatch):
    """An unreadable (0o000) lock stays fail-closed (True non-strict, RuntimeError strict)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    lock = tmp_path / "gateway.lock"
    lock.write_text("{}", encoding="utf-8")
    lock.chmod(0)
    try:
        assert status.is_gateway_runtime_lock_active(lock) is True
        with pytest.raises(RuntimeError, match="not inspectable"):
            status._is_gateway_runtime_lock_active_strict(lock)
    finally:
        lock.chmod(0o600)


def test_normal_rw_lock_acquisition_remains_intact(tmp_path, monkeypatch):
    """Read-only probing extraction leaves normal read-write lock acquisition untouched."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert status.acquire_gateway_runtime_lock() is True
    try:
        assert status.is_gateway_runtime_lock_active() is True
    finally:
        status.release_gateway_runtime_lock()
    assert status.is_gateway_runtime_lock_active() is False


def test_dashboard_auth_audit_erofs_falls_back_cleanly_to_logger_and_redacts(tmp_path, monkeypatch, caplog):
    """EROFS on dashboard-auth.log falls back cleanly to journal/logger without WARNING or EROFS spam."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def _ro_mkdir(self, *args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system", str(self))

    monkeypatch.setattr(Path, "mkdir", _ro_mkdir)

    with caplog.at_level(logging.INFO, logger=auth_audit._log.name):
        auth_audit.audit_log(
            auth_audit.AuditEvent.TOKEN_AUTH_SUCCESS,
            user_id="danny",
            access_token="super-secret-jwt",
            refresh_token="super-secret-refresh",
            ip="127.0.0.1",
        )

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == [], f"Expected zero warnings on EROFS fallback, got: {warnings}"
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    assert "dashboard-auth audit:" in infos[0]
    payload = json.loads(infos[0].split("dashboard-auth audit:", 1)[1].strip())
    assert payload["event"] == "token_auth_success"
    assert payload["user_id"] == "danny"
    assert "access_token" not in payload and "refresh_token" not in payload
    assert "super-secret-jwt" not in infos[0]


def test_dashboard_auth_audit_erofs_falls_back_to_stderr_when_no_handlers(tmp_path, monkeypatch, capsys):
    """When no logging handlers exist, EROFS fallback writes the redacted JSON line to stderr."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _ro_open_patch(monkeypatch, tmp_path)
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(auth_audit._log, "hasHandlers", lambda: False)

    auth_audit.audit_log(
        auth_audit.AuditEvent.LOGIN_FAILURE,
        provider="nous",
        cookie="secret-cookie-value",
    )

    err = capsys.readouterr().err
    assert "dashboard-auth audit:" in err
    assert "login_failure" in err
    assert "secret-cookie-value" not in err


@pytest.mark.platforms("linux")
def test_nonstrict_lock_probe_returns_false_on_not_a_directory_while_strict_raises(tmp_path, monkeypatch):
    """Non-strict probe treats NotADirectoryError as absent (matching Path.exists); strict raises RuntimeError."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    not_a_dir = tmp_path / "regular-file"
    not_a_dir.write_text("x", encoding="utf-8")
    impossible_lock = not_a_dir / "gateway.lock"

    assert status.is_gateway_runtime_lock_active(impossible_lock) is False
    with pytest.raises(RuntimeError, match="not inspectable"):
        status._is_gateway_runtime_lock_active_strict(impossible_lock)


def test_dashboard_auth_audit_erofs_falls_through_to_stderr_when_logger_at_warning_and_never_raises(
    tmp_path, monkeypatch, capsys
):
    """When handlers exist at WARNING level (INFO disabled), EROFS falls through to stderr;
    and closed or None sys.stderr NEVER causes audit_log to raise."""
    import io

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _ro_open_patch(monkeypatch, tmp_path)
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    # Logger has a handler, but its effective level is WARNING (INFO disabled).
    monkeypatch.setattr(auth_audit._log, "hasHandlers", lambda: True)
    monkeypatch.setattr(auth_audit._log, "isEnabledFor", lambda level: level >= logging.WARNING)

    auth_audit.audit_log(auth_audit.AuditEvent.TOKEN_AUTH_SUCCESS, user_id="danny", access_token="secret-tok")
    err = capsys.readouterr().err
    assert "dashboard-auth audit:" in err
    assert "token_auth_success" in err
    assert "secret-tok" not in err

    # Closed stderr (raises ValueError on write) must NEVER raise out of audit_log.
    closed_buf = io.StringIO()
    closed_buf.close()
    monkeypatch.setattr(sys, "stderr", closed_buf)
    auth_audit.audit_log(auth_audit.AuditEvent.LOGOUT, user_id="danny")

    # None stderr must NEVER raise out of audit_log.
    monkeypatch.setattr(sys, "stderr", None)
    auth_audit.audit_log(auth_audit.AuditEvent.LOGOUT, user_id="danny")
