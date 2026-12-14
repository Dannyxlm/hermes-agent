"""The two session.info paths must agree on fresh status without waiting for background work."""

import asyncio
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from gateway import session_local_inventory as inventory
from hermes_cli import banner, projects_db as projects, route_metrics, sqlite_safe_read
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tui_gateway import server


@contextmanager
def _home(home):
    token = set_hermes_home_override(home)
    try:
        yield
    finally:
        reset_hermes_home_override(token)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    launch, secondary = tmp_path / "launch", tmp_path / "secondary"
    launch.mkdir()
    secondary.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    with _home(launch):
        try:
            yield launch, secondary
        finally:
            sqlite_safe_read.close_data_version_probes_under(tmp_path)


def test_project_status_shared_but_detached_and_fresh_after_wal_commits(homes, tmp_path, monkeypatch):
    root = str(tmp_path / "workspace")
    nested = os.path.join(root, "nested")
    cwd = os.path.join(nested, "src")
    reads = []
    original = projects.project_for_path

    def record(conn, *args, **kwargs):
        reads.append(1)
        return original(conn, *args, **kwargs)

    monkeypatch.setattr(projects, "project_for_path", record)
    with projects.connect_closing() as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        assert server._project_info_for_cwd(cwd) is None
        assert inventory._project(cwd) is None
        assert len(reads) == 1
        outer = projects.create_project(writer, name="Outer", folders=[root])
        server._project_info_for_cwd(cwd)["name"] = "mutated"
        assert inventory._project(cwd)["name"] == "Outer"
        assert len(reads) == 2
        inner = projects.create_project(writer, name="Inner", folders=[nested])
        assert inventory._project(cwd)["id"] == inner
        path = projects.projects_db_path()
        before = path.stat()
        assert projects.update_project(writer, inner, name="Renamed")
        if writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            # Main-file timestamps alone cannot see this commit.
            assert (path.stat().st_mtime_ns, path.stat().st_size) == (before.st_mtime_ns, before.st_size)
        assert server._project_info_for_cwd(cwd)["name"] == "Renamed"
        assert projects.archive_project(writer, inner)
        assert inventory._project(cwd)["id"] == outer
        assert projects.restore_project(writer, inner)
        assert server._project_info_for_cwd(cwd)["id"] == inner
        assert projects.remove_folder(writer, inner, nested)
        assert inventory._project(cwd)["id"] == outer
        assert projects.delete_project(writer, outer)
        assert server._project_info_for_cwd(cwd) is None


def test_project_status_is_profile_bound_and_recovers_from_replacement(homes, tmp_path):
    launch, secondary = homes
    cwd = str(tmp_path / "shared")
    for home, name in ((launch, "First"), (secondary, "Other")):
        with projects.connect_closing(home / "projects.db") as writer:
            projects.create_project(writer, name=name, folders=[cwd])
    assert server._project_info_for_cwd(cwd)["name"] == "First"
    with _home(secondary):
        assert inventory._project(cwd)["name"] == "Other"
        assert server._project_info_for_cwd(cwd)["name"] == "Other"
    assert inventory._project(cwd)["name"] == "First"
    sqlite_safe_read.close_data_version_probes_under(tmp_path)
    (secondary / "projects.db").replace(launch / "projects.db")
    assert server._project_info_for_cwd(cwd)["name"] == "Other"


def test_failed_project_read_and_missing_version_are_never_reused(homes, tmp_path, monkeypatch):
    cwd = str(tmp_path / "workspace")
    with projects.connect_closing() as writer:
        projects.create_project(writer, name="Visible", folders=[cwd])

    def unreadable(*args, **kwargs):
        raise sqlite3.OperationalError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(projects, "project_for_path", unreadable)
        assert inventory._project(cwd) is None
    assert server._project_info_for_cwd(cwd)["name"] == "Visible"
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_safe_read, "sqlite_data_version_token", lambda path: None)
        patch.setattr(projects, "project_for_path", unreadable)
        assert server._project_info_for_cwd(cwd) is None
    assert inventory._project(cwd)["name"] == "Visible"


def test_mcp_status_uses_fresh_profile_config_and_live_connection_state(homes, monkeypatch):
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_backend import write_config_document
    from tools.mcp import manager, models, transport

    launch, secondary = homes
    for home, enabled in ((launch, True), (secondary, False)):
        write_config_document(home / "config.yaml", {
            "mcp_servers": {"demo": {"command": "fixture", "args": ["original"], "enabled": enabled}}})
    assert manager.get_mcp_status()[0]["status"] == "configured"
    transport._load_mcp_config()["demo"]["args"].append("changed")
    assert load_config_readonly()["mcp_servers"]["demo"]["args"] == ["original"]
    with _home(secondary):
        assert manager.get_mcp_status()[0]["status"] == "disabled"
    scope = models._mcp_registry_scope()
    key = models._resolve_server_key("demo")
    monkeypatch.setitem(models._store.scope_keys, key, scope)
    monkeypatch.setitem(models._store.connect_errors, key, "offline")
    assert manager.get_mcp_status()[0]["status"] == "failed"
    write_config_document(launch / "config.yaml", {"mcp_servers": {}})
    assert manager.get_mcp_status() == []


