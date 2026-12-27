"""Tests for .gitignore-aware checkpoint file counting and immutable/read-only path skipping."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess

import pytest

import agent.checkpoints.manager as cm
from agent.checkpoints.compaction import compact_checkpoints
from agent.checkpoints.scope import (
    DEFAULT_SKIP_PATHS,
    count_dir_files_with_witnesses,
    is_immutable_or_readonly,
)


def _snapshot_tree(store: Path, workdir: Path) -> list[str]:
    ref = cm._ref_name(cm._project_hash(str(workdir)))
    out = subprocess.run(
        ["git", f"--git-dir={store}", "ls-tree", "-r", "--name-only", ref],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(out.splitlines())


@pytest.fixture(autouse=True)
def _isolated_checkpoint_env(tmp_path, monkeypatch):
    """Isolate HERMES_HOME and negative cache per test."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(cm, "selected_git_env", lambda base=None: dict(base or os.environ))
    cm.clear_max_files_skip_cache()
    yield
    cm.clear_max_files_skip_cache()


# =========================================================================
# Issue 1: .gitignore-aware file counter
# =========================================================================


class TestGitignoreAwareFileCounter:
    def test_gitignore_excluded_files_do_not_trip_max_files_limit_in_git_repo(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "cloudseed-like"
        proj.mkdir()
        subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)
        (proj / ".gitignore").write_text(
            "# Ignored bulk directories\n"
            "private/\n"
            "raw/\n"
            "!/docs/plans/keep/raw/\n"
            "*.db\n",
            encoding="utf-8",
        )
        # 70 gitignored files across private/, raw/, and *.db
        for d in ("outputs/private/batch", "outputs/run1/raw"):
            p = proj / d
            p.mkdir(parents=True)
            for i in range(30):
                (p / f"ignored_{i}.json").write_text(f"{{\"i\": {i}}}\n", encoding="utf-8")
        for i in range(10):
            (proj / f"cache_{i}.db").write_text("sqlite", encoding="utf-8")

        # 3 non-ignored files (plus .gitignore itself = 4 total)
        kept_files = (
            "main.py",
            "outputs/RM/report.md",
            "docs/plans/keep/raw/preserved.md",
        )
        for rel in kept_files:
            target = proj / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"content:{rel}\n", encoding="utf-8")

        monkeypatch.setattr(cm, "_MAX_FILES", 10)
        assert cm._dir_file_count(str(proj)) == len(kept_files) + 1  # + .gitignore
        assert cm._check_exceeds_max_files(str(proj)) is False

        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "before edit") is True
        tree = _snapshot_tree(cm._store_path(), proj)
        assert set(kept_files).issubset(tree)
        assert not any("private/" in p for p in tree)
        assert not any("outputs/run1/raw/" in p for p in tree)
        assert not any(p.endswith(".db") for p in tree)

    def test_gitignore_honored_in_non_git_directory_with_nested_rules(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "plain-dir"
        proj.mkdir()
        assert not (proj / ".git").exists()
        (proj / ".gitignore").write_text("generated/\n", encoding="utf-8")
        gen = proj / "generated"
        gen.mkdir()
        for i in range(25):
            (gen / f"artifact_{i}.txt").write_text("gen\n", encoding="utf-8")

        sub = proj / "sub"
        sub.mkdir()
        (sub / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        for i in range(20):
            (sub / f"scratch_{i}.tmp").write_text("tmp\n", encoding="utf-8")
        (sub / "kept.py").write_text("ok = True\n", encoding="utf-8")
        (proj / "README.md").write_text("hello\n", encoding="utf-8")

        monkeypatch.setattr(cm, "_MAX_FILES", 10)
        # Expect: .gitignore, README.md, sub/.gitignore, sub/kept.py == 4
        assert cm._dir_file_count(str(proj)) == 4
        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "non-git with gitignore") is True

    def test_gitignore_honored_in_python_walk_fallback_when_git_unavailable(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "fallback-dir"
        proj.mkdir()
        (proj / ".gitignore").write_text(
            "private/\n"
            "raw/\n"
            "!/docs/plans/keep/raw/\n"
            "*.db\n",
            encoding="utf-8",
        )
        for d in ("outputs/private/a", "outputs/run/raw"):
            p = proj / d
            p.mkdir(parents=True)
            for i in range(25):
                (p / f"x_{i}.txt").write_text("ignored\n", encoding="utf-8")
        (proj / "state.db").write_text("db", encoding="utf-8")
        (proj / "docs/plans/keep/raw").mkdir(parents=True)
        (proj / "docs/plans/keep/raw/kept.md").write_text("kept\n", encoding="utf-8")
        (proj / "outputs/RM").mkdir(parents=True)
        (proj / "outputs/RM/item.md").write_text("rm\n", encoding="utf-8")

        git_count, _, _ = count_dir_files_with_witnesses(str(proj), cm.DEFAULT_EXCLUDES, 10)

        # Force fallback path by hiding git from resolve_usable_git
        monkeypatch.setattr("hermes_platform.resolver.git.resolve_usable_git", lambda env=None: None)
        walk_count, _, walk_complete = count_dir_files_with_witnesses(str(proj), cm.DEFAULT_EXCLUDES, 10)

        assert git_count == 3  # .gitignore, docs/plans/keep/raw/kept.md, outputs/RM/item.md
        assert walk_count == git_count
        assert walk_complete is True

    def test_nested_git_repo_counted_as_single_entry_matching_git_add(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "outer"
        proj.mkdir()
        (proj / "app.py").write_text("print(1)\n", encoding="utf-8")

        nested = proj / "theme"
        nested.mkdir()
        subprocess.run(["git", "init", str(nested)], check=True, capture_output=True)
        for i in range(25):
            (nested / f"asset_{i}.txt").write_text(f"v{i}\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(nested), "add", "-A"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git", "-C", str(nested),
                "-c", "user.name=Test", "-c", "user.email=test@local",
                "-c", "commit.gpgsign=false",
                "commit", "-m", "init",
            ],
            check=True,
            capture_output=True,
        )

        monkeypatch.setattr(cm, "_MAX_FILES", 10)
        # app.py + nested repo entry "theme/" == 2 (not 26!)
        assert cm._dir_file_count(str(proj)) == 2
        assert cm._check_exceeds_max_files(str(proj)) is False

    def test_negative_cache_invalidates_when_gitignore_edited_in_place(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "edit-gi"
        bulk = proj / "bulk"
        bulk.mkdir(parents=True)
        gi = proj / ".gitignore"
        gi.write_text("# initially empty\n", encoding="utf-8")
        for i in range(8):
            (bulk / f"f_{i}.txt").write_text(f"payload {i}\n", encoding="utf-8")
        (proj / "keep.py").write_text("x = 1\n", encoding="utf-8")

        # Settle timestamps in the past so an in-place edit changes gi mtime_ns while root stays constant.
        past_ns = (os.stat(proj).st_mtime_ns) - 5_000_000_000
        for p in (proj, bulk, gi):
            os.utime(p, ns=(past_ns, past_ns))
        root_mtime_before = os.stat(proj).st_mtime_ns

        monkeypatch.setattr(cm, "_MAX_FILES", 5)
        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "turn-1") is False
        assert mgr.last_status(str(proj))["status"] == "skipped_max_files"
        assert cm._cached_max_files_exceeded(str(proj)) is True

        # Edit .gitignore in place (does NOT modify root dir mtime or bulk/ dir mtime).
        gi.write_text("bulk/\n", encoding="utf-8")
        assert os.stat(proj).st_mtime_ns == root_mtime_before
        assert cm._cached_max_files_exceeded(str(proj)) is False

        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(proj), "turn-2") is True
        assert len(mgr.list_checkpoints(str(proj))) == 1


    def test_git_error_falls_back_cleanly_to_gitignore_aware_walk(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "git-fail-fallback"
        proj.mkdir()
        (proj / ".gitignore").write_text("ignored_bulk/\n", encoding="utf-8")
        bulk = proj / "ignored_bulk"
        bulk.mkdir()
        for i in range(25):
            (bulk / f"f_{i}.txt").write_text("bulk\n", encoding="utf-8")
        (proj / "keep.py").write_text("x = 1\n", encoding="utf-8")

        class _FailingProc:
            stdout = None
            returncode = 128

            def poll(self):
                return 128

            def wait(self, timeout=None):
                return 128

        monkeypatch.setattr("agent.checkpoints.scope.subprocess.Popen", lambda *a, **k: _FailingProc())
        count, _, complete = count_dir_files_with_witnesses(str(proj), cm.DEFAULT_EXCLUDES, 10)
        assert count == 2  # .gitignore + keep.py
        assert complete is True

    def test_count_stops_early_at_max_files_plus_one(self, tmp_path, monkeypatch):
        proj = tmp_path / "over-limit"
        proj.mkdir()
        for i in range(25):
            (proj / f"file_{i}.py").write_text(f"v = {i}\n", encoding="utf-8")

        monkeypatch.setattr(cm, "_MAX_FILES", 5)
        assert cm._dir_file_count(str(proj)) == 6
        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "over") is False
        assert mgr.last_status(str(proj))["status"] == "skipped_max_files"


# =========================================================================
# Critical constraint: DEFAULT_EXCLUDES untouched; outputs/ & evidence/ covered
# =========================================================================


class TestOutputsAndEvidenceCoverage:
    def test_default_excludes_never_contains_outputs_or_evidence(self):
        lowered = {p.lower().strip("/") for p in cm.DEFAULT_EXCLUDES}
        assert "outputs" not in lowered
        assert "evidence" not in lowered
        assert not any("outputs" in p.lower() or "evidence" in p.lower() for p in cm.DEFAULT_EXCLUDES)

    def test_non_ignored_outputs_and_evidence_captured_restored_and_survive_compaction(
        self, tmp_path, monkeypatch,
    ):
        proj = tmp_path / "client-workspace"
        proj.mkdir()
        (proj / ".gitignore").write_text("private/\nraw/\n", encoding="utf-8")
        priv = proj / "private"
        priv.mkdir()
        for i in range(25):
            (priv / f"secret_{i}.json").write_text("{}\n", encoding="utf-8")

        tracked_paths = {
            "RM/outputs/report.md": "rm-v1\n",
            "LNL/outputs/summary.json": "{\"status\": \"v1\"}\n",
            "outputs/daily.md": "daily-v1\n",
            "evidence/receipt.txt": "proof-v1\n",
        }
        for rel, body in tracked_paths.items():
            p = proj / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        monkeypatch.setattr(cm, "_MAX_FILES", 10)
        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(proj), "baseline") is True

        tree = _snapshot_tree(cm._store_path(), proj)
        assert set(tracked_paths).issubset(tree)
        assert not any(p.startswith("private/") for p in tree)

        # Compaction must NOT strip RM/outputs, LNL/outputs, outputs/, or evidence/.
        compact_checkpoints()
        tree_after_compact = _snapshot_tree(cm._store_path(), proj)
        assert set(tracked_paths).issubset(tree_after_compact)

        # Mutate outputs and verify full rollback restores them faithfully.
        (proj / "RM/outputs/report.md").write_text("rm-corrupted\n", encoding="utf-8")
        (proj / "LNL/outputs/summary.json").write_text("{\"status\": \"bad\"}\n", encoding="utf-8")
        commit = mgr.list_checkpoints(str(proj))[0]["hash"]
        res = mgr.restore(str(proj), commit)
        assert res["success"], res
        assert (proj / "RM/outputs/report.md").read_text(encoding="utf-8") == "rm-v1\n"
        assert (proj / "LNL/outputs/summary.json").read_text(encoding="utf-8") == "{\"status\": \"v1\"}\n"


