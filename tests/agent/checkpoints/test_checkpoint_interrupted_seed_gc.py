"""Garbage collection between the attempts of an unfinished first checkpoint must not end checkpointing.

Until a project's first checkpoint is published no ref reaches the files its index has staged, so
``git gc --prune=now`` deletes them, while the index still calls them up to date.
"""
import os
from pathlib import Path

import pytest

from agent.checkpoints import manager as cm
from agent.checkpoints.maintenance import prune_checkpoints
from agent.checkpoints.pruning import GC_PENDING_NAME, seed_in_progress


@pytest.fixture()
def interrupted_seed(tmp_path, monkeypatch):
    """A project whose files are staged but whose first checkpoint failed before it was published."""
    project = tmp_path / "project"
    project.mkdir()
    notes = project / "notes.md"
    notes.write_text("before\n", encoding="utf-8")
    # Git restages a file changed in the same second as its index, which would hide the damage.
    os.utime(notes, (1_600_000_000, 1_600_000_000))
    manager = cm.CheckpointManager(enabled=True, off_turn_seed=False)
    with monkeypatch.context() as patched:
        patched.setattr(cm, "_stage", lambda *_args: (False, "interrupted", []))
        assert not manager.ensure_checkpoint(str(project), "interrupted")
    store = cm._store_path()
    assert seed_in_progress(store, cm._project_hash(str(project)))
    assert _write_tree(store, project)
    manager.new_turn()
    return manager, project, store


def _write_tree(store: Path, project: Path) -> bool:
    """Whether every file staged for ``project`` is still in the store."""
    index = cm._index_path(store, cm._project_hash(str(project)))
    ok, _, _ = cm._run_git(["write-tree"], store, str(project), index_file=index, allowed_returncodes={128})
    return ok


def _assert_checkpoints_and_restores(manager, project: Path) -> None:
    assert manager.ensure_checkpoint(str(project), "first"), manager.last_status(str(project))
    target = manager.list_checkpoints(str(project))[0]["hash"]
    (project / "notes.md").write_text("after\n", encoding="utf-8")
    assert manager.restore(str(project), target, safe=False)["success"]
    assert (project / "notes.md").read_text(encoding="utf-8") == "before\n"


def test_maintenance_leaves_no_index_naming_deleted_files(interrupted_seed):
    manager, project, store = interrupted_seed
    (store / GC_PENDING_NAME).touch()

    assert prune_checkpoints(retention_days=0)["errors"] == 0

    assert _write_tree(store, project)
    _assert_checkpoints_and_restores(manager, project)


def test_seed_index_already_damaged_by_an_earlier_gc_recovers(interrupted_seed):
    manager, project, store = interrupted_seed
    ok, _, err = cm._run_git(["gc", "--prune=now", "--quiet"], store, str(project))
    assert ok, err
    assert not _write_tree(store, project)

    _assert_checkpoints_and_restores(manager, project)
