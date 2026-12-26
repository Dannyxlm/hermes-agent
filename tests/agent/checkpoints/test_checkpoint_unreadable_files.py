"""A file Git cannot read, or that vanishes mid-snapshot, costs that file and never the checkpoint."""
import logging
import os

import pytest

from agent.checkpoints import manager as cm
from agent.checkpoints import pruning

pytestmark = [
    pytest.mark.platforms("posix"),
    pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root reads every file"),
]


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    root = tmp_path / "work"
    root.mkdir()
    (root / "main.py").write_text("one\n")
    yield root
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)


@pytest.fixture
def mgr():
    return cm.CheckpointManager(enabled=True, off_turn_seed=False)


def _take(mgr, work, reason):
    mgr.new_turn()
    return mgr.ensure_checkpoint(str(work), reason)


def _files(work, commit):
    ok, out, err = cm._run_git(["ls-tree", "-r", "-z", "--name-only", commit], cm._store_path(), str(work))
    assert ok, err
    return {name for name in out.split("\0") if name}


def _tip(mgr, work):
    return mgr.list_checkpoints(str(work))[0]


def test_first_snapshot_captures_everything_but_the_unreadable(work, mgr, caplog):
    (work / "secret.txt").write_text("private\n")
    (work / "secret.txt").chmod(0)
    (work / "closed").mkdir()
    (work / "closed" / "inside.txt").write_text("private\n")
    (work / "closed").chmod(0)

    with caplog.at_level(logging.WARNING, logger=cm.logger.name):
        assert _take(mgr, work, "first")
        (work / "main.py").write_text("two\n")
        assert _take(mgr, work, "second")

    for entry in mgr.list_checkpoints(str(work)):
        assert _files(work, entry["hash"]) == {"main.py"}
        assert "secret.txt" in entry["reason"] and "closed" in entry["reason"]
    [warning] = [r.getMessage() for r in caplog.records]
    assert "2 unreadable" in warning


def test_background_seed_finishes_past_an_unreadable_file(work):
    (work / "secret.txt").write_text("private\n")
    (work / "secret.txt").chmod(0)
    mgr = cm.CheckpointManager(enabled=True, off_turn_seed=True)
    mgr.ensure_checkpoint(str(work), "first")
    assert mgr.wait_for_seed(str(work))
    assert _files(work, _tip(mgr, work)["hash"]) == {"main.py"}


def test_a_gap_list_longer_than_one_argument_still_commits(work, mgr):
    mgr.max_snapshots = 1
    names = [f"{'n' * 150}-{i:04}" for i in range(1000)]
    for name in names:
        (work / name).write_text("")
        (work / name).chmod(0)
    assert _take(mgr, work, "first")
    (work / "main.py").write_text("two\n")
    assert _take(mgr, work, "second")
    [only] = mgr.list_checkpoints(str(work))  # the count trim rewrites the message too
    result = mgr.restore(str(work), only["hash"])
    assert result["success"], result
    assert result["skipped_unreadable"] == names


def test_a_long_gap_list_never_rides_on_the_rollback_command_line(work, mgr, monkeypatch):
    names = [f"{'n' * 150}-{i:04}" for i in range(1000)]
    for name in names:
        (work / name).write_text("")
        (work / name).chmod(0)
    assert _take(mgr, work, "first")
    (work / "main.py").write_text("two\n")
    real, longest = cm._run_git_result, []

    def run(args, *rest, **kwargs):
        if args[0] == "checkout":
            longest.append(sum(map(len, args)))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(cm, "_run_git_result", run)
    result = mgr.restore(str(work), _tip(mgr, work)["hash"])
    assert result["success"], result
    assert (work / "main.py").read_text() == "one\n"
    assert longest and max(longest) < 50_000


