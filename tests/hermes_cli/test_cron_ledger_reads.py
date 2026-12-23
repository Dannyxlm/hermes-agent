"""The cron run ledger is read with certainty or not at all: never a sidecar left behind, never a false "idle"."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cron import executions
from hermes_cli import web_server_cron_cache as cache
from hermes_cli.web_routers import cron as cron_routes
from hermes_cli.web_server_read_plane import create_read_plane_app
from tests.hermes_cli.test_web_server_read_plane import _seed_profile_env
from tests.persistence_sqlite.core._fork_store import SessionDB

JOB = "job-rp-1"
SESSION = f"cron_{JOB}_20261201_000000"
TOKEN = "ledger-test-token"
LONG_AGO = (1_000_000_000, 1_000_000_000)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """One seeded job and its open run session, plus ways to write its ledger and read it from either server."""
    root = _seed_profile_env(tmp_path, monkeypatch)
    with SessionDB(db_path=root / "state.db") as store:
        store.create_session(SESSION, source="cron")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", TOKEN)
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    path = root / "cron" / "executions.db"
    second = count()

    def add(conn, attempt, status="running", started=True):
        pid = os.getpid()
        conn.execute(
            "INSERT INTO executions(id,job_id,source,process_id,pid,process_started_at,status,claimed_at) "
            "VALUES (?,?,'test','scheduler',?,?,?,?)",
            (attempt, JOB, pid, (executions._process_start_time(pid) or 1) if started else None, status,
             f"2026-12-01T00:00:{next(second):02}+00:00"))
        conn.commit()

    def create(journal="WAL", attempt="run", **row):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(f"PRAGMA journal_mode={journal}")
            executions._initialize_schema(conn)
            add(conn, attempt, **row)
        os.utime(path, LONG_AGO)

    def files():
        return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in path.parent.iterdir()}

    def reader():
        monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
        return TestClient(create_read_plane_app(webapp_home=root),
                          headers={"Host": "127.0.0.1", "X-Hermes-Session-Token": TOKEN})

    def gateway():
        monkeypatch.delenv("HERMES_READ_PLANE_ONLY", raising=False)
        app = FastAPI()
        app.include_router(cron_routes.router)
        return TestClient(app)

    return SimpleNamespace(root=root, path=path, private=private, create=create, add=add, files=files,
                           reader=reader, gateway=gateway)


def live(response):
    assert response.status_code == 200, response.text
    run = response.json()[0]["live_execution"]
    return run and run["id"]


def assert_delegated(client):
    for route in ("/api/cron/jobs", f"/api/sessions/{SESSION}", f"/api/sessions/batch?ids=sess-rp-1,{SESSION}"):
        assert client.get(route).status_code == 503, route
    assert client.get("/api/sessions/sess-rp-1").status_code == 200


def test_no_ledger_yet_is_an_empty_history(ledger):
    before = ledger.files()
    client = ledger.reader()
    job = client.get("/api/cron/jobs").json()[0]
    assert job["latest_execution"] is None and job["live_execution"] is None
    assert client.get(f"/api/sessions/{SESSION}").json()["scheduler_owned"] is False
    assert ledger.files() == before


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_a_closed_ledger_is_read_without_touching_its_folder(ledger, journal):
    ledger.create(journal)
    before = ledger.files()
    assert set(before) == {"executions.db", "jobs.json"}
    client = ledger.reader()
    assert live(client.get("/api/cron/jobs")) == "run"
    assert client.get(f"/api/sessions/{SESSION}").json()["scheduler_owned"] is True
    assert ledger.files() == before
    assert list(ledger.private.iterdir()) == [], "the private copy is gone once it has been read"
    assert live(ledger.gateway().get("/api/cron/jobs")) == "run"


def test_an_open_wal_ledger_includes_commits_still_in_the_wal(ledger):
    ledger.create()
    with closing(sqlite3.connect(ledger.path)) as writer:
        ledger.add(writer, "in-the-wal")
        names = set(ledger.files())
        assert {"executions.db-wal", "executions.db-shm"} <= names
        client = ledger.reader()
        assert live(client.get("/api/cron/jobs")) == "in-the-wal"
        assert client.get(f"/api/sessions/{SESSION}").json()["scheduler_owned"] is True
        assert set(ledger.files()) == names
        assert list(ledger.private.iterdir()) == []


def test_idle_sidecars_left_by_a_gateway_read_are_usable_on_read_only_storage(ledger):
    ledger.create()
    assert live(ledger.gateway().get("/api/cron/jobs")) == "run"
    assert {"executions.db-wal", "executions.db-shm"} <= set(ledger.files()), "SQLite leaves them after a read"
    folder = ledger.path.parent
    names = [*folder.iterdir(), folder]
    modes = {path: path.stat().st_mode for path in names}
    try:
        for path in names:
            path.chmod(0o555 if path.is_dir() else 0o444)
        assert live(ledger.reader().get("/api/cron/jobs")) == "run"
    finally:
        for path in reversed(names):
            path.chmod(modes[path])


def test_a_warm_reader_sees_the_next_run(ledger):
    ledger.create()
    client = ledger.reader()
    assert live(client.get("/api/cron/jobs")) == "run"
    with closing(sqlite3.connect(ledger.path)) as writer:
        ledger.add(writer, "next")
        assert live(client.get("/api/cron/jobs")) == "next"
    os.utime(ledger.path, (LONG_AGO[0] + 60, LONG_AGO[1] + 60))
    assert live(client.get("/api/cron/jobs")) == "next"


def _stays_open(ledger, held):
    writer = sqlite3.connect(ledger.path, check_same_thread=False)  # closed by the test, opened by a worker
    held.append(writer)
    ledger.add(writer, "arrived")


def _commits_and_closes(ledger, _held):
    with closing(sqlite3.connect(ledger.path)) as writer:
        ledger.add(writer, "arrived")


def _rewrites_in_place(ledger, _held):
    raw = ledger.path.read_bytes()
    ledger.path.write_bytes(raw)


def _replaces(ledger, _held):
    other = ledger.path.with_name("other.db")
    other.write_bytes(ledger.path.read_bytes())
    os.utime(other, LONG_AGO)
    other.replace(ledger.path)


def _creates_shared_memory(ledger, _held):
    Path(f"{ledger.path}-shm").touch()


@pytest.mark.parametrize("arrival", [
    _stays_open, _commits_and_closes, _rewrites_in_place, _replaces, _creates_shared_memory])
def test_a_writer_arriving_during_the_copy_is_never_answered_from_it(ledger, monkeypatch, arrival):
    ledger.create(attempt="stale")
    held = []

    class InterruptedFile:
        """The ledger as the copy reads it, with the writer arriving once its first bytes are in."""

        def __init__(self, handle):
            self.handle, self.arrived = handle, False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.handle.close()

        def read(self, size):
            raw = self.handle.read(size)
            if not self.arrived:
                self.arrived = True
                arrival(ledger, held)
            return raw

    monkeypatch.setattr(cache, "open", lambda *args: InterruptedFile(open(*args)), raising=False)
    client = ledger.reader()
    try:
        assert client.get("/api/cron/jobs").status_code == 503
        assert list(ledger.private.iterdir()) == []
    finally:
        for writer in held:
            writer.close()


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
@pytest.mark.parametrize("warm", [False, True])
def test_a_lone_sidecar_is_refused_even_after_a_good_read(ledger, suffix, warm):
    ledger.create()
    client = ledger.reader()
    if warm:
        assert live(client.get("/api/cron/jobs")) == "run"
    Path(f"{ledger.path}{suffix}").touch()
    names = set(ledger.files())
    assert_delegated(client)
    assert set(ledger.files()) == names


def _written_just_now(path):
    os.utime(path)


def _too_large(path):
    with open(path, "ab") as handle:
        handle.truncate(cache._MAX_LEDGER_COPY_BYTES + 1)


def _truncated(path):
    path.write_bytes(path.read_bytes()[:50])


def _empty(path):
    path.write_bytes(b"")


def _not_sqlite(path):
    path.write_bytes(b"x" * 4096)


def _mixed_versions(path):
    raw = bytearray(path.read_bytes())
    raw[18:20] = (1, 2)
    path.write_bytes(raw)


def _damaged_pages(path):
    raw = path.read_bytes()
    path.write_bytes(raw[:100] + b"\xff" * (len(raw) - 100))


def _no_ledger_table(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE executions")


@pytest.mark.parametrize("damage", [
    _written_just_now, _too_large, _truncated, _empty, _not_sqlite, _mixed_versions, _damaged_pages, _no_ledger_table])
def test_anything_the_reader_cannot_vouch_for_is_delegated(ledger, damage):
    ledger.create()
    damage(ledger.path)
    if damage is not _written_just_now:
        os.utime(ledger.path, LONG_AGO)
    names = set(ledger.files())
    assert_delegated(ledger.reader())
    assert set(ledger.files()) == names
    assert list(ledger.private.iterdir()) == []


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_a_run_without_a_process_start_time_is_left_to_the_gateway(ledger, journal):
    ledger.create(journal, started=False)
    assert_delegated(ledger.reader())


def test_a_ledger_locked_by_a_writer_is_delegated(ledger):
    ledger.create("DELETE")
    with closing(sqlite3.connect(ledger.path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        assert_delegated(ledger.reader())


def test_no_room_for_the_private_copy_is_delegated(ledger, monkeypatch):
    ledger.create()
    monkeypatch.setattr(tempfile, "tempdir", str(ledger.private / "missing"))
    assert_delegated(ledger.reader())


def test_simultaneous_readers_all_get_the_run(ledger, monkeypatch):
    ledger.create()
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    together = threading.Barrier(8, timeout=30)

    def read(_):
        together.wait()
        with cache.open_execution_ledger() as conn:
            return conn.execute("SELECT id FROM executions").fetchone()["id"]

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(read, range(8))) == ["run"] * 8


def test_a_job_store_only_the_gateway_can_read_is_not_an_empty_list(ledger):
    broken = ledger.root / "profiles" / "ops" / "cron"
    broken.mkdir(parents=True)
    (broken.parent / "config.yaml").write_text("{}\n")
    (broken / "jobs.json").mkdir()
    assert ledger.reader().get("/api/cron/jobs").status_code == 503
    assert [job["id"] for job in ledger.gateway().get("/api/cron/jobs").json()] == [JOB]


def test_the_gateway_reports_an_unreadable_ledger_instead_of_idle_jobs(ledger):
    ledger.create()
    _damaged_pages(ledger.path)
    client = ledger.gateway()
    for route in ("/api/cron/jobs", "/api/cron/jobs?profile=default", f"/api/cron/jobs/{JOB}/runs"):
        assert client.get(route).status_code == 503, route
    # An open chat is not blocked by it: ownership is unknown, which is not "finished".
    run = {"id": SESSION, "source": "cron", "ended_at": None, "started_at": 1.0}
    assert cron_routes.cron_run_scheduler_owned(run) is None


def test_jobs_can_still_be_managed_while_the_ledger_is_unreadable(ledger):
    ledger.create()
    _damaged_pages(ledger.path)
    client = ledger.gateway()
    assert client.get(f"/api/cron/jobs/{JOB}").json()["id"] == JOB
    paused = client.post(f"/api/cron/jobs/{JOB}/pause")
    assert paused.status_code == 200, paused.text
    assert client.get(f"/api/cron/jobs/{JOB}").json()["enabled"] is False
