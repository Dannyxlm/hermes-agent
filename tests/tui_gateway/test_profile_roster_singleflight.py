"""Roster polls share committed snapshots and bypass unknown stores."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import os
import sqlite3
import threading

import pytest

from tui_gateway import profile_roster_cache as cache


@pytest.fixture(autouse=True)
def clean_cache():
    cache.invalidate()
    yield
    cache.invalidate()


def test_overlapping_roster_reads_share_a_flight(tmp_path, monkeypatch):
    (tmp_path / "state.db").write_bytes(b"store")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: False)
    started, release, joined = threading.Event(), threading.Event(), threading.Event()

    class ObservedFuture(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout=5)

    monkeypatch.setattr(cache, "Future", ObservedFuture, raising=False)
    reads = []

    def compute():
        reads.append(1)
        started.set()
        assert release.wait(5)
        return {"canonical_session": {"id": "root", "working": None}}

    def read():
        return cache.cached_reader_session_fields(tmp_path, ("owner", False), compute)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(read)
        assert started.wait(5)
        second = pool.submit(read)
        try:
            assert joined.wait(5), "overlapping poll did not join the cold read"
        finally:
            release.set()
        before, after = first.result(5), second.result(5)
    assert reads == [1]
    assert before == after == {"canonical_session": {"id": "root", "working": None}}
    after["canonical_session"]["id"] = "caller mutation"
    assert before["canonical_session"]["id"] == "root"
    assert read()["canonical_session"]["id"] == "root"
    assert reads == [1]


def test_replaced_database_with_same_size_and_mtime_invalidates(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: False)
    target = tmp_path / "state.db"
    target.write_bytes(b"old")
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 1}) == {"n": 1}
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    stat = target.stat()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(target)
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 2}) == {"n": 2}


def test_invalidation_during_compute_cannot_repopulate_cache(tmp_path, monkeypatch):
    (tmp_path / "state.db").write_bytes(b"store")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: False)

    def compute():
        cache.invalidate(tmp_path)
        return {"n": 1}

    assert cache.cached_session_fields(tmp_path, compute) == {"n": 1}
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 2}) == {"n": 2}


def test_returned_nested_values_do_not_mutate_a_cached_roster(tmp_path, monkeypatch):
    (tmp_path / "state.db").write_bytes(b"store")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: False)
    first = cache.cached_session_fields(tmp_path, lambda: {"last_session": {"id": "root"}})
    first["last_session"]["id"] = "changed"
    second = cache.cached_session_fields(tmp_path, lambda: {"last_session": None})
    assert second == {"last_session": {"id": "root"}}


def test_a_fresh_store_write_does_not_join_a_prewrite_flight(tmp_path, monkeypatch):
    (tmp_path / "state.db").write_bytes(b"store")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: True)
    started, release = threading.Event(), threading.Event()

    def old_read():
        started.set()
        assert release.wait(5)
        return {"n": 1}

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(cache.cached_session_fields, tmp_path, old_read)
        assert started.wait(5)
        second = pool.submit(cache.cached_session_fields, tmp_path, lambda: {"n": 2})
        try:
            assert second.result(5) == {"n": 2}
        finally:
            release.set()
        assert first.result(5) == {"n": 1}


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_same_tick_commit_splits_a_real_store_flight(tmp_path, monkeypatch, journal):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(f"PRAGMA journal_mode={journal}")
        db.execute("CREATE TABLE titles (title TEXT)")
        db.execute("INSERT INTO titles VALUES ('one')")
        monkeypatch.setattr(cache, "mtime_is_racy", lambda _: True)
        stamp = path.stat().st_mtime_ns
        files = [path] if journal == "DELETE" else [path, tmp_path / "state.db-wal"]

        def commit(title):
            if journal == "WAL":
                assert db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
            db.execute("UPDATE titles SET title=?", (title,))
            for target in files:
                os.utime(target, ns=(stamp, stamp))
            return [(f.stat().st_ino, f.stat().st_size, f.stat().st_mtime_ns) for f in files]

        before = commit("one")
        started, joined, release = threading.Event(), threading.Event(), threading.Event()

        class ObservedFuture(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout=5)

        monkeypatch.setattr(cache, "Future", ObservedFuture)
        reads = []

        def poll(owner):
            def compute():
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                    title, = conn.execute("SELECT title FROM titles").fetchone()
                reads.append((owner, title))
                if owner == 1 and title == "one":
                    started.set()
                    assert release.wait(10)
                return {"last_session": {"title": title, "owner": owner}}
            return cache.cached_reader_session_fields(tmp_path, (owner,), compute)["last_session"]

        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(poll, 1)
            assert started.wait(5)
            second = workers.submit(poll, 1)
            try:
                assert joined.wait(5), "fresh, unchanged reader did not join"
                assert poll(2) == {"title": "one", "owner": 2}
                assert commit("two") == before
                assert poll(1) == {"title": "two", "owner": 1}
                assert poll(2) == {"title": "two", "owner": 2}
            finally:
                release.set()
            assert first.result(5) == second.result(5) == {"title": "one", "owner": 1}
        assert poll(1) == {"title": "two", "owner": 1}
        # The old reader finishing last must not evict the newer answer.
        assert reads == [(1, "one"), (2, "one"), (1, "two"), (2, "two")]


def test_fresh_probe_failure_and_failed_compute_are_not_hits(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE titles (title TEXT)")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: True)
    read = cache.cached_mobile_bot_canonical

    def unavailable():
        raise OSError("busy")

    with pytest.raises(OSError, match="busy"):
        read(tmp_path, unavailable)
    assert read(tmp_path, lambda: {"n": 1}) == {"n": 1}
    assert read(tmp_path, lambda: {"n": 2}) == {"n": 1}
    monkeypatch.setattr(cache, "_wal_change_token", lambda path: None)
    assert read(tmp_path, lambda: {"n": 3}) == {"n": 3}
    assert read(tmp_path, lambda: {"n": 4}) == {"n": 4}


def test_unknown_wal_does_not_match_a_settled_database(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE titles (title TEXT)")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: False)
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 1}) == {"n": 1}
    original = type(path).stat

    def unreadable(target, *args, **kwargs):
        if target == tmp_path / "state.db-wal":
            raise PermissionError("cannot observe the journal")
        return original(target, *args, **kwargs)

    monkeypatch.setattr(type(path), "stat", unreadable)
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 2}) == {"n": 2}
    assert cache.cached_session_fields(tmp_path, lambda: {"n": 3}) == {"n": 3}


def test_unavailable_roster_retries_without_waiting_for_a_write(tmp_path, monkeypatch):
    import persistence_assembly
    from tests.tui_gateway.test_profiles_list_session_field_cache import _row, _seed

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    home = tmp_path / "profiles" / "reader"
    home.mkdir(parents=True)
    _seed(home, "example", "Bot Chat")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: True)

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("busy")

    with monkeypatch.context() as transient:
        transient.setattr(persistence_assembly, "open_persistence_reader", busy)
        assert _row("reader")["last_session"] is None
    assert _row("reader")["last_session"]["id"] == "example"


def test_unavailable_bot_retries_without_waiting_for_a_write(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "state.db")) as db:
        db.execute("CREATE TABLE titles (title TEXT)")
    monkeypatch.setattr(cache, "mtime_is_racy", lambda _: True)
    read = cache.cached_mobile_bot_canonical
    unavailable = {"unavailable_reason": "canonical_unavailable"}
    assert read(tmp_path, lambda: unavailable) == unavailable
    recovered = {"canonical_session": {"id": "available"}}
    assert read(tmp_path, lambda: recovered) == recovered