@pytest.mark.parametrize("safe", [False, True])
def test_rollback_keeps_a_file_that_became_unreadable(work, mgr, safe):
    data = work / "data.txt"
    data.write_text("v1\n")
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]
    for path, text in ((data, "v2, never captured\n"), (work / "main.py", "two\n")):
        path.write_text(text)
        mgr.record_agent_write(str(path))
    data.chmod(0)

    assert _take(mgr, work, "after")
    after = _tip(mgr, work)["hash"]
    assert "data.txt" in _files(work, after), "an unreadable file is not a deleted one"
    assert mgr.diff(str(work), before)["success"]

    result = mgr.restore(str(work), before, safe=safe)
    assert result["success"], result
    assert (work / "main.py").read_text() == "one\n"
    assert result["skipped_unreadable"] == ["data.txt"] and "data.txt" in result["reason"]
    refused = mgr.restore(str(work), before, file_path="data.txt")
    assert not refused["success"]
    data.chmod(0o644)
    assert data.read_text() == "v2, never captured\n"

    # ``after`` only carries the older copy, so it cannot put data.txt back either, readable or not.
    result = mgr.restore(str(work), after, safe=False)
    assert result["success"] and result["skipped_unreadable"] == ["data.txt"]
    assert data.read_text() == "v2, never captured\n"
    # The checkpoint that did read it still restores it.
    assert mgr.restore(str(work), before, file_path="data.txt")["success"]
    assert data.read_text() == "v1\n"


@pytest.mark.parametrize("hidden", ["file", "directory"])
def test_safe_rollback_never_deletes_a_file_the_checkpoint_could_not_read(work, mgr, hidden):
    (work / "sub").mkdir()
    target = work / "sub" / "user.txt"
    target.write_text("the user's own\n")
    closed = target if hidden == "file" else target.parent
    closed.chmod(0)
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]

    closed.chmod(0o755)
    for path in (target, work / "main.py"):
        path.write_text("edited\n")
        mgr.record_agent_write(str(path))
    result = mgr.restore(str(work), before, safe=True)
    assert result["success"], result
    assert (work / "main.py").read_text() == "one\n"
    assert target.read_text() == "edited\n"
    assert "sub/user.txt" not in result["restored_files"]


def test_safe_rollback_keeps_a_later_file_that_is_unreadable_now(work, mgr):
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]
    created = work / "created.txt"
    created.write_text("v1\n")
    mgr.record_agent_write(str(created))
    assert _take(mgr, work, "after")
    created.write_text("v2, never captured\n")
    created.chmod(0)
    (work / "main.py").write_text("two\n")
    mgr.record_agent_write(str(work / "main.py"))
    result = mgr.restore(str(work), before, safe=True)
    assert result["success"], result
    assert created.exists() and result["skipped_unreadable"] == ["created.txt"]


@pytest.fixture
def access_lies(monkeypatch):
    """``access()`` grants what ``open()`` refuses (ACLs, network mounts): only ``git add`` finds out."""
    monkeypatch.setattr("agent.checkpoints.scope.os.access", lambda *_args, **_kwargs: True)


@pytest.mark.parametrize("mode", ["full", "safe", "named"])
@pytest.mark.parametrize("other_change", [True, False])
def test_rollback_keeps_what_only_the_pre_rollback_snapshot_found_unreadable(
    work, mgr, access_lies, mode, other_change,
):
    (work / "sub").mkdir()
    data, sibling = work / "sub" / "data.txt", work / "sub" / "sibling.txt"
    data.write_text("v1\n")
    sibling.write_text("one\n")
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]
    data.write_text("v2\n")
    mgr.record_agent_write(str(data))
    assert _take(mgr, work, "after")
    data.write_text("v3, never captured\n")
    data.chmod(0)
    if other_change:  # without it the pre-rollback snapshot has nothing to commit, and still a gap
        sibling.write_text("two\n")
        mgr.record_agent_write(str(sibling))

    result = mgr.restore(str(work), before, safe=mode == "safe", file_path="sub" if mode == "named" else None)
    data.chmod(0o644)
    assert data.read_text() == "v3, never captured\n"
    assert result["success"], result
    assert sibling.read_text() == "one\n"
    assert result["skipped_unreadable"] == ["sub/data.txt"] and "sub/data.txt" in result["reason"]
    assert "sub/data.txt" not in result.get("restored_files", [])


