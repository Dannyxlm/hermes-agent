"""What an Agents poll reads from a large store, not how long it takes: every page it touches may be a disk read."""
import json
import sqlite3
import time

from hermes_family import Family, invalidate_profile_cache, read_profile
import hermes_family_storage as storage
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.test_hermes_family import launch
from tests.tui_gateway.test_methods_mobile import rpc

pytest_plugins = ["tests.tui_gateway.test_methods_mobile", "tests.tui_gateway.test_family"]


def test_cross_profile_edges_do_not_scan_the_profiles_own_launches(tmp_path, monkeypatch):
    import hermes_cli.sqlite_safe_read as safe_read
    path, work, connect = tmp_path / "state.db", [], safe_read.connect_tracked

    def counting(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_progress_handler(lambda: work.append(1), 10)
        return conn

    monkeypatch.setattr(safe_read, "connect_tracked", counting)

    def steps():
        work.clear()
        assert set(storage._cross_profile_edges(path.resolve(), "main")) == {("atlas", "a"), ("zoe", "z")}
        return len(work)

    with SessionDB(path) as db:
        for sid, profile, chat in (("1", "atlas", "a"), ("2", "zoe", "z"), ("3", "zoe", "z")):
            launch(db.connection, sid, launcher=chat, launcher_profile=profile)
        db.connection.commit()
        few = steps()
        for i in range(3000):
            launch(db.connection, f"own-{i}", launcher=f"chat-{i}", launcher_profile="main")
        db.connection.commit()
        assert steps() <= few + 5, "the read grows with the profile's own launches"


def test_phone_reads_no_chat_policy_and_answers_the_same(family_home, monkeypatch):
    with SessionDB(family_home / "state.db") as db:
        db.set_meta("gateway.local_policy.v1:logical", json.dumps({
            "entry": {"session_id": "root"}, "principal_id": "owner", "policy": "x" * 100_000}))
    path = family_home / "state.db"
    invalidate_profile_cache()
    full = read_profile("default", path, seeds=[("default", "root")])
    assert full.aliases == {"logical": "root"}
    # Cached apart: a read without policies must never answer one that checks them.
    bare = read_profile("default", path, seeds=[("default", "root")], policies=False)
    assert (bare.aliases, bare.owners) == ({}, {})
    assert read_profile("default", path, seeds=[("default", "root")]).aliases == {"logical": "root"}
    assert (bare.sessions, bare.launches) == (full.sessions, full.launches)

    invalidate_profile_cache()
    statements = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert "result" in rpc("session.family", profile="default", session_id="root", since=0)
    assert "result" in rpc("family.overview", since=0)
    assert any("FROM work_launches" in sql for sql in statements)
    assert not [sql for sql in statements if "FROM state_meta" in sql]


def test_overview_reads_only_the_reports_it_shows(tmp_path):
    path, now = tmp_path / "state.db", time.time()
    with SessionDB(path) as db:
        db.create_session("root", "cli")
        for sid, outcome in (("good", "completed"), ("bad", "failed")):
            db.create_session(sid, "local", parent_session_id="root")
            launch(db.connection, f"thread:{sid}", kind="lane")
            db.connection.execute("UPDATE work_launches SET child_session_id=? WHERE launch_id=?", (sid, f"thread:{sid}"))
            db.append_message(sid, "assistant", f"{sid} report\nmore")
            db.connection.execute(
                "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, lineage_json, "
                "payload_json, payload_digest, intent, status, outcome) "
                "VALUES (?,?,'p',?,'[]','{}','d','queue','terminal',?)", (sid, sid, sid, outcome))
        db.connection.commit()
    statements = []
    snapshot = read_profile("default", path, since=now - 60, trace=statements.append)
    assert sum("FROM messages" in sql for sql in statements) == 1
    failed = Family({"default": snapshot}, now=now).overview(since=0)["failed"]
    assert [(n["session_id"], n["report_hint"]) for n in failed] == [("bad", "bad report")]
    # Opened as a chat, its family still shows every finished thread's report.
    family = Family({"default": read_profile("default", path, seeds=[("default", "root")], since=now - 60)}, now=now)
    hints = {n["session_id"]: n["report_hint"] for n in family.session_family("default", "root", since=0)["nodes"]}
    assert hints == {"good": "good report", "bad": "bad report"}
