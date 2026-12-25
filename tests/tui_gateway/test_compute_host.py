import contextlib
import gc
import io
import json
import logging
import pytest
import os
import runpy
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from hermes_cli.observability import shared_metrics_process
from terminal_backends import environment_foreground as fg
from terminal_backends.local import LocalEnvironment
from tests.waiting import wait_until
from tui_gateway import compute_host


def _stdout_queue(proc: subprocess.Popen) -> queue.Queue[dict]:
    out: queue.Queue[dict] = queue.Queue()
    assert proc.stdout is not None

    def drain() -> None:
        for line in proc.stdout or []:
            out.put(json.loads(line))

    threading.Thread(target=drain, daemon=True).start()
    return out


def _read_json_line(out: queue.Queue[dict], timeout: float = 2.0) -> dict:
    try:
        return out.get(timeout=timeout)
    except queue.Empty as exc:
        raise AssertionError("timed out waiting for compute host JSON") from exc


@pytest.mark.platforms("linux")
def test_compute_host_line_json_hello_and_shutdown():
    repo = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "tui_gateway.compute_host"],
        cwd=str(repo),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdin is not None
    out = _stdout_queue(proc)
    try:
        # The hello waits behind the child's cold imports: hold it to the supervisor's own
        # budget, not a tighter one that only a quiet machine meets (~1.3s idle, 5s+ loaded).
        from tui_gateway.host_supervisor import _HELLO_TIMEOUT_SECS

        hello = _read_json_line(out, timeout=_HELLO_TIMEOUT_SECS)
        assert hello["type"] == "hello"
        assert hello["host_pid"] == proc.pid

        proc.stdin.write(json.dumps({"type": "bogus", "request_id": "b"}) + "\n")
        proc.stdin.flush()
        error = _read_json_line(out)
        assert error["type"] == "error"
        assert error["message"] == "unknown frame type: bogus"

        proc.stdin.write(json.dumps({"type": "shutdown", "request_id": "stop"}) + "\n")
        proc.stdin.flush()
        assert _read_json_line(out)["type"] == "shutdown.ack"
        proc.wait(timeout=2)
    finally:
        if proc.poll() is None:
            proc.kill()


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.platforms("linux")
def test_close_kills_a_sigterm_ignoring_command_inside_the_flush_reserve(monkeypatch, tmp_path):
    """Every close() caller exits next and shutdown() withholds only ``_FLUSH_RESERVE_SECS`` for
    close: a SIGTERM-ignoring command must be hard-killed before metrics flush without TERM grace."""
    events: list[tuple[str, float]] = []
    real_kill = LocalEnvironment._kill_process
    real_force_kill = LocalEnvironment._force_kill_process
    real_start_graceful = LocalEnvironment._start_graceful_kill

    def _spy_graceful(self, proc):
        events.append(("graceful", time.monotonic()))
        return real_kill(self, proc)

    def _spy_start_graceful(self, proc):
        events.append(("graceful", time.monotonic()))
        return real_start_graceful(self, proc)

    def _spy_force(self, proc):
        events.append(("force", time.monotonic()))
        return real_force_kill(self, proc)

    monkeypatch.setattr(LocalEnvironment, "_kill_process", _spy_graceful)
    monkeypatch.setattr(LocalEnvironment, "_start_graceful_kill", _spy_start_graceful)
    monkeypatch.setattr(LocalEnvironment, "_force_kill_process", _spy_force)
    monkeypatch.setattr(shared_metrics_process, "flush_before_hard_exit",
                        lambda: events.append(("flush", time.monotonic())) or True)

    env = LocalEnvironment(cwd=str(tmp_path))
    marker = 'trap "" TERM; sleep 3541'
    t = threading.Thread(target=lambda: env.execute(marker, timeout=600), daemon=True)
    pgid: int | None = None
    try:
        t.start()

        def registered():
            with fg._live_foreground_cond:
                return [p for _, p in fg._live_foreground.values() if marker in " ".join(map(str, p.args))]

        pgid = os.getpgid(wait_until(registered, timeout=20.0, what="the command registering")[0].pid)
        host = compute_host.ComputeHost(stdout=io.StringIO(), heartbeat_secs=0)
        t0 = time.monotonic()
        host.close()
        elapsed = time.monotonic() - t0
        kinds = [kind for kind, _ in events]
        assert "graceful" not in kinds, f"close() used graceful TERM wait instead of hard kill: {kinds}"
        assert "force" in kinds and "flush" in kinds, events
        assert kinds.index("force") < kinds.index("flush"), events
        assert elapsed < 2.0, f"close() took {elapsed:.2f}s"
        wait_until(lambda: not _group_alive(pgid), timeout=5.0, what="the SIGTERM-ignoring command dying")
    finally:
        if pgid is not None:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
        if t.is_alive():
            t.join(15.0)
        env.cleanup()


def test_the_logger_keeps_its_name_under_python_dash_m(monkeypatch):
    """perf_telemetry reads signals by logger name; ``python -m`` runs this module as ``__main__``."""
    import argparse

    class Started(Exception):
        pass

    def stop(*_args, **_kwargs):
        raise Started

    monkeypatch.setitem(sys.modules, "hermes_bootstrap", type(sys)("hermes_bootstrap"))  # its exports stay out of here
    monkeypatch.setattr(argparse, "ArgumentParser", stop)  # main()'s first step
    with pytest.raises(Started) as stopped:
        runpy.run_path(compute_host.__file__, run_name="__main__")
    module = next(entry.frame.f_globals for entry in stopped.traceback
                  if entry.frame.f_globals.get("__name__") == "__main__" and "ComputeHost" in entry.frame.f_globals)
    assert module["logger"].name == "tui_gateway.compute_host"


def test_gc_lines_carry_the_logger_name_perf_telemetry_reads(monkeypatch, caplog):
    from gateway import gc_tuning
    from hermes_cli import mem_trim, route_metrics

    monitor = route_metrics.GCPauseMonitor()
    monkeypatch.setattr(gc_tuning, "GC_PAUSES", monitor)
    monkeypatch.setattr(mem_trim, "_turn_running", lambda: False)
    thresholds = gc.get_threshold()
    with caplog.at_level(logging.INFO, logger="tui_gateway.compute_host"):
        undo = gc_tuning.tune_child_gc(compute_host.logger)
        try:
            monitor._pauses.append((1.0, 1.4, 2, 7, 0, False))
            monitor.log_pauses(compute_host.logger, "compute_host")
        finally:
            undo()
    assert gc.get_threshold() == thresholds
    for kind in ("gc tuning: ", "gc freeze: ", "gc pause role=compute_host ", "gc refreeze: "):
        assert [r.name for r in caplog.records if r.getMessage().startswith(kind)] == ["tui_gateway.compute_host"], kind