@pytest.mark.parametrize("off_turn", [False, True])
def test_a_whole_chunk_only_git_finds_unreadable_does_not_stall_the_seed(work, access_lies, monkeypatch, off_turn):
    hidden = [f"a{i}.txt" for i in range(5)]
    for name in hidden:
        (work / name).write_text("private\n")
        (work / name).chmod(0)
    calls, real = [], cm.seed_next_chunk

    def counted(*args, **kwargs):
        calls.append(1)
        if len(calls) > 20:
            return "error", "the seed does not end"
        return real(*args, **kwargs)

    monkeypatch.setattr(cm, "SEED_CHUNK_SIZE", 2)
    monkeypatch.setattr(cm, "seed_next_chunk", counted)
    mgr = cm.CheckpointManager(enabled=True, off_turn_seed=off_turn)
    mgr.ensure_checkpoint(str(work), "first")
    if off_turn:
        assert mgr.wait_for_seed(str(work))

    assert len(calls) <= 20
    tip = _tip(mgr, work)
    assert _files(work, tip["hash"]) == {"main.py"}
    assert "a0.txt" in tip["reason"]


def test_the_seed_tries_an_unreadable_path_once(work, mgr, access_lies, monkeypatch):
    (work / "a.txt").write_text("private\n")
    (work / "a.txt").chmod(0)
    for i in range(6):
        (work / f"b{i}.txt").write_text("ok\n")
    offered, real = [], pruning.stage_seed_chunk

    def spy(run, store, cwd, index, paths, **kwargs):
        offered.extend(path for path in paths if path == "a.txt")
        return real(run, store, cwd, index, paths, **kwargs)

    monkeypatch.setattr(cm, "SEED_CHUNK_SIZE", 2)
    monkeypatch.setattr(pruning, "stage_seed_chunk", spy)
    assert _take(mgr, work, "first")
    assert offered == ["a.txt"]
    assert _files(work, _tip(mgr, work)["hash"]) == {"main.py", *(f"b{i}.txt" for i in range(6))}


def test_safe_rollback_never_deletes_what_only_the_pre_rollback_snapshot_found_unreadable(work, mgr, access_lies):
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]
    created = work / "created.txt"
    created.write_text("v1\n")
    mgr.record_agent_write(str(created))
    assert _take(mgr, work, "after")
    created.write_text("v2, never captured\n")
    created.chmod(0)
    result = mgr.restore(str(work), before, safe=True)
    assert result["success"], result
    assert created.exists()
    assert result["skipped_unreadable"] == ["created.txt"] and result["restored_files"] == []


def test_rollback_keeps_a_directory_holding_what_only_the_snapshot_found_unreadable(work, mgr, access_lies):
    entry = work / "entry"
    entry.write_text("once a file\n")
    assert _take(mgr, work, "before")
    before = _tip(mgr, work)["hash"]
    entry.unlink()
    entry.mkdir()
    (entry / "private.txt").write_text("never captured\n")
    (entry / "private.txt").chmod(0)
    (work / "main.py").write_text("two\n")
    result = mgr.restore(str(work), before)
    assert result["success"], result
    assert (entry / "private.txt").exists() and (work / "main.py").read_text() == "one\n"
    assert "entry" in result["skipped_unreadable"]


def _vanish_before_add(monkeypatch, path, *, times=1):
    """Unlink ``path`` after the listing and before Git opens it; ``times`` > 1 brings it back between tries."""
    real, removed = cm._run_git_result, []

    def run(args, *rest, **kwargs):
        if args[0] == "add" and len(removed) < times:
            removed.append(path)
            path.unlink()
            result = real(args, *rest, **kwargs)
            if times > 1:
                path.write_text("back\n")
            return result
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(cm, "_run_git_result", run)
    return removed


