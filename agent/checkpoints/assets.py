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
  them as deleted.

SVG stays captured: it is small, editable text.
"""
from __future__ import annotations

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


def restore_excludes(file_path: Optional[str]) -> list[str]:
    """Pathspec excludes for a checkout: none when the user named one asset file explicitly."""
    return [] if file_path and is_asset(file_path) else list(PATHSPEC_EXCLUDES)


def require_restorable(tree_ls_z: str, file_path: Optional[str]) -> None:
    """Refuse a whole-tree restore of a checkpoint that holds nothing but assets (or nothing at all,
    once compacted): Git would reject the checkout's pathspec outright.
    """
    paths = [record.split("\t", 1)[1] for record in tree_ls_z.split("\0") if "\t" in record]
    if not file_path and all(map(is_asset, paths)):
        raise OSError("Nothing to restore: the checkpoint holds only images, audio, video or archives, "
                      "which rollback leaves as they are")


def filter_selection(selected: Optional[list[str]], file_path: Optional[str]) -> Optional[list[str]]:
    """Drop assets from an inspected restore selection, by the rule :func:`restore_excludes` applies."""
    if selected is None or not restore_excludes(file_path):
        return selected
    kept = [path for path in selected if not is_asset(path)]
    if not kept:
        raise OSError("Restore selection contains only images, audio, video or archives, "
                      "which checkpoints do not restore; name one file to restore it")
    return kept
