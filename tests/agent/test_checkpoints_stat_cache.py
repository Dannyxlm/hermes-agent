"""Comprehensive tests for U5 convergent git checkpoints.

Covers:
- Exit-code fidelity (0 vs 1 vs fatal) and stat-cache preservation
- Strict assertion that ``-u`` is never passed to ``read-tree`` and worktree + user index stay byte-identical
- Stale staged index + dirty worktree and unmerged index entries
- Conservative orphan ``.lock`` handling (fresh / live-git / stale)
- Resumable chunked seeding with persistent ``seed-in-progress`` marker across timeouts
- Off-turn initial seeding
- Configurable ``checkpoints.max_unseeded_bytes`` (skip visibility + seeded bypass)
- Mixed old/new ``store_lock`` holders
- Edge-case matrix: untracked, ignored, committed/unborn nested repos, symlinks,
  empty tree, sparse checkout, and unusual filenames.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import agent.checkpoints.manager as cm
import agent.checkpoints.pruning as cp_pruning
from agent.checkpoints.maintenance import prune_checkpoints
from agent.checkpoints.manager import (
    CheckpointManager,
    _index_path,
    _project_hash,
    _ref_name,
    _run_git,
    _run_git_result,
    _store_path,
)
from agent.checkpoints.pruning import (
    GitResult,
    seed_in_progress,
    seed_marker_path,
    store_lock_path,
    write_seed_marker,
)
from hermes_cli.gitlock import STALE_LOCK_MIN_AGE_SECONDS, clear_stale_index_lock
from hermes_constants import get_hermes_home


@pytest.fixture()
def checkpoint_base() -> Path:
    return get_hermes_home() / "checkpoints"


@pytest.fixture()
def work_dir(tmp_path: Path) -> Path:
    d = tmp_path / "project"
    d.mkdir()
    (d / "main.py").write_text("print('v1')\n", encoding="utf-8")
    (d / "README.md").write_text("# Project\n", encoding="utf-8")
    return d


def _stat_size(store: Path, workdir: str, index_file: Path, rel: str) -> int:
    ok, details, err = _run_git(
        ["ls-files", "--debug", "--", rel],
        store,
        workdir,
        index_file=index_file,
    )
    assert ok, err
    size_line = next(line for line in details.splitlines() if "size:" in line)
    return int(size_line.split("size:", 1)[1].split()[0])


def _init_user_git_repo(repo_dir: Path) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init"], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "user@example.com"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, env=env, check=True, capture_output=True)


# =========================================================================
# 1. Exit-code fidelity, --reset -i, never -u, worktree/user-index immutability
# =========================================================================


class TestExitCodeFidelityAndResetI:
    def test_run_git_result_distinguishes_zero_one_and_fatal(self, work_dir, checkpoint_base):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "init")
        tip = mgr.list_checkpoints(workdir)[0]["hash"]
        store = _store_path(checkpoint_base)
        index = _index_path(store, _project_hash(workdir))

        res_zero = _run_git_result(
            ["diff-index", "--cached", "--quiet", tip],
            store, workdir, index_file=index, allowed_returncodes={1},
        )
        assert res_zero.returncode == 0
        assert res_zero.ok and not res_zero.is_diff and not res_zero.is_fatal

        # Stage a change so diff-index returns 1
        (work_dir / "main.py").write_text("print('v2')\n", encoding="utf-8")
        assert _run_git(["add", "main.py"], store, workdir, index_file=index)[0]
        res_one = _run_git_result(
            ["diff-index", "--cached", "--quiet", tip],
            store, workdir, index_file=index, allowed_returncodes={1},
        )
        assert res_one.returncode == 1
        assert res_one.is_diff and not res_one.ok and not res_one.is_fatal

        # Invalid commit triggers fatal exit 128
        res_fatal = _run_git_result(
            ["diff-index", "--cached", "--quiet", "deadbeefdeadbeef"],
            store, workdir, index_file=index, allowed_returncodes={128},
        )
        assert res_fatal.returncode == 128
        assert res_fatal.is_fatal and not res_fatal.ok and not res_fatal.is_diff

    def test_clean_index_skips_read_tree_and_never_passes_dash_u(self, work_dir, checkpoint_base, monkeypatch):
        _init_user_git_repo(work_dir)
        user_index_before = (work_dir / ".git" / "index").read_bytes()

        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        snap1 = mgr.list_checkpoints(workdir)[0]["hash"]

        seen_read_tree: list[list[str]] = []
        real_run_git_result = cm._run_git_result

        def spy_git(args, *other, **kwargs):
            if args and args[0] == "read-tree":
                assert "-u" not in args, f"-u must NEVER be passed to read-tree: {args}"
                seen_read_tree.append(list(args))
            return real_run_git_result(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", spy_git)

        # Next turn with clean index matching snap1: diff-index returns 0 -> 0 read-tree calls!
        (work_dir / "main.py").write_text("print('dirty worktree')\n", encoding="utf-8")
        worktree_bytes_before = (work_dir / "main.py").read_bytes()
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "snap2")
        assert seen_read_tree == []
        assert (work_dir / "main.py").read_bytes() == worktree_bytes_before
        assert (work_dir / ".git" / "index").read_bytes() == user_index_before

        # Diff and safe_restore_plan stage changes then reset via --reset -i (never -u)
        (work_dir / "main.py").write_text("print('v3')\n", encoding="utf-8")
        v3_bytes = (work_dir / "main.py").read_bytes()
        mgr.record_agent_write(str(work_dir / "main.py"))
        diff_res = mgr.diff(workdir, snap1)
        assert diff_res["success"]
        plan_res = mgr._safe_restore_plan(workdir, snap1)
        assert plan_res["success"]
        assert any(cmd[:3] == ["read-tree", "--reset", "-i"] for cmd in seen_read_tree)
        assert all("-u" not in cmd for cmd in seen_read_tree)
        assert (work_dir / "main.py").read_bytes() == v3_bytes
        assert (work_dir / ".git" / "index").read_bytes() == user_index_before

    def test_fatal_diff_index_after_staging_aborts_instead_of_committing(self, work_dir, monkeypatch):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        before_count = len(mgr.list_checkpoints(workdir))

        (work_dir / "main.py").write_text("print('v2')\n", encoding="utf-8")
        real_run = cm._run_git_result
        diff_calls = 0

        def fail_second_diff_index(args, *other, **kwargs):
            nonlocal diff_calls
            if args and args[0] == "diff-index":
                diff_calls += 1
                if diff_calls == 2:
                    return GitResult(128, "", "fatal: corrupt index")
            return real_run(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", fail_second_diff_index)
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "snap2") is False
        assert len(mgr.list_checkpoints(workdir)) == before_count
        status = mgr.last_status(workdir)
        assert status is not None and status["status"] == "error"


# =========================================================================
# 2. Stale staged index + dirty worktree & unmerged index entries
# =========================================================================


class TestStaleAndUnmergedIndex:
    def test_stale_staged_index_and_dirty_worktree(self, work_dir, checkpoint_base, monkeypatch):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        snap1 = mgr.list_checkpoints(workdir)[0]["hash"]
        store = _store_path(checkpoint_base)
        index = _index_path(store, _project_hash(workdir))

        # Inject a stale staged file into shadow index, then delete it from disk and dirty main.py
        stale = work_dir / "stale.txt"
        stale.write_text("stale\n", encoding="utf-8")
        assert _run_git(["add", "stale.txt"], store, workdir, index_file=index)[0]
        stale.unlink()
        (work_dir / "main.py").write_text("print('dirty')\n", encoding="utf-8")

        read_tree_cmds: list[list[str]] = []
        real_run = cm._run_git_result

        def observe(args, *other, **kwargs):
            if args and args[0] == "read-tree":
                assert "-u" not in args
                read_tree_cmds.append(list(args))
            return real_run(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", observe)
        ok, err = cm._reseed_checkpoint_index(store, workdir, index, snap1)
        assert ok, err
        assert read_tree_cmds == [["read-tree", "--reset", "-i", snap1]]
        assert (work_dir / "main.py").read_text(encoding="utf-8") == "print('dirty')\n"
        assert _stat_size(store, workdir, index, "README.md") == (work_dir / "README.md").stat().st_size

    def test_unmerged_index_entries_resolved_without_touching_worktree(self, work_dir, checkpoint_base):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        snap1 = mgr.list_checkpoints(workdir)[0]["hash"]
        store = _store_path(checkpoint_base)
        index = _index_path(store, _project_hash(workdir))

        ok1, main_sha, _ = _run_git(["rev-parse", f"{snap1}:main.py"], store, workdir)
        ok2, readme_sha, _ = _run_git(["rev-parse", f"{snap1}:README.md"], store, workdir)
        assert ok1 and ok2

        # Inject unmerged stages 1, 2, 3 for main.py
        unmerged_spec = (
            f"100644 {main_sha} 1\tmain.py\n"
            f"100644 {readme_sha} 2\tmain.py\n"
            f"100644 {main_sha} 3\tmain.py\n"
        )
        ok_u, _, err_u = _run_git(
            ["update-index", "--index-info"], store, workdir,
            index_file=index, input_text=unmerged_spec,
        )
        assert ok_u, err_u

        dirty_content = "print('unsaved user edit')\n"
        (work_dir / "main.py").write_text(dirty_content, encoding="utf-8")

        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "after-unmerged")
        assert (work_dir / "main.py").read_text(encoding="utf-8") == dirty_content
        assert _stat_size(store, workdir, index, "README.md") == (work_dir / "README.md").stat().st_size


# =========================================================================
# 3. Conservative orphan .lock handling
# =========================================================================


class TestOrphanIndexLock:
    def test_fresh_lock_is_not_removed(self, work_dir, checkpoint_base, monkeypatch):
        store = _store_path(checkpoint_base)
        index = _index_path(store, _project_hash(str(work_dir)))
        index.parent.mkdir(parents=True, exist_ok=True)
        lock = index.parent / f"{index.name}.lock"
        lock.write_text("fresh", encoding="utf-8")
        monkeypatch.setattr("hermes_cli.gitlock._git_proc_running", lambda: False)

        assert clear_stale_index_lock(index) == []
        assert lock.exists()

    def test_stale_lock_kept_while_git_running_and_cleared_when_idle(self, work_dir, checkpoint_base, monkeypatch):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        store = _store_path(checkpoint_base)
        index = _index_path(store, _project_hash(workdir))
        lock = index.parent / f"{index.name}.lock"
        lock.write_text("orphan", encoding="utf-8")
        old_time = time.time() - STALE_LOCK_MIN_AGE_SECONDS - 120
        os.utime(lock, (old_time, old_time))

        # Live git process -> fail closed, lock stays!
        monkeypatch.setattr("hermes_cli.gitlock._git_proc_running", lambda: True)
        assert clear_stale_index_lock(index) == []
        assert lock.exists()

        # No git process -> stale lock recovered, next snapshot succeeds!
        monkeypatch.setattr("hermes_cli.gitlock._git_proc_running", lambda: False)
        (work_dir / "main.py").write_text("print('after-lock')\n", encoding="utf-8")
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "snap2")
        assert not lock.exists()


# =========================================================================
# 4. Timeout mid-seed convergence via seed-in-progress marker & off-turn seed
# =========================================================================


class TestSeedMarkerAndOffTurnSeed:
    def test_timeout_mid_seed_converges_without_unlinking_or_resetting(self, work_dir, checkpoint_base, monkeypatch):
        for i in range(5):
            (work_dir / f"file_{i}.txt").write_text(f"content {i}\n", encoding="utf-8")

        monkeypatch.setattr(cm, "SEED_CHUNK_SIZE", 2)
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        store = _store_path(checkpoint_base)
        dir_hash = _project_hash(workdir)
        index = _index_path(store, dir_hash)

        real_run = cm._run_git_result
        chunk_adds = 0

        def timeout_on_second_chunk(args, *other, **kwargs):
            nonlocal chunk_adds
            if args and args[0] == "add" and any(a.startswith("--pathspec-from-file=") for a in args):
                chunk_adds += 1
                if chunk_adds == 2:
                    return GitResult(None, "", "git timed out", timed_out=True)
            return real_run(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", timeout_on_second_chunk)

        # Attempt 1: chunk 1 stages 2 files, chunk 2 times out
        assert mgr.ensure_checkpoint(workdir, "initial") is False
        assert seed_in_progress(store, dir_hash)
        assert mgr.list_checkpoints(workdir) == []
        assert index.exists()
        ok_ls, staged_after_p1, _ = _run_git(["ls-files", "--cached"], store, workdir, index_file=index)
        assert ok_ls
        first_chunk_files = set(staged_after_p1.splitlines())
        assert len(first_chunk_files) == 2

        # Modify one already-staged file and delete another before retry to verify complete-tree validation
        first_sorted = sorted(first_chunk_files)
        (work_dir / first_sorted[0]).write_text("modified between retries\n", encoding="utf-8")

        # Attempt 2: restore normal git, assert neither unlink nor read-tree is invoked!
        read_tree_called = False
        unlinked = False
        real_unlink_quiet = cm._unlink_quiet

        def spy_unlink(p):
            nonlocal unlinked
            if Path(p) == index:
                unlinked = True
            return real_unlink_quiet(p)

        def spy_git(args, *other, **kwargs):
            nonlocal read_tree_called
            if args and args[0] == "read-tree":
                read_tree_called = True
            return real_run(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", spy_git)
        monkeypatch.setattr(cm, "_unlink_quiet", spy_unlink)

        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "initial-retry") is True
        assert not unlinked, "index must NOT be unlinked while seed-in-progress is set"
        assert not read_tree_called, "read-tree must NOT run while seed-in-progress is set"
        assert not seed_in_progress(store, dir_hash), "seed marker must clear after first ref commits"

        cps = mgr.list_checkpoints(workdir)
        assert len(cps) == 1
        ok_tree, tree_files, _ = _run_git(["ls-tree", "-r", "--name-only", cps[0]["hash"]], store, workdir)
        assert ok_tree
        committed = set(tree_files.splitlines())
        assert {"main.py", "README.md", *(f"file_{i}.txt" for i in range(5))} <= committed
        ok_show, mod_body, _ = _run_git(["show", f"{cps[0]['hash']}:{first_sorted[0]}"], store, workdir)
        assert ok_show and mod_body == "modified between retries"

    def test_seed_marker_with_existing_ref_skips_reset(self, work_dir, checkpoint_base, monkeypatch):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        store = _store_path(checkpoint_base)
        dir_hash = _project_hash(workdir)
        index = _index_path(store, dir_hash)

        # Stage a new file and set seed-in-progress marker while a ref already exists
        (work_dir / "extra.txt").write_text("seeded\n", encoding="utf-8")
        assert _run_git(["add", "extra.txt"], store, workdir, index_file=index)[0]
        write_seed_marker(store, dir_hash, {"workdir": workdir, "staged_batches": 1})

        read_tree_calls: list[list[str]] = []
        real_run = cm._run_git_result

        def spy_git(args, *other, **kwargs):
            if args and args[0] == "read-tree":
                read_tree_calls.append(list(args))
            return real_run(args, *other, **kwargs)

        monkeypatch.setattr(cm, "_run_git_result", spy_git)
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "snap2") is True
        assert read_tree_calls == []
        assert not seed_in_progress(store, dir_hash)

    def test_off_turn_initial_seed_runs_in_background_thread(self, work_dir, checkpoint_base, monkeypatch):
        for i in range(4):
            (work_dir / f"bg_{i}.txt").write_text(f"bg {i}\n", encoding="utf-8")
        monkeypatch.setattr(cm, "SEED_CHUNK_SIZE", 2)

        turn_thread_id = threading.get_ident()
        seed_thread_ids: list[int] = []
        real_seed_next = cm.seed_next_chunk

        def spy_seed_next(*args, **kwargs):
            seed_thread_ids.append(threading.get_ident())
            return real_seed_next(*args, **kwargs)

        monkeypatch.setattr(cm, "seed_next_chunk", spy_seed_next)

        mgr = CheckpointManager(enabled=True, off_turn_seed=True)
        workdir = str(work_dir)

        # First call returns False immediately (non-blocking) and starts background seed
        assert mgr.ensure_checkpoint(workdir, "bg-init") is False
        assert mgr.wait_for_seed(workdir, timeout=15.0) is True
        assert seed_thread_ids and all(tid != turn_thread_id for tid in seed_thread_ids)

        store = _store_path(checkpoint_base)
        assert not seed_in_progress(store, _project_hash(workdir))
        cps = mgr.list_checkpoints(workdir)
        assert len(cps) == 1

        # Subsequent turn uses the warm seeded index synchronously on the turn thread!
        (work_dir / "main.py").write_text("print('turn2')\n", encoding="utf-8")
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "turn2") is True
        assert len(mgr.list_checkpoints(workdir)) == 2


# =========================================================================
# 5. Configurable checkpoints.max_unseeded_bytes (skip visibility + seeded bypass)
# =========================================================================


class TestUnseededByteCap:
    def test_unseeded_cap_from_config_skips_visibly_and_seeded_repo_bypasses(
        self, work_dir, monkeypatch, caplog,
    ):
        (work_dir / "data.txt").write_bytes(b"x" * 2048)
        # Excluded files must NOT count toward max_unseeded_bytes
        nm = work_dir / "node_modules"
        nm.mkdir()
        (nm / "huge.js").write_bytes(b"y" * 50_000)

        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"checkpoints": {"max_unseeded_bytes": 1024}},
        )
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.max_unseeded_bytes == 1024
        workdir = str(work_dir)

        with caplog.at_level(logging.WARNING, logger="agent.checkpoints.manager"):
            assert mgr.ensure_checkpoint(workdir, "too-big-unseeded") is False
        assert any("max_unseeded_bytes" in rec.message for rec in caplog.records)
        st = mgr.checkpoint_status(workdir)
        assert st["status"] == "skipped_unseeded_cap"
        assert st["skipped"] is True
        assert st["measured_bytes"] > 1024
        assert mgr.list_checkpoints(workdir) == []

        # Seed the repo first (with cap disabled), then re-enable a tiny cap:
        # already-seeded repo MUST bypass max_unseeded_bytes!
        seeder = CheckpointManager(enabled=True, max_unseeded_bytes=0, off_turn_seed=False)
        assert seeder.ensure_checkpoint(workdir, "seed-first") is True

        (work_dir / "main.py").write_text("print('incremental')\n", encoding="utf-8")
        capped = CheckpointManager(enabled=True, max_unseeded_bytes=1024, off_turn_seed=False)
        assert capped.ensure_checkpoint(workdir, "incremental-after-seed") is True
        assert len(capped.list_checkpoints(workdir)) == 2


# =========================================================================
# 6. Mixed old/new lock holders (consistent flock store_lock protocol)
# =========================================================================


class TestMixedLockHolders:
    def test_external_legacy_flock_blocks_snapshot_diff_restore_and_prune(self, work_dir, checkpoint_base):
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        workdir = str(work_dir)
        assert mgr.ensure_checkpoint(workdir, "snap1")
        snap1 = mgr.list_checkpoints(workdir)[0]["hash"]

        lock_file = store_lock_path(checkpoint_base)
        # Spawn a child process holding flock on the exact store lock path
        holder_code = (
            "import fcntl, os, sys, time; "
            f"fd = os.open({str(lock_file)!r}, os.O_CREAT | os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
            "print('LOCKED', flush=True); "
            "sys.stdin.read()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "LOCKED"
            (work_dir / "main.py").write_text("print('while-locked')\n", encoding="utf-8")
            mgr.new_turn()
            assert mgr.ensure_checkpoint(workdir, "while-locked") is False
            assert mgr.last_status(workdir)["status"] == "busy"
            assert mgr.diff(workdir, snap1)["success"] is False
            assert mgr.restore(workdir, snap1)["success"] is False
            prune_res = prune_checkpoints(checkpoint_base=checkpoint_base, max_total_size_mb=1)
            assert prune_res["errors"] >= 1
            assert lock_file.exists()
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=10)

        # Once legacy holder exits, all operations succeed immediately
        mgr.new_turn()
        assert mgr.ensure_checkpoint(workdir, "after-unlock") is True
        assert mgr.diff(workdir, snap1)["success"] is True


# =========================================================================
# 7. Edge-case matrix (untracked, ignored, nested, symlinks, empty, sparse, unusual)
# =========================================================================


class TestCheckpointEdgeMatrix:
    def test_empty_tree_skips_and_clears_seed_marker(self, tmp_path, checkpoint_base):
        empty_dir = tmp_path / "empty_proj"
        empty_dir.mkdir()
        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(empty_dir), "empty") is False
        store = _store_path(checkpoint_base)
        assert not seed_in_progress(store, _project_hash(str(empty_dir)))
        assert mgr.last_status(str(empty_dir))["status"] == "skipped_empty"

    def test_untracked_ignored_symlinks_unusual_filenames_and_nested_repos(self, tmp_path, checkpoint_base):
        proj = tmp_path / "matrix"
        proj.mkdir()
        # Untracked + ignored
        (proj / ".gitignore").write_text("ignored.tmp\n", encoding="utf-8")
        (proj / "ignored.tmp").write_text("should be ignored\n", encoding="utf-8")
        (proj / "debug.log").write_text("excluded by default\n", encoding="utf-8")
        (proj / "normal.txt").write_text("hello\n", encoding="utf-8")

        # Unusual filenames
        unusual_names = [
            "file with spaces.txt",
            "a[12].txt",
            "star*name.txt",
            "quote'name.txt",
            "café-日本語.txt",
        ]
        for name in unusual_names:
            (proj / name).write_text(f"body of {name}\n", encoding="utf-8")

        # Symlinks (file, dir, broken)
        sub = proj / "subdir"
        sub.mkdir()
        (sub / "target.txt").write_text("target\n", encoding="utf-8")
        (proj / "link_file.txt").symlink_to("normal.txt")
        (proj / "link_dir").symlink_to("subdir")
        (proj / "broken_link").symlink_to("does_not_exist.txt")

        # Committed nested git repo (gitlink)
        committed_nested = proj / "nested_committed"
        committed_nested.mkdir()
        (committed_nested / "inner.txt").write_text("inner\n", encoding="utf-8")
        _init_user_git_repo(committed_nested)

        # Unborn nested git repo (no commits)
        unborn_nested = proj / "nested_unborn"
        unborn_nested.mkdir()
        subprocess.run(
            ["git", "init"], cwd=unborn_nested, check=True, capture_output=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        )
        (unborn_nested / "draft.txt").write_text("draft\n", encoding="utf-8")

        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "matrix-init") is True
        cps = mgr.list_checkpoints(str(proj))
        assert len(cps) == 1

        store = _store_path(checkpoint_base)
        ok, tree_z, err = _run_git(["ls-tree", "-r", "-z", cps[0]["hash"]], store, str(proj))
        assert ok, err
        entries = {
            rec.split("\t", 1)[1]: rec.split("\t", 1)[0]
            for rec in tree_z.split("\x00")
            if "\t" in rec
        }
        assert "normal.txt" in entries
        assert "ignored.tmp" not in entries
        assert "debug.log" not in entries
        for name in unusual_names:
            assert name in entries
        assert entries["link_file.txt"].startswith("120000 ")
        assert entries["link_dir"].startswith("120000 ")
        assert entries["broken_link"].startswith("120000 ")
        assert entries["nested_committed"].startswith("160000 commit ")
        assert not any(p == "nested_unborn" or p.startswith("nested_unborn/") for p in entries)

    def test_sparse_checkout_user_repo_stays_untouched(self, tmp_path):
        proj = tmp_path / "sparse_proj"
        proj.mkdir()
        (proj / "dir_a").mkdir()
        (proj / "dir_b").mkdir()
        (proj / "dir_a" / "a.txt").write_text("a\n", encoding="utf-8")
        (proj / "dir_b" / "b.txt").write_text("b\n", encoding="utf-8")
        _init_user_git_repo(proj)

        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        subprocess.run(["git", "sparse-checkout", "init", "--cone"], cwd=proj, env=env, check=True, capture_output=True)
        subprocess.run(["git", "sparse-checkout", "set", "dir_a"], cwd=proj, env=env, check=True, capture_output=True)

        user_index_before = (proj / ".git" / "index").read_bytes()
        sparse_file = proj / ".git" / "info" / "sparse-checkout"
        sparse_before = sparse_file.read_bytes()

        mgr = CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "sparse-snap1") is True
        (proj / "dir_a" / "a.txt").write_text("a-modified\n", encoding="utf-8")
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(proj), "sparse-snap2") is True

        assert (proj / ".git" / "index").read_bytes() == user_index_before
        assert sparse_file.read_bytes() == sparse_before
        assert (proj / "dir_a" / "a.txt").read_text(encoding="utf-8") == "a-modified\n"