# =========================================================================
# Issue 2: Skip immutable / read-only release trees quietly
# =========================================================================


class TestImmutableAndReadonlySkip:
    @pytest.mark.parametrize(
        "target_path",
        [
            "/opt/cloudseed-immutable",
            "/opt/cloudseed-immutable/current",
            "/opt/cloudseed-immutable/hermes/releases",
            "/opt/cloudseed-immutable/hermes/current",
        ],
    )
    def test_cloudseed_immutable_paths_skipped_without_warnings_or_walks(
        self, target_path, monkeypatch, caplog,
    ):
        walk_calls = 0
        init_calls = 0

        def _forbid_walk(*args, **kwargs):
            nonlocal walk_calls
            walk_calls += 1
            raise AssertionError("immutable path should never be walked")

        def _forbid_init(*args, **kwargs):
            nonlocal init_calls
            init_calls += 1
            raise AssertionError("immutable path should never init checkpoint store")

        monkeypatch.setattr(cm, "count_dir_files_with_witnesses", _forbid_walk)
        monkeypatch.setattr(cm, "_init_store", _forbid_init)

        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        with caplog.at_level(logging.WARNING, logger="agent.checkpoints.manager"):
            assert mgr.ensure_checkpoint(target_path, "before terminal") is False
            assert mgr._take(target_path, "direct take") is False
            assert mgr._maybe_start_off_turn_seed(target_path, "direct seed") is False

        assert walk_calls == 0
        assert init_calls == 0
        assert caplog.records == []
        st = mgr.last_status(target_path)
        assert st is not None
        assert st["status"] == "skipped_immutable"
        assert st["skipped"] is True
        assert st["reason"] == "immutable_path"

    def test_skip_prefix_matches_symlink_into_immutable_and_not_sibling_name(self, tmp_path):
        assert "/opt/cloudseed-immutable" in DEFAULT_SKIP_PATHS
        # Sibling directory sharing string prefix must NOT be falsely treated as immutable.
        sibling = tmp_path / "cloudseed-immutable-dev"
        sibling.mkdir()
        assert is_immutable_or_readonly(
            str(sibling), str(sibling.resolve()), (str(tmp_path / "cloudseed-immutable"),),
        ) is None

        # Symlink pointing inside a configured immutable tree IS skipped.
        immutable_root = tmp_path / "immutable-root"
        rel = immutable_root / "releases" / "v1"
        rel.mkdir(parents=True)
        link = tmp_path / "current-link"
        link.symlink_to(rel)
        assert is_immutable_or_readonly(
            str(link), str(link.resolve()), (str(immutable_root),),
        ) == "immutable_path"

    @pytest.mark.platforms("posix")
    def test_readonly_directory_skipped_quietly_without_warnings_or_walks(
        self, tmp_path, monkeypatch, caplog,
    ):
        release_dir = tmp_path / "readonly-release"
        release_dir.mkdir()
        (release_dir / "app.py").write_text("immutable\n", encoding="utf-8")
        release_dir.chmod(0o555)
        try:
            walk_calls = 0

            def _forbid_walk(*args, **kwargs):
                nonlocal walk_calls
                walk_calls += 1
                raise AssertionError("read-only release dir should not be walked")

            monkeypatch.setattr(cm, "count_dir_files_with_witnesses", _forbid_walk)

            mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
            with caplog.at_level(logging.WARNING, logger="agent.checkpoints.manager"):
                assert mgr.ensure_checkpoint(str(release_dir), "before terminal") is False

            assert walk_calls == 0
            assert caplog.records == []
            st = mgr.last_status(str(release_dir))
            assert st is not None
            assert st["status"] == "skipped_immutable"
            assert st["skipped"] is True
            assert st["reason"] == "read_only_directory"
        finally:
            release_dir.chmod(0o755)

    def test_configured_skip_paths_from_config_and_constructor(
        self, tmp_path, monkeypatch, caplog,
    ):
        custom_root = tmp_path / "custom-immutable"
        child = custom_root / "releases" / "2026-12-23"
        child.mkdir(parents=True)
        (child / "file.txt").write_text("release\n", encoding="utf-8")

        # 1. Via checkpoints.skip_paths in config
        monkeypatch.setattr(
            cm,
            "load_checkpoint_config",
            lambda: {"skip_paths": [str(custom_root)]},
        )
        mgr_cfg = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        with caplog.at_level(logging.WARNING, logger="agent.checkpoints.manager"):
            assert mgr_cfg.ensure_checkpoint(str(child), "auto") is False
        assert caplog.records == []
        assert mgr_cfg.last_status(str(child))["status"] == "skipped_immutable"

        # 2. Via explicit constructor skip_paths
        monkeypatch.setattr(cm, "load_checkpoint_config", dict)
        mgr_arg = cm.CheckpointManager(
            enabled=True, off_turn_seed=False, skip_paths=[str(custom_root)],
        )
        assert mgr_arg.ensure_checkpoint(str(child), "auto") is False
        assert mgr_arg.last_status(str(child))["status"] == "skipped_immutable"
    @pytest.mark.platforms("posix")
    def test_restore_in_readonly_root_still_takes_pre_rollback_snapshot(
        self, tmp_path, monkeypatch,
    ):
        """Pre-rollback safety snapshot must not be skipped when root dir is 0555."""
        store_base = tmp_path / "store"
        monkeypatch.setattr(cm, "_resolve_checkpoint_base", lambda: store_base)
        monkeypatch.setattr(cm, "load_checkpoint_config", dict)

        ws = tmp_path / "ws"
        (ws / "src").mkdir(parents=True)
        target = ws / "src" / "a.txt"
        target.write_text("v1\n", encoding="utf-8")

        mgr = cm.CheckpointManager(enabled=True, off_turn_seed=False)
        assert mgr.ensure_checkpoint(str(ws), "initial") is True
        snaps_before = mgr.list_checkpoints(str(ws))
        assert len(snaps_before) == 1
        initial_hash = snaps_before[0]["hash"]

        # Edit writable file inside a subdirectory, then make workspace root 0555.
        target.write_text("v2-unsaved-edit\n", encoding="utf-8")
        ws.chmod(0o555)
        try:
            res = mgr.restore(str(ws), initial_hash)
            assert res["success"] is True, res
            assert target.read_text(encoding="utf-8") == "v1\n"

            snaps_after = mgr.list_checkpoints(str(ws))
            pre_rollback = [
                s for s in snaps_after
                if "pre-rollback snapshot" in s.get("reason", "")
            ]
            assert len(pre_rollback) == 1, f"expected pre-rollback snapshot, got {snaps_after}"

            # Verify undo-the-undo actually restores the v2 edit.
            undo = mgr.restore(str(ws), pre_rollback[0]["hash"])
            assert undo["success"] is True, undo
            assert target.read_text(encoding="utf-8") == "v2-unsaved-edit\n"
        finally:
            ws.chmod(0o755)


def test_a_packed_checkpoint_ref_still_counts_as_seeded(tmp_path):
    """``git gc`` moves refs into ``packed-refs``; the project must not be seeded off the turn again."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("x = 1\n")
    assert cm.CheckpointManager(enabled=True, off_turn_seed=False).ensure_checkpoint(str(project), "first")
    store, dir_hash = cm._store_path(), cm._project_hash(str(project))
    subprocess.run(["git", f"--git-dir={store}", "pack-refs", "--all"], check=True, capture_output=True)
    assert not (store / cm._ref_name(dir_hash)).exists()

    (project / "main.py").write_text("x = 2\n")
    resumed = cm.CheckpointManager(enabled=True, off_turn_seed=True)
    assert resumed.ensure_checkpoint(str(project), "second") is True
    assert len(resumed.list_checkpoints(str(project))) == 2
