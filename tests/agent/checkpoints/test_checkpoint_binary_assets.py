"""Images, audio, video and archives stay out of checkpoints.

A store whose checkpoints captured them before they were excluded never overwrites, deletes or
reports them on rollback or diff, and ``compact_checkpoints`` reclaims the space those checkpoints
pin while keeping every restore point.
"""
from __future__ import annotations

import fnmatch
import os
import subprocess

import pytest

import agent.checkpoints.manager as cm
from agent.checkpoints import assets
from agent.checkpoints.compaction import compact_checkpoints
from agent.checkpoints.pruning import measure_non_excluded_bytes
from agent.checkpoints.undo_hint import undo_changed_files
from hermes_constants import get_hermes_home

ASSET_FILES = (
    "hero.png", "shots/SCREEN.PNG", "a.jpg", "b.JPEG", "c.webp", "d.gif", "e.heic", "f.tiff",
    "g.avif", "h.Psd", "voice.wav", "song.mp3", "memo.M4A", "take.flac", "clip.MOV", "bundle.Zip",
)
KEPT_FILES = ("logo.svg", "notes.md", "main.py", "data.json")
OLD_BUILD_EXCLUDES = [p for p in cm.DEFAULT_EXCLUDES if p not in assets.EXCLUDE_GLOBS] + [
    "*.mp4", "*.mov", "*.mkv", "*.webm", "*.zip", "*.tar", "*.tar.gz", "*.tgz", "*.7z", "*.rar", "*.iso",
]


def _git(*args: str, index=None) -> str:
    env = {**os.environ, "GIT_INDEX_FILE": str(index)} if index else None
    return subprocess.run(["git", f"--git-dir={cm._store_path()}", *args], capture_output=True, text=True,
                          check=True, env=env).stdout


def _tree(rev: str) -> list[str]:
    return sorted(_git("ls-tree", "-r", "--name-only", rev).splitlines())


def _hashes(mgr, project) -> list[str]:
    """Checkpoint hashes, oldest first."""
    return [row["hash"] for row in reversed(mgr.list_checkpoints(str(project)))]


@pytest.mark.parametrize("ext", assets.ASSET_EXTENSIONS)
def test_exclude_globs_and_pathspec_rule_agree_in_every_letter_case(ext):
    for name in (f"x.{ext}", f"x.{ext.upper()}", f"x.{ext.title()}", f"dir.{ext}/inner.txt"):
        assert assets.is_asset(name)
        assert any(fnmatch.fnmatchcase(part, glob) for part in name.split("/") for glob in assets.EXCLUDE_GLOBS)
    for name in ("x.svg", "x.md", ext, f"x.{ext}.txt"):
        assert not assets.is_asset(name)
        assert not any(fnmatch.fnmatchcase(name, glob) for glob in assets.EXCLUDE_GLOBS)


@pytest.mark.parametrize("off_turn", [False, True], ids=["inline-seed", "background-seed"])
def test_snapshots_seeds_and_counters_leave_assets_out(tmp_path, off_turn):
    project = tmp_path / "project"
    for name in (*ASSET_FILES, *KEPT_FILES):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(name.encode() * 50)
    mgr = cm.CheckpointManager(enabled=True, off_turn_seed=off_turn)

    taken = mgr.ensure_checkpoint(str(project), "first")
    assert mgr.wait_for_seed(str(project), timeout=120)
    assert taken is not off_turn

    assert _tree(cm._ref_name(cm._project_hash(str(project)))) == sorted(KEPT_FILES)
    assert cm._dir_file_count(str(project)) == len(KEPT_FILES)
    assert measure_non_excluded_bytes(project, cm.DEFAULT_EXCLUDES) == sum(len(n.encode() * 50) for n in KEPT_FILES)
    assert all((project / name).read_bytes() == name.encode() * 50 for name in ASSET_FILES)


