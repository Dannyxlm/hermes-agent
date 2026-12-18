"""`hermes checkpoints compact` reclaims what an older build captured and the current excludes drop."""
from __future__ import annotations

import argparse

import agent.checkpoints.manager as cm
from agent.checkpoints import assets
from hermes_cli.checkpoints import cmd_compact


def test_compact_rewrites_a_project_that_captured_an_image(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("x = 1\n", encoding="utf-8")
    (project / "shot.png").write_bytes(b"\x89PNG" * 1000)
    with monkeypatch.context() as old_build:
        old_build.setattr(cm, "DEFAULT_EXCLUDES", [p for p in cm.DEFAULT_EXCLUDES if p not in assets.EXCLUDE_GLOBS])
        assert cm.CheckpointManager(enabled=True).ensure_checkpoint(str(project), "old build")

    assert cmd_compact(argparse.Namespace(force=True)) == 0
    out = capsys.readouterr().out
    assert "Rewritten:       1" in out
    assert "Errors:          0" in out
    assert (project / "shot.png").read_bytes() == b"\x89PNG" * 1000


def test_compact_without_projects_is_a_no_op(capsys):
    assert cmd_compact(argparse.Namespace(force=False)) == 0
    assert "Nothing to compact" in capsys.readouterr().out
