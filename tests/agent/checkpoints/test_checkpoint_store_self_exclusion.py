"""The checkpoint store must never stage itself.

When the checkpointed working directory is HERMES_HOME (or a profile home under it), the
shadow store at ``<home>/checkpoints/store`` sits inside the tree being snapshotted. Without
an exclusion every snapshot stages the store's own packfiles and per-project index, so each
checkpoint carries the previous one and the store grows by about its own size per snapshot
until ``git add -A`` times out and leaves an index lock behind.
"""

import os
import subprocess
from pathlib import Path

import pytest

from agent.checkpoints.manager import (
    CheckpointManager,
    _project_hash,
    _ref_name,
    _store_path,
)
import agent.checkpoints.manager as _cm

# Tolerant lookup so RED on unmodified main fails inside each test, not at collection.
_stage_all_args = getattr(_cm, "_stage_all_args", None)


def _snapshot_paths(store: Path, workdir: Path) -> list[str]:
    ref = _ref_name(_project_hash(str(workdir)))
    out = subprocess.run(
        ["git", f"--git-dir={store}", "ls-tree", "-r", "--name-only", ref],
        capture_output=True, text=True, check=True,
    ).stdout
    return out.split()


@pytest.fixture()
def home_as_workdir(tmp_path, monkeypatch):
    """A HERMES_HOME that is also the checkpointed working directory, with the store inside it."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("checkpoints:\n  enabled: true\n")
    (home / "notes.md").write_text("one\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Use the system git so PM's lazy acquisition does not bootstrap a runtime under HOME.
    monkeypatch.setattr(
        "agent.checkpoints.manager.selected_git_env",
        lambda base=None: dict(base if base is not None else os.environ),
    )
    return home


class TestStageAllArgs:
    def test_store_outside_workdir_is_plain_add(self, tmp_path):
        assert _stage_all_args(tmp_path / "checkpoints", tmp_path / "project") == ["add", "-A"]

    def test_store_inside_workdir_is_excluded_by_pathspec(self, tmp_path):
        args = _stage_all_args(tmp_path / "home" / "checkpoints", tmp_path / "home")
        assert args[:3] == ["add", "-A", "--"]
        assert ":(exclude,top,literal)checkpoints" in args
        assert ":(exclude,top,literal).checkpoints.lock" in args

    def test_nested_base_uses_relative_posix_path(self, tmp_path):
        args = _stage_all_args(tmp_path / "home" / "state" / "ckpt", tmp_path / "home")
        assert ":(exclude,top,literal)state/ckpt" in args
        assert ":(exclude,top,literal)state/.ckpt.lock" in args

    def test_base_equal_to_workdir_is_plain_add(self, tmp_path):
        # Degenerate: excluding "." would stage nothing; leave the add alone.
        assert _stage_all_args(tmp_path / "home", tmp_path / "home") == ["add", "-A"]


class TestStoreNeverStagesItself:
    def test_snapshots_exclude_the_store_and_its_lock(self, home_as_workdir):
        home = home_as_workdir
        mgr = CheckpointManager(enabled=True, max_snapshots=50)
        store = _store_path()
        assert store.is_relative_to(home)

        assert mgr.ensure_checkpoint(str(home), "first") is True
        first = _snapshot_paths(store, home)
        assert "notes.md" in first
        assert not [p for p in first if p.startswith("checkpoints/")], first
        assert ".checkpoints.lock" not in first

        # The second snapshot is the one that used to stage the first snapshot's objects.
        (home / "notes.md").write_text("two\n")
        mgr._checkpointed_dirs.clear()
        assert mgr.ensure_checkpoint(str(home), "second") is True
        second = _snapshot_paths(store, home)
        assert "notes.md" in second
        assert not [p for p in second if p.startswith("checkpoints/")], second
        assert ".checkpoints.lock" not in second

    @pytest.mark.parametrize("has_large_project_file", [False, True])
    def test_size_preflight_skips_large_store_files(
        self, home_as_workdir, monkeypatch, has_large_project_file,
    ):
        home = home_as_workdir
        store = _store_path()
        mgr = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert mgr.ensure_checkpoint(str(home), "first")

        pack = store / "objects" / "pack" / "large.fixture"
        pack.write_bytes(b"x" * (1024 * 1024 + 1))
        if has_large_project_file:
            (home / "large-project.bin").write_bytes(pack.read_bytes())
        (home / "notes.md").write_text("changed\n")

        sized = []
        exceeds_cap = mgr._exceeds_size_cap

        def record_size(path):
            sized.append(path)
            return exceeds_cap(path)

        monkeypatch.setattr(mgr, "_exceeds_size_cap", record_size)
        mgr._checkpointed_dirs.clear()
        assert mgr.ensure_checkpoint(str(home), "second")
        assert "notes.md" in _snapshot_paths(store, home)
        assert "large-project.bin" not in _snapshot_paths(store, home)
        assert not [path for path in sized if path.is_relative_to(store.parent)]
        assert home / ".checkpoints.lock" not in sized
        assert (home / "large-project.bin" in sized) == has_large_project_file

    def test_nested_store_uses_literal_name_and_keeps_neighbor(
        self, home_as_workdir, monkeypatch,
    ):
        home = home_as_workdir
        base = home / "state[1]" / "checkpoints"
        neighbor = home / "state1" / "checkpoints"
        neighbor.mkdir(parents=True)
        (neighbor / "notes.md").write_text("ordinary project file\n")
        monkeypatch.setattr(_cm, "_resolve_checkpoint_base", lambda: base)
        store = _store_path()
        mgr = CheckpointManager(enabled=True, max_file_size_mb=0)

        # Seed an old snapshot containing both the store and a project path
        # whose name would also match a glob derived from the store path.
        with monkeypatch.context() as legacy:
            legacy.setattr(_cm, "_stage_all_args", lambda *args: ["add", "-A"])
            legacy.setattr(_cm, "_unstage_store", lambda *args: True)
            assert mgr.ensure_checkpoint(str(home), "legacy")
        assert "state[1]/checkpoints/store/HEAD" in _snapshot_paths(store, home)

        (home / "notes.md").write_text("changed\n")
        mgr._checkpointed_dirs.clear()
        assert mgr.ensure_checkpoint(str(home), "second")
        paths = _snapshot_paths(store, home)
        assert "state1/checkpoints/notes.md" in paths
        assert not any(path.startswith("state[1]/") for path in paths)

    def test_diff_and_restore_paths_do_not_stage_the_store(self, home_as_workdir):
        home = home_as_workdir
        mgr = CheckpointManager(enabled=True, max_snapshots=50)
        assert mgr.ensure_checkpoint(str(home), "first") is True
        commit = mgr.list_checkpoints(str(home))[0]["hash"]

        (home / "notes.md").write_text("two\n")
        mgr.record_agent_write(str(home / "notes.md"))
        diff = mgr.diff(str(home), commit)
        assert diff["success"], diff
        assert "notes.md" in diff["diff"]
        assert "checkpoints/" not in diff["diff"]

        plan = mgr._safe_restore_plan(str(home), commit)
        assert plan["success"], plan
        changed = plan.get("restore", []) + plan.get("skipped", [])
        assert "notes.md" in changed
        assert not [p for p in changed if p.startswith("checkpoints/")], changed

    def test_snapshot_repairs_a_store_staged_before_the_fix(self, home_as_workdir, monkeypatch):
        """An index re-seeded from a polluted checkpoint keeps the store unless it is unstaged."""
        home = home_as_workdir
        mgr = CheckpointManager(enabled=True, max_snapshots=50)
        store = _store_path()
        fixed = _cm._stage_all_args
        # Reproduce a store snapshotted by a release without the exclusion.
        with monkeypatch.context() as pre_fix:
            pre_fix.setattr(_cm, "_stage_all_args", lambda base, working_dir: ["add", "-A"])
            pre_fix.setattr(_cm, "_unstage_store", lambda *a, **k: True, raising=False)
            for n in range(2):
                (home / "notes.md").write_text(f"pre-fix {n}\n")
                mgr._checkpointed_dirs.clear()
                assert mgr.ensure_checkpoint(str(home), f"pre-fix {n}") is True
        polluted = _snapshot_paths(store, home)
        assert [p for p in polluted if p.startswith("checkpoints/")], "precondition: store was staged"
        polluted_commit = mgr.list_checkpoints(str(home))[0]["hash"]

        assert _cm._stage_all_args is fixed
        (home / "notes.md").write_text("after fix\n")
        mgr._checkpointed_dirs.clear()
        assert mgr.ensure_checkpoint(str(home), "after fix") is True
        repaired = _snapshot_paths(store, home)
        assert "notes.md" in repaired
        assert not [p for p in repaired if p.startswith("checkpoints/")], repaired
        assert ".checkpoints.lock" not in repaired

        # Comparing against the old polluted checkpoint must not surface the store either.
        mgr.record_agent_write(str(home / "notes.md"))
        diff = mgr.diff(str(home), polluted_commit)
        assert diff["success"], diff
        assert "notes.md" in diff["diff"]
        assert "checkpoints/" not in diff["diff"]
        plan = mgr._safe_restore_plan(str(home), polluted_commit)
        assert plan["success"], plan
        changed = plan.get("restore", []) + plan.get("skipped", [])
        assert "notes.md" in changed
        assert not [p for p in changed if p.startswith("checkpoints/")], changed

        # Rolling back to it restores the project but never rewinds the live store.
        ref = _ref_name(_project_hash(str(home)))
        tip = subprocess.run(["git", f"--git-dir={store}", "rev-parse", ref],
                             capture_output=True, text=True, check=True).stdout.strip()
        result = mgr.restore(str(home), polluted_commit)
        assert result["success"], result
        assert (home / "notes.md").read_text() == "pre-fix 1\n"
        after = subprocess.run(["git", f"--git-dir={store}", "rev-list", ref],
                               capture_output=True, text=True, check=True).stdout.split()
        assert tip in after, "the live ref lost newer history to the captured store copy"

    def test_failed_store_unstage_does_not_publish_a_polluted_checkpoint(
        self, home_as_workdir, monkeypatch,
    ):
        home = home_as_workdir
        store = _store_path()
        mgr = CheckpointManager(enabled=True, max_snapshots=50)
        with monkeypatch.context() as legacy:
            legacy.setattr(_cm, "_stage_all_args", lambda *args: ["add", "-A"])
            legacy.setattr(_cm, "_unstage_store", lambda *args: True)
            assert mgr.ensure_checkpoint(str(home), "legacy")
        assert any(p.startswith("checkpoints/") for p in _snapshot_paths(store, home))
        legacy_tip = mgr.list_checkpoints(str(home))[0]["hash"]

        (home / "notes.md").write_text("changed\n")
        mgr._checkpointed_dirs.clear()
        run_git = _cm._run_git
        lock_failures = []

        def collide_during_unstage(args, *rest, **kwargs):
            if args[:2] != ["rm", "--cached"] or args[-2:] != ["checkpoints", ".checkpoints.lock"]:
                return run_git(args, *rest, **kwargs)
            lock = Path(f"{kwargs['index_file']}.lock")
            with lock.open("xb"):
                pass
            try:
                outcome = run_git(args, *rest, **kwargs)
                lock_failures.append(not outcome[0] and "File exists" in outcome[2])
                return outcome
            finally:
                lock.unlink()

        with monkeypatch.context() as transient:
            transient.setattr(_cm, "_run_git", collide_during_unstage)
            made_checkpoint = mgr.ensure_checkpoint(str(home), "must not publish")
        assert lock_failures == [True]
        assert not made_checkpoint
        assert mgr.list_checkpoints(str(home))[0]["hash"] == legacy_tip

        mgr._checkpointed_dirs.clear()
        assert mgr.ensure_checkpoint(str(home), "recovered")
        assert "notes.md" in _snapshot_paths(store, home)
        assert not any(p.startswith("checkpoints/") for p in _snapshot_paths(store, home))

    def test_project_outside_home_unaffected(self, home_as_workdir, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        (project / "a.py").write_text("x = 1\n")
        mgr = CheckpointManager(enabled=True, max_snapshots=50)
        assert mgr.ensure_checkpoint(str(project), "ctl") is True
        assert _snapshot_paths(_store_path(), project) == ["a.py"]