def _upgrade_history(tmp_path, monkeypatch, *, take_after_upgrade: bool):
    """s0 (no image) and s1 (image) on a build without the asset excludes; the agent then regenerates
    the image on this build, optionally taking s2 before the rollback under test."""
    project = tmp_path / "project"
    project.mkdir()
    doc, photo = project / "doc.md", project / "outputs" / "photo.png"
    doc.write_text("v0", encoding="utf-8")
    mgr = cm.CheckpointManager(enabled=True, max_snapshots=50)
    with monkeypatch.context() as old_build:
        old_build.setattr(cm, "DEFAULT_EXCLUDES", OLD_BUILD_EXCLUDES)
        assert mgr.ensure_checkpoint(str(project), "s0")
        photo.parent.mkdir()
        for path, content in ((doc, b"v1"), (photo, b"png-v1")):
            path.write_bytes(content)
            mgr.record_agent_write(str(path))
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(project), "s1")
    assert "outputs/photo.png" in _tree(_hashes(mgr, project)[-1])
    for path, content in ((doc, b"v2"), (photo, b"png-v2")):
        path.write_bytes(content)
        mgr.record_agent_write(str(path))
    if take_after_upgrade:
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(project), "s2")
    return project, mgr, doc, photo


@pytest.mark.parametrize("safe", [False, True], ids=["full", "safe"])
@pytest.mark.parametrize(("take_after_upgrade", "target"), [
    pytest.param(True, 0, id="s0-before-image"),
    pytest.param(True, 1, id="s1-captured-image"),
    pytest.param(True, 2, id="s2-after-upgrade"),
    pytest.param(False, 0, id="s0-before-any-new-take"),
    pytest.param(False, 1, id="s1-before-any-new-take"),
])
def test_rollback_across_the_upgrade_never_touches_an_excluded_image(
    tmp_path, monkeypatch, take_after_upgrade, safe, target,
):
    project, mgr, doc, photo = _upgrade_history(tmp_path, monkeypatch, take_after_upgrade=take_after_upgrade)

    result = mgr.restore(str(project), _hashes(mgr, project)[target], safe=safe)

    assert result["success"], result
    assert doc.read_bytes() == f"v{target}".encode()
    # s0 predates the image (safe mode used to delete it as agent-created) and s1 holds an older
    # copy (a full restore used to overwrite it); the pre-rollback snapshot holds neither.
    assert photo.read_bytes() == b"png-v2"
    assert "outputs/photo.png" not in result.get("restored_files", [])


def test_new_snapshot_drops_a_captured_image_from_the_index_without_touching_it(tmp_path, monkeypatch):
    project, mgr, _doc, photo = _upgrade_history(tmp_path, monkeypatch, take_after_upgrade=True)
    s1, s2 = _hashes(mgr, project)[-2:]

    assert _tree(s2) == ["doc.md"]
    assert photo.read_bytes() == b"png-v2"
    index = cm._index_path(cm._store_path(), cm._project_hash(str(project)))
    assert _git("ls-files", index=index).split() == ["doc.md"]
    newest = mgr.list_checkpoints(str(project))[0]
    assert (newest["hash"], newest["files_changed"]) == (s2, 1)
    for diff in (mgr.diff(str(project), s1), mgr.session_diff(str(project))):
        assert diff["success"], diff
        assert "photo.png" not in diff["stat"] + diff["diff"]
        assert "doc.md" in diff["stat"]


def test_undo_hint_names_only_files_a_rollback_would_bring_back(tmp_path, monkeypatch):
    project, mgr, _doc, _photo = _upgrade_history(tmp_path, monkeypatch, take_after_upgrade=False)
    s1_taken = int(_git("log", "-1", "--format=%at", _hashes(mgr, project)[-1]))

    assert undo_changed_files(mgr, str(project), s1_taken, task_id=None) == ["doc.md"]


def test_naming_one_image_still_restores_it_from_a_checkpoint_that_captured_it(tmp_path, monkeypatch):
    project, mgr, doc, photo = _upgrade_history(tmp_path, monkeypatch, take_after_upgrade=True)
    s1 = _hashes(mgr, project)[1]

    result = mgr.restore(str(project), s1, file_path="outputs/photo.png")

    assert result["success"], result
    assert (photo.read_bytes(), doc.read_bytes()) == (b"png-v1", b"v2")


