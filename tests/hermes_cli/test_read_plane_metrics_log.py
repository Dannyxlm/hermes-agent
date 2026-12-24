"""The read plane copies its content-free metrics to a private rotating file, and serves on without one."""
import io
import json
import logging
import os
import re
import stat

import pytest

from hermes_cli import route_metrics, web_server_read_plane
from hermes_constants import get_default_hermes_root

LINE = re.compile(r"[\d\-]+ [\d:,]+ (INFO|WARNING) (hermes_cli\.web_server\.route_metrics|hermes_cli\.web_server_read_plane): .+")


@pytest.fixture(autouse=True)
def _loggers(monkeypatch):
    """Each test configures the two process-wide loggers from nothing, and they are put back after it."""
    monkeypatch.delenv("HERMES_READ_PLANE_METRICS_LOG", raising=False)
    logs = [logging.getLogger(name) for name in ("hermes_cli.web_server.route_metrics", "hermes_cli.web_server_read_plane")]
    before = [(log, log.handlers[:], log.level, log.propagate) for log in logs]
    for log in logs:
        log.handlers[:] = []
    yield
    for log, handlers, level, propagate in before:
        for handler in log.handlers:
            handler.close()
        log.handlers[:], log.propagate = handlers, propagate
        log.setLevel(level)


@pytest.fixture
def default_log():
    path = get_default_hermes_root() / "cache" / "read-plane-metrics.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def configure():
    stream = io.StringIO()
    return *web_server_read_plane._configure_read_plane_logging(stream=stream), stream


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.platforms("posix")
def test_the_log_and_every_rotated_file_are_private_and_bounded(default_log):
    umask = os.umask(0)  # the mode must not depend on the unit's umask
    try:
        _metrics_log, log, _stream = configure()
        [handler] = [h for h in log.handlers if isinstance(h, web_server_read_plane._MetricsLogHandler)]
        assert (handler.maxBytes, handler.backupCount) == (5 * 1024 * 1024, 2)
        handler.maxBytes = 2_000
        for i in range(200):
            log.info("event loop lag %d", i)
    finally:
        os.umask(umask)
    files = sorted(default_log.parent.glob("read-plane-metrics.log*"))
    assert [f.name for f in files] == [default_log.name, f"{default_log.name}.1", f"{default_log.name}.2"]
    assert {mode(f) for f in files} == {0o600}
    assert all(f.stat().st_size <= 2_000 for f in files)


def test_the_file_gets_the_metrics_lines_and_nothing_else(default_log):
    _metrics_log, log, stream = configure()
    metrics = route_metrics.RouteMetrics(role="read_plane")
    metrics.record(("http", "/api/sessions/{session_id}/messages", "phone", "20261222", "2xx"), 18.0, 2048)
    metrics.emit_summary()
    log.warning("event loop watchdog (read_plane) blocked 0.35s (threshold 0.25s) stack=a.py:1(f) gc_overlap=false")
    logging.getLogger("hermes_cli.web_routers.sessions").error("transcript text for sess-private-1")
    logging.getLogger().error("prompt text")

    written = default_log.read_text(encoding="utf-8")
    assert written == stream.getvalue(), "the journal and the file say the same"
    lines = written.splitlines()
    assert len(lines) == 2 and all(LINE.fullmatch(line) for line in lines), lines
    assert json.loads(lines[0][lines[0].index("["):])[0]["role"] == "read_plane"
    assert "private" not in written and "prompt" not in written


def test_the_environment_names_another_file(monkeypatch, tmp_path, default_log):
    chosen = tmp_path / "elsewhere.log"
    monkeypatch.setenv("HERMES_READ_PLANE_METRICS_LOG", str(chosen))
    configure()[1].info("gc pause")
    assert "gc pause" in chosen.read_text(encoding="utf-8")
    assert not default_log.exists()


def test_configuring_again_moves_the_log_instead_of_doubling_it(monkeypatch, tmp_path, default_log):
    configure()[1].info("first")
    configure()[1].info("second")
    monkeypatch.setenv("HERMES_READ_PLANE_METRICS_LOG", str(tmp_path / "moved.log"))
    configure()[1].info("third")
    assert [line.rpartition(": ")[2] for line in default_log.read_text(encoding="utf-8").splitlines()] == ["first", "second"]
    assert (tmp_path / "moved.log").read_text(encoding="utf-8").count("third") == 1


def _missing_directory(tmp_path):
    return tmp_path / "missing" / "metrics.log"


def _directory_in_its_place(tmp_path):
    return tmp_path


def _read_only_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes anywhere")
    directory = tmp_path / "read-only"
    directory.mkdir(mode=0o500)
    return directory / "metrics.log"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("unwritable", [_missing_directory, _directory_in_its_place, _read_only_directory])
def test_a_path_that_cannot_be_written_leaves_the_journal_alone(monkeypatch, tmp_path, unwritable):
    path = unwritable(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    monkeypatch.setenv("HERMES_READ_PLANE_METRICS_LOG", str(path))
    metrics_log, log, stream = configure()
    log.warning("event loop lag 0.30s")
    metrics_log.info("route_metrics")
    assert "event loop lag 0.30s" in stream.getvalue() and "route_metrics" in stream.getvalue()
    assert sorted(tmp_path.rglob("*")) == before


def test_a_disk_that_fills_up_later_costs_only_the_copy(default_log, capsys):
    _metrics_log, log, stream = configure()
    [handler] = [h for h in log.handlers if isinstance(h, web_server_read_plane._MetricsLogHandler)]

    class Full(io.StringIO):
        def write(self, _text):
            raise OSError(28, "No space left on device")

    handler.stream.close()
    handler.stream = Full()
    log.warning("event loop lag 0.30s")
    assert "event loop lag 0.30s" in stream.getvalue()
    assert capsys.readouterr().err == "", "no traceback per line in the journal"