@pytest.mark.parametrize("times", [1, 2])
def test_a_file_vanishing_between_the_listing_and_the_add_costs_only_itself(work, mgr, monkeypatch, times):
    lock = work / "app.db-journal"
    lock.write_text("x")
    removed = _vanish_before_add(monkeypatch, lock, times=times)
    assert _take(mgr, work, "first")
    assert removed
    assert "main.py" in _files(work, _tip(mgr, work)["hash"])


@pytest.mark.parametrize("first", [True, False])
def test_a_file_turning_unreadable_between_the_listing_and_the_add(work, mgr, monkeypatch, first):
    if not first:
        assert _take(mgr, work, "first")
    late = work / "late.txt"
    late.write_text("private\n")
    (work / "main.py").write_text("two\n")
    real = cm._run_git_result

    def run(args, *rest, **kwargs):
        if args[0] == "add":
            late.chmod(0)
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(cm, "_run_git_result", run)
    assert _take(mgr, work, "late")
    entry = _tip(mgr, work)
    assert _files(work, entry["hash"]) == {"main.py"}
    assert "late.txt" in entry["reason"]


@pytest.mark.parametrize("back", [False, True])
def test_a_tracked_file_vanishing_inside_git_add(work, mgr, monkeypatch, back):
    """Git's own stat race (``fatal: unable to stat``): gone is a deletion, still there is a gap."""
    journal = work / "app.db-journal"
    journal.write_text("v1")
    assert _take(mgr, work, "first")
    (work / "main.py").write_text("two\n")
    if not back:
        journal.unlink()
    real, failures = cm._run_git_result, []

    def race(args, *rest, **kwargs):
        excluded = any(a.startswith("--pathspec-from-file=") for a in args)
        if args[0] == "add" and (not failures or (back and not excluded)):
            failures.append(args)
            return cm.GitResult(128, "", "fatal: unable to stat 'app.db-journal': No such file or directory")
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(cm, "_run_git_result", race)
    assert _take(mgr, work, "second")
    assert failures
    entry = _tip(mgr, work)
    assert ("app.db-journal" in _files(work, entry["hash"])) is back
    assert ("app.db-journal" in entry["reason"]) is back


@pytest.mark.parametrize("error", [
    "error: insufficient permission for adding an object to repository database objects\nfatal: adding files failed",
    "error: unable to write file objects/ab/cd: No space left on device\nfatal: adding files failed",
    "fatal: Unable to create 'index.lock': File exists.",
])
@pytest.mark.parametrize("first", [True, False])
def test_a_real_git_failure_still_fails(work, mgr, monkeypatch, error, first):
    (work / "secret.txt").write_text("private\n")
    (work / "secret.txt").chmod(0)
    if not first:
        assert _take(mgr, work, "first")
        (work / "main.py").write_text("two\n")
    before = mgr.list_checkpoints(str(work))
    real = cm._run_git_result
    monkeypatch.setattr(cm, "_run_git_result", lambda args, *rest, **kwargs: (
        cm.GitResult(128, "", error) if args[0] == "add" else real(args, *rest, **kwargs)))
    assert not _take(mgr, work, "fails")
    assert mgr.last_status(str(work))["status"] == "error"
    assert mgr.list_checkpoints(str(work)) == before


def test_an_unwritable_store_still_fails(work, mgr):
    assert _take(mgr, work, "first")
    before = mgr.list_checkpoints(str(work))
    objects = cm._store_path() / "objects"
    dirs = [objects, *(p for p in objects.iterdir() if p.is_dir())]
    (work / "main.py").write_text("two\n")
    for path in dirs:
        path.chmod(0o555)
    try:
        assert not _take(mgr, work, "fails")
    finally:
        for path in dirs:
            path.chmod(0o755)
    assert mgr.last_status(str(work))["status"] == "error"
    assert mgr.list_checkpoints(str(work)) == before