def test_pending_passive_update_never_waits_and_next_snapshot_reports_result(monkeypatch):
    waits = []

    class Pending(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return self.is_set()

    done = Pending()
    monkeypatch.setattr(inventory, "_update_prefetch_started", True)
    monkeypatch.setattr(banner, "_update_check_started", True)
    monkeypatch.setattr(banner, "_update_check_done", done)
    monkeypatch.setattr(banner, "_update_result", None)
    assert inventory.volatile_inventory("")["update_behind"] is None
    monkeypatch.setattr(banner, "_update_result", 7)
    done.set()
    assert inventory.volatile_inventory("")["update_behind"] == 7
    assert all(timeout == 0 for timeout in waits)


def test_info_stage_names_and_overflow_are_bounded(caplog):
    metrics = route_metrics.RouteMetrics(max_labels=2)
    label = ("rpc", "session.info", "desktop", "1", "success")
    stages = {"projects_db": 2, "PRIVATE_SENTINEL": 2, "persist": 3}
    metrics.record(label, 4, 0, info_ms=stages)
    metrics.record((*label[:-1], "error"), 4, 0, info_ms=stages)
    with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
        metrics.emit_summary()
    report = caplog.records[-1].message
    assert "PRIVATE_SENTINEL" not in report
    rows = {item["label"][0]: item for item in json.loads(report.split("route_metrics ", 1)[1])}
    assert set(rows["rpc"]["info_stages"]) == {"projects_db"}
    assert "info_stages" not in rows["other"]


@pytest.mark.parametrize("scenario, expected_opens", [("clear", 1), ("busy", 2), ("unknown", 2)])
def test_profile_receipts_reuse_only_a_clear_local_handle(homes, monkeypatch, scenario, expected_opens):
    import persistence_assembly
    from tests.fixtures.storage_seed import seed_session
    from tui_gateway import owner_forward

    _, secondary = homes
    key = "fixture"
    session = {"session_key": key, "profile_home": str(secondary), "history_lock": threading.Lock()}
    scope = persistence_assembly.profile_scope(home=secondary)
    open_store = persistence_assembly.open_persistence
    with open_store(scope) as store:
        seed_session(store, key, "test")
        if scenario == "unknown":
            first = store.runtime.begin_epoch(instance_id="first")
            store.admissions.admit(epoch=first, principal_id="owner", session_id=key, request_id="lost",
                                   payload={"text": "synthetic"})
            store.admissions.claim(epoch=first, session_id=key)
            store.admissions.recover(epoch=store.runtime.begin_epoch(instance_id="next"))

    opens, acquired, owner_calls = [], [], []

    def tracked(target, **kwargs):
        opens.append(target.hermes_home_key)
        if scenario == "busy" and len(opens) == 1:
            raise sqlite3.OperationalError("busy")
        acquired.append(open_store(target, **kwargs))
        return acquired[-1]

    def unavailable(home):
        owner_calls.append(home)
        # No borrowed store survives a potentially slow owner RPC.
        with pytest.raises(RuntimeError, match="after close"):
            acquired[0].require_open()
        raise OSError("offline fixture")

    monkeypatch.setattr(persistence_assembly, "open_persistence", tracked)
    monkeypatch.setattr(owner_forward, "discover_owner", unavailable)
    info = server._session_control_info(session)
    assert info == {"pending_submissions": [], "blocking_unknown": [], "queue_receipts": []}
    assert opens == [scope.hermes_home_key] * expected_opens
    assert owner_calls == ([secondary.resolve()] if scenario == "unknown" else [])
    for handle in acquired:
        with pytest.raises(RuntimeError, match="after close"):
            handle.require_open()


def test_session_info_measures_actual_lock_wait_and_omits_private_values(tmp_path, monkeypatch, caplog):
    from persistence_assembly import open_persistence, profile_scope
    from tests.tui_gateway.test_submit_time_user_row import _desktop_session

    metrics = route_metrics.RouteMetrics()
    db = open_persistence(profile_scope(home=tmp_path))
    sid, _ = _desktop_session(monkeypatch, db)
    session = server._sessions[sid]
    lock = session["history_lock"]
    clock = [0.0]

    class TimedLock:
        def __enter__(self):
            clock[0] += .3
            return lock.__enter__()

        def __exit__(self, *args):
            return lock.__exit__(*args)

    async def app(scope, receive, send):
        with route_metrics.rpc_dispatch_metrics("session.info", server._methods):
            reply = await asyncio.to_thread(server.handle_request, {
                "id": "PRIVATE_SENTINEL", "method": "session.info", "params": {"session_id": sid}})
            assert reply["result"]["pending_submissions"] == []
            await send({"type": "websocket.send", "text": json.dumps(reply)})

    async def sink(message):
        assert message["type"] == "websocket.send"

    try:
        monkeypatch.setitem(session, "history_lock", TimedLock())
        monkeypatch.setattr(route_metrics, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
        scope = {"type": "websocket", "headers": [(b"user-agent", b"HermesMobile/123")]}
        asyncio.run(route_metrics.RouteMetricsMiddleware(app, metrics)(scope, None, sink))
        with caplog.at_level("INFO", logger="hermes_cli.web_server.route_metrics"):
            metrics.emit_summary()
        report = caplog.records[-1].message
        assert "PRIVATE_SENTINEL" not in report and str(tmp_path) not in report and sid not in report
        row, = json.loads(report.split("route_metrics ", 1)[1])
        assert row["label"] == ["rpc", "session.info", "phone", "123", "success"]
        assert "submit_stages" not in row
        stages = row["info_stages"]
        assert stages["lock_wait"] == {"count": 1, "over_500_ms": 1, "p50_ms": 1000, "p95_ms": 1000}
        assert {"projects_db", "mcp", "ledger", "queue_receipts"} <= stages.keys()
        assert "owner_receipt" not in stages
    finally:
        server._sessions.pop(sid, None)
        db.close()
