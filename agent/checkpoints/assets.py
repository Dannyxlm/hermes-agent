"""Binary assets checkpoints never capture: raster images, audio, video and archives.

One extension list feeds both sides of the rule, so they cannot drift apart:

- the write side: case-insensitive ``info/exclude`` globs (``*.[pP][nN][gG]``) that keep new
  snapshots, the initial seed and the pre-snapshot file and byte counters from capturing them. Git
  reads ``info/exclude`` case-sensitively on Linux, so a plain ``*.png`` would still capture a
  camera's ``IMG_0001.PNG``. Bracket classes mean the same thing to Git and to ``fnmatch``.
- the read side: ``icase`` pathspec excludes applied whenever a checkpoint is compared with, or
  restored over, the working tree. A checkpoint taken before an extension joined the list still
  holds those files, and the pre-rollback snapshot cannot hold the current copy, so writing one
  back would destroy the only copy of the current version and a diff would report every one of
  them as deleted. A checkpoint entry whose path is now a directory holding assets is kept too
  (``dirs_holding_assets``): writing the entry back would make Git remove that directory.

SVG stays captured: it is small, editable text.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import PurePosixPath
from typing import Optional

ASSET_EXTENSIONS = (
    # Video
    "mp4", "mov", "mkv", "webm",
    # Raster images
    "png", "jpg", "jpeg", "webp", "gif", "heic", "heif", "bmp", "tif", "tiff", "avif", "ico", "psd",
    # Audio
    "wav", "mp3", "m4a", "flac", "aac", "ogg", "opus", "aiff", "pcm",
    # Archives and disk images
    "zip", "tar", "tar.gz", "tgz", "7z", "rar", "iso",
)

_SUFFIXES = tuple(f".{ext}" for ext in ASSET_EXTENSIONS)


def _icase_glob(ext: str) -> str:
    return "*." + "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in ext)


# Like any ignore pattern these also cover a directory named ``*.png``; the pathspecs match that too.
EXCLUDE_GLOBS = tuple(_icase_glob(ext) for ext in ASSET_EXTENSIONS)
PATHSPEC_EXCLUDES = tuple(
    f":(exclude,top,glob,icase){pattern}"
    for ext in ASSET_EXTENSIONS
    for pattern in (f"**/*.{ext}", f"**/*.{ext}/**")
)


def is_asset(rel_path: str) -> bool:
    """Whether any component of the repository-relative ``rel_path`` has an asset extension."""
    return any(part.lower().endswith(_SUFFIXES) for part in PurePosixPath(rel_path).parts)


def _entries(tree_ls_z: str) -> list[str]:
    return [record.split("\t", 1)[1] for record in tree_ls_z.split("\0") if "\t" in record]


def _within(paths: list[str], rel: str) -> bool:
    return any(rel == path or rel.startswith(path + "/") for path in paths)


def _holds_asset(directory: str) -> bool:
    return any(is_asset(name) for _top, dirs, files in os.walk(directory) for name in (*dirs, *files))


def dirs_holding_assets(tree_ls_z: str, root: str) -> list[str]:
    """Checkpoint entries (files, symlinks) whose path is now a real directory with an asset inside.

    Writing such an entry back makes Git remove the whole directory, and the pre-rollback snapshot
    cannot hold the assets in it, so a restore keeps the directory as it is.
    """
    found = []
    for rel in _entries(tree_ls_z):
        try:
            is_dir = stat.S_ISDIR(os.lstat(os.path.join(root, rel)).st_mode)
        except OSError:  # Absent, or below a path that is no longer a directory.
            continue
        if is_dir and _holds_asset(os.path.join(root, rel)):
            found.append(rel)
    return found


def disclose(reason: str, asset_dirs: list[str]) -> str:
    """Name the directories a restore kept in the reason every rollback surface renders."""
    if not asset_dirs:
        return reason
    return f"{reason} [kept directories holding images or audio: {json.dumps(asset_dirs, ensure_ascii=False)}]"


def require_restorable(tree_ls_z: str, kept: list[str]) -> None:
    """Refuse a whole-tree checkout with nothing to write: Git would reject its pathspec outright.

    ``kept`` are paths the restore leaves as they are (``dirs_holding_assets``, uncaptured repos).
    """
    paths = _entries(tree_ls_z)
    if not paths:
        raise OSError("Nothing to restore: the checkpoint is empty")
    if all(is_asset(path) or _within(kept, path) for path in paths):
        what = "images, audio, video or archives" if all(map(is_asset, paths)) else \
            "images, audio, video, archives or paths rollback keeps as they are"
        raise OSError(f"Nothing to restore: the checkpoint holds only {what}")


def filter_selection(
    selected: Optional[list[str]], file_path: Optional[str], asset_dirs: list[str],
) -> Optional[list[str]]:
    """Drop assets (unless ``file_path`` names one) and ``asset_dirs`` from a named restore's selection."""
    if selected is None:
        return None
    named_asset = bool(file_path) and is_asset(file_path)
    kept = [path for path in selected if not _within(asset_dirs, path) and (named_asset or not is_asset(path))]
    if not kept:
        raise OSError("Nothing to restore: the selection holds only images, audio, video or archives "
                      "(or directories now holding them), which rollback leaves as they are; "
                      "name a single image or audio file to restore it")
    return kept