def _images_only_history(tmp_path, monkeypatch, *, empty: bool):
    """A project holding only an image, captured by an older build; with ``empty``, this build's
    first take then commits the empty tree that drops it. Returns the newest checkpoint."""
    project = tmp_path / "creatives"
    project.mkdir()
    banner = project / "banner.png"
    banner.write_bytes(b"png-v1")
    mgr = cm.CheckpointManager(enabled=True)
    with monkeypatch.context() as old_build:
        old_build.setattr(cm, "DEFAULT_EXCLUDES", OLD_BUILD_EXCLUDES)
        assert mgr.ensure_checkpoint(str(project), "old build")
    banner.write_bytes(b"png-v2")
    if empty:
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(project), "this build")
    target = _hashes(mgr, project)[-1]
    assert _tree(target) == ([] if empty else ["banner.png"])
    return project, mgr, banner, target


@pytest.mark.parametrize("empty", [True, False], ids=["empty", "images-only"])
def test_safe_rollback_to_a_checkpoint_without_restorable_files_still_removes_agent_created_files(
    tmp_path, monkeypatch, empty,
):
    project, mgr, banner, target = _images_only_history(tmp_path, monkeypatch, empty=empty)
    notes = project / "notes.md"
    notes.write_text("agent", encoding="utf-8")
    mgr.record_agent_write(str(notes))

    result = mgr.restore(str(project), target, safe=True)

    assert result["success"], result
    assert result["restored_files"] == ["notes.md"]
    assert not notes.exists()
    assert banner.read_bytes() == b"png-v2"


@pytest.mark.parametrize(("empty", "message"), [
    (True, "Nothing to restore: the checkpoint is empty"),
    (False, "Nothing to restore: the checkpoint holds only images, audio, video or archives"),
])
def test_full_rollback_to_a_checkpoint_without_restorable_files_says_why(tmp_path, monkeypatch, empty, message):
    project, mgr, banner, target = _images_only_history(tmp_path, monkeypatch, empty=empty)
    before = mgr.list_checkpoints(str(project))

    result = mgr.restore(str(project), target)

    assert (result["success"], result["error"]) == (False, message)
    assert banner.read_bytes() == b"png-v2"
    assert mgr.list_checkpoints(str(project)) == before  # refused before the pre-rollback snapshot
    if not empty:  # compacted, it is empty, and says so rather than surfacing Git's pathspec error
        assert compact_checkpoints(get_hermes_home() / "checkpoints")["rewritten"] == 1
        result = mgr.restore(str(project), _hashes(mgr, project)[-1])
        assert result["error"] == "Nothing to restore: the checkpoint is empty"


@pytest.mark.parametrize(("kind", "safe"), [
    ("file", False), ("file", True), ("symlink", False), ("symlink", True),
])
def test_rollback_keeps_a_directory_of_assets_now_where_the_checkpoint_has_a_file(tmp_path, kind, safe):
    project = tmp_path / "project"
    project.mkdir()
    doc, shots = project / "doc.md", project / "shots"
    doc.write_text("v0", encoding="utf-8")
    if kind == "file":
        shots.write_text("list of shots", encoding="utf-8")
    else:
        shots.symlink_to("doc.md")
    mgr = cm.CheckpointManager(enabled=True)
    assert mgr.ensure_checkpoint(str(project), "s0")
    mgr.record_agent_write(str(shots))
    shots.unlink()
    (shots / "takes").mkdir(parents=True)
    media = {"a.png": b"png", "B.PNG": b"PNG", "takes/voice.wav": b"wav"}
    for name, content in media.items():
        (shots / name).write_bytes(content)
    doc.write_text("v1", encoding="utf-8")
    mgr.record_agent_write(str(doc))

    result = mgr.restore(str(project), _hashes(mgr, project)[0], safe=safe)

    assert result["success"], result
    assert doc.read_text(encoding="utf-8") == "v0"
    assert {name: (shots / name).read_bytes() for name in media} == media
    assert 'kept directories holding images or audio: ["shots"]' in result["reason"]


def test_a_mistyped_named_restore_fails_in_one_line(tmp_path, monkeypatch):
    project, mgr, _doc, photo = _upgrade_history(tmp_path, monkeypatch, take_after_upgrade=True)
    s1 = _hashes(mgr, project)[1]

    missing = mgr.restore(str(project), s1, file_path="no-such-file.py")
    images_only = mgr.restore(str(project), s1, file_path="outputs")

    assert missing["error"] == "Restore selection matched no files in checkpoint: no-such-file.py"
    assert images_only["error"].startswith("Nothing to restore: the selection holds only images")
    assert "\n" not in images_only["error"] and len(images_only["error"]) < 300
    assert photo.read_bytes() == b"png-v2"


