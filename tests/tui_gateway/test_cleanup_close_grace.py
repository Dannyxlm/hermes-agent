"""The per-test session cleanup in ``tests/conftest.py`` waits only for turns that can still end."""

from __future__ import annotations

import subprocess
import sys
import threading
import types

from tests.conftest import _teardown_tui_server_sessions


def _grace_used(host, session) -> float:
    """The close grace in effect while the cleanup closes ``session``."""
    seen = []
    mod = types.SimpleNamespace(
        _sessions={"live": session},
        _TURN_SETTLE_BEFORE_CLOSE_SECONDS=5.0,
        _session_uses_compute_host=lambda _session: True,
        _get_compute_host_supervisor=lambda: host,
    )
    mod._close_session_by_id = lambda sid, end_reason: seen.append(mod._TURN_SETTLE_BEFORE_CLOSE_SECONDS)
    _teardown_tui_server_sessions(mod)
    assert mod._TURN_SETTLE_BEFORE_CLOSE_SECONDS == 5.0
    return seen[0]


def test_cleanup_waits_only_for_a_real_child_or_a_running_thread():
    stand_in = types.SimpleNamespace(submit_turn=lambda *_: None)
    assert _grace_used(stand_in, {"_compute_host_turn_id": "t1"}) == 0.0
    assert _grace_used(stand_in, {}) == 5.0  # no isolated turn

    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        real = types.SimpleNamespace(_proc=child)
        assert _grace_used(real, {"_compute_host_turn_id": "t1"}) == 5.0

    done = threading.Event()
    thread = threading.Thread(target=done.wait)
    thread.start()
    try:
        assert _grace_used(stand_in, {"_compute_host_turn_id": "t1", "_run_thread": thread}) == 5.0
    finally:
        done.set()
        thread.join()
