"""Closing Relay sessions must not spam telemetry tracebacks while real RuntimeErrors still raise."""

from __future__ import annotations

import threading
import types

import pytest

from agent.relay_runtime import RelaySessionClosingError
from hermes_cli.observability.relay_shared_metrics import _Runtime


def _make_metrics_with_host(run_in_session):
    inst = _Runtime.__new__(_Runtime)
    inst.host = types.SimpleNamespace(run_in_session=run_in_session)
    return inst


def _make_session(*, closing: bool = False, relay_closing: bool = False):
    return types.SimpleNamespace(
        closing=closing,
        lock=threading.RLock(),
        relay_session=types.SimpleNamespace(closing=relay_closing),
    )


def test_run_scoped_skips_closing_relay_session_without_calling_host():
    called = []
    inst = _make_metrics_with_host(lambda *a, **kw: called.append((a, kw)))
    assert inst._run_scoped(_make_session(relay_closing=True), None, lambda: "ok") is None
    assert called == []


def test_run_scoped_allows_metrics_summary_while_relay_session_still_open():
    called = []
    inst = _make_metrics_with_host(lambda *a, **kw: (called.append(kw), "summary")[1])
    assert inst._run_scoped(_make_session(closing=True, relay_closing=False), None, lambda: "ok") == "summary"
    assert called == [{}]


def test_run_scoped_allows_closing_session_when_allow_closing_is_true():
    called = []
    inst = _make_metrics_with_host(lambda *a, **kw: (called.append(kw), "summary")[1])
    assert inst._run_scoped(_make_session(closing=True, relay_closing=True), None, lambda: "ok", allow_closing=True) == "summary"
    assert called == [{"allow_closing": True}]


def test_run_scoped_swallows_only_concurrent_relay_session_closing_error():
    def raise_closing(*_a, **_kw):
        raise RelaySessionClosingError("Hermes Relay session is closing")

    inst = _make_metrics_with_host(raise_closing)
    assert inst._run_scoped(_make_session(), None, lambda: "ok") is None


def test_run_scoped_does_not_suppress_unrelated_runtime_errors():
    def raise_other(*_a, **_kw):
        raise RuntimeError("unexpected relay failure")

    inst = _make_metrics_with_host(raise_other)
    with pytest.raises(RuntimeError, match="unexpected relay failure"):
        inst._run_scoped(_make_session(), None, lambda: "ok")