def test_compaction_reclaims_captured_images_and_keeps_every_restore_point(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    render = project / "render.png"
    mgr = cm.CheckpointManager(enabled=True, max_snapshots=50, max_total_size_mb=0)
    with monkeypatch.context() as old_build:
        old_build.setattr(cm, "DEFAULT_EXCLUDES", OLD_BUILD_EXCLUDES)
        for i in range(3):
            render.write_bytes(os.urandom(2_000_000))
            (project / "main.py").write_text(f"v = {i}\n", encoding="utf-8")
            mgr.new_turn()
            assert mgr.ensure_checkpoint(str(project), f"s{i}")
    before = mgr.list_checkpoints(str(project))
    image_blobs = [_git("rev-parse", f"{row['hash']}:render.png").strip() for row in before]
    index = cm._index_path(cm._store_path(), cm._project_hash(str(project)))
    assert "render.png" in _git("ls-files", index=index).split()
    base = get_hermes_home() / "checkpoints"
    store_before = cm._dir_size_bytes(cm._store_path(base))
    current_render = render.read_bytes()

    result = compact_checkpoints(base)

    assert result["errors"] == 0, result
    assert (result["projects"], result["rewritten"], result["trees_changed"]) == (1, 1, 3)
    after = mgr.list_checkpoints(str(project))
    assert [(r["reason"], r["timestamp"]) for r in after] == [(r["reason"], r["timestamp"]) for r in before]
    for i, row in enumerate(reversed(after)):
        assert _tree(row["hash"]) == ["main.py"]
        assert _git("show", f"{row['hash']}:main.py") == f"v = {i}\n"
    for blob in image_blobs:
        assert subprocess.run(["git", f"--git-dir={cm._store_path()}", "cat-file", "-e", blob],
                              capture_output=True, check=False).returncode != 0
    assert cm._dir_size_bytes(cm._store_path(base)) < store_before - 5_000_000
    assert "render.png" not in _git("ls-files", index=index).split()

    restored = mgr.restore(str(project), after[-1]["hash"])
    assert restored["success"], restored
    assert (project / "main.py").read_text(encoding="utf-8") == "v = 0\n"
    assert render.read_bytes() == current_render
    assert compact_checkpoints(base)["rewritten"] == 0


def test_compaction_continues_past_a_project_whose_index_is_locked(tmp_path, monkeypatch):
    base = get_hermes_home() / "checkpoints"
    projects = [tmp_path / name for name in ("one", "two", "three")]
    mgr = cm.CheckpointManager(enabled=True)
    with monkeypatch.context() as old_build:
        old_build.setattr(cm, "DEFAULT_EXCLUDES", OLD_BUILD_EXCLUDES)
        for project in projects:
            project.mkdir()
            (project / "main.py").write_text("x = 1\n", encoding="utf-8")
            (project / "shot.png").write_bytes(os.urandom(100_000))
            assert mgr.ensure_checkpoint(str(project), "old build")
    first = min(projects, key=lambda project: cm._project_hash(str(project)))  # refs compact in hash order
    lock = cm._index_path(cm._store_path(), cm._project_hash(str(first))).with_suffix(".lock")
    lock.write_bytes(b"held")

    result = compact_checkpoints(base)

    assert (result["projects"], result["errors"]) == (3, 1)
    assert all(_tree(_hashes(mgr, project)[0]) == ["main.py"] for project in projects)
    assert lock.exists()  # held by a writer for all compaction can tell: not removed

    os.utime(lock, (1, 1))  # abandoned long ago, and no Git process is running
    monkeypatch.setattr("hermes_cli.gitlock._git_proc_running", lambda: False)
    assert compact_checkpoints(base)["errors"] == 0
    assert not lock.exists()
    index = cm._index_path(cm._store_path(), cm._project_hash(str(first)))
    assert _git("ls-files", index=index).split() == ["main.py"]
