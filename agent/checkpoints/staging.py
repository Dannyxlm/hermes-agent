"""Stage a work tree without the files Git cannot read: named gaps, never a lost checkpoint.

``git add`` aborts the whole snapshot over one file it cannot open, or one that disappears between
its own listing and the open. Such a path is left out instead:

- gone from disk: a deletion like any other, nothing to record;
- still there: a *gap*. The index keeps whatever copy the previous checkpoint held, so the file is
  never recorded as deleted, and the checkpoint names the gap in ``UNREADABLE_TRAILER``. A rollback
  leaves a gap's path alone, in either direction: writing the older copy back, or deleting a file the
  checkpoint merely could not see, would destroy content no checkpoint holds.

Every other Git failure (store, disk, lock, timeout) still fails the snapshot.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional

from agent.checkpoints.pruning import write_literal_pathspec_file
from agent.checkpoints.scope import is_unreadable, unstageable_paths

logger = logging.getLogger(__name__)

UNREADABLE_TRAILER = "Hermes-Uncaptured-Unreadable: "
_CLOSED_DIR_RE = re.compile(r"could not open directory '(.+?)/?': (?:Permission denied|Operation not permitted)")


def _parents(rel: str) -> list[str]:
    return [str(parent) for parent in PurePosixPath(rel).parents][:-1]


def _outermost(paths: Iterable[str]) -> list[str]:
    """``paths`` without those inside another of them."""
    found = set(paths)
    return sorted(path for path in found if found.isdisjoint(_parents(path)))


def list_work_tree(
    run_git: Callable, store: Path, working_dir: str, index_file: Path, exclude_args: list[str],
) -> Optional[tuple[list[str], list[str]]]:
    """``(paths a snapshot would stage, the files and directories among them Git cannot read)``."""
    ok, out, err = run_git(
        ["ls-files", "--cached", "--others", "--exclude-standard", "-z", *exclude_args],
        store, working_dir, index_file=index_file,
    )
    if not ok:
        return None
    root = Path(working_dir)
    paths = [path for path in out.split("\0") if path]
    closed = [path for path in _CLOSED_DIR_RE.findall(err) if path != "."]
    return paths, _outermost(closed + [path for path in paths if is_unreadable(root / path)])


def stage_all(
    run_git: Callable, store: Path, working_dir: str, index_file: Path, *,
    add_args: list[str], exclude_args: list[str], excluded: list[str], store_paths: list[str],
    exceeds_cap: Callable[[Path], bool], timeout: float,
) -> tuple[bool, str, list[str]]:
    """``git add -A`` without ``excluded``, oversize files or anything unreadable: ``(ok, error, gaps)``."""
    root = Path(working_dir)
    listing = list_work_tree(run_git, store, working_dir, index_file, exclude_args)
    if listing is None:
        return False, "work tree listing failed", []
    paths, gaps = listing
    oversize = [path for path in paths if exceeds_cap(root / path)]
    gone: set[str] = set()
    deadline = time.monotonic() + timeout
    while True:
        left_out = excluded + oversize + gaps
        spec_file = write_literal_pathspec_file(left_out + store_paths, exclude=True) if left_out else None
        # git refuses command-line pathspecs beside --pathspec-from-file, so the store
        # self-exclusion rides in the same file.
        args = add_args if spec_file is None else [
            "add", "-A", f"--pathspec-from-file={spec_file}", "--pathspec-file-nul"]
        try:
            ok, _, err = run_git(args, store, working_dir, index_file=index_file,
                                 timeout=max(1.0, deadline - time.monotonic()), allowed_returncodes={1, 128})
        finally:
            if spec_file is not None:
                spec_file.unlink(missing_ok=True)
        if ok:
            break
        # Each retry needs a path not blamed in that way before and time left, so this ends. A path that is gone
        # needs no exclusion (it would keep a deleted file in the index), unless it came back.
        blamed = unstageable_paths(err) - set(gaps)
        absent = {path for path in blamed - gone if not os.path.lexists(root / path)}
        if not blamed or time.monotonic() > deadline:
            logger.error("Git command failed: git add in %s: %s", working_dir, err)
            return False, err, _outermost(gaps)
        gone |= absent
        gaps = gaps + sorted(blamed - absent)
    if gone:
        logger.info("Checkpoint of %s: %d file(s) vanished while being staged", working_dir, len(gone))
    return True, "", _outermost(gaps)


def _shown(paths: list[str]) -> str:
    more = f" (+{len(paths) - 3})" if len(paths) > 3 else ""
    return json.dumps(paths[:3], ensure_ascii=False) + more


def disclose(reason: str, gaps: list[str]) -> str:
    """Name the gaps in the reason every rollback surface renders, once."""
    suffix = f" [unreadable, not captured: {_shown(gaps)}]"
    return reason if not gaps or suffix in reason else " ".join(reason.splitlines()) + suffix


def warn_once(warned: set, working_dir: str, gaps: list[str]) -> None:
    key = (working_dir, tuple(gaps))
    if gaps and key not in warned:
        warned.add(key)
        logger.warning("Checkpoint of %s leaves out %d unreadable path(s): %s", working_dir, len(gaps), _shown(gaps))


def out_of_reach(tree_ls_z: str, gaps: Iterable[str]) -> set[str]:
    """``gaps`` a restore of this tree would touch: those that are, hold or lie below an entry of it,
    plus any entry now replaced by a directory with a gap inside (writing it takes that directory)."""
    entries = {record.split("\t", 1)[1] for record in tree_ls_z.split("\0") if "\t" in record}
    entry_dirs = {parent for entry in entries for parent in _parents(entry)}
    found = {path for path in gaps
             if path in entries or path in entry_dirs or not entries.isdisjoint(_parents(path))}
    return found | {parent for path in found for parent in _parents(path) if parent in entries}


def without(paths: Optional[list[str]], left_out: Iterable[str]) -> Optional[list[str]]:
    """``paths`` that neither are nor lie below one of ``left_out``; ``None`` (no selection) stays ``None``."""
    out = set(left_out)
    return None if paths is None else [path for path in paths if path not in out and out.isdisjoint(_parents(path))]


def late_gaps(tree_ls_z: str, gaps: list[str], restore_paths: Optional[list[str]]) -> list[str]:
    """What a restore must also leave alone, given the ``gaps`` of the pre-rollback snapshot: checkpoint
    entries, and later files (``restore_paths`` of a safe restore) it would delete."""
    planned = set(restore_paths or ()).difference(without(restore_paths, gaps) or ())
    return sorted(planned | out_of_reach(tree_ls_z, gaps))


def checkout_from_file(
    run_git: Callable, store: Path, working_dir: str, index_file: Path, commit_hash: str,
    pathspecs: list[str], *, timeout: float, literal: bool = False,
) -> tuple[bool, str]:
    """``git checkout`` of ``pathspecs``, however many, off the command line: ``(ok, error)``."""
    with tempfile.TemporaryDirectory(prefix="restore-select-", dir=store) as scratch:
        spec_file = Path(scratch) / "pathspec"
        spec_file.write_bytes(b"".join(os.fsencode(spec) + b"\0" for spec in pathspecs))
        ok, _, err = run_git(
            ["checkout", commit_hash, f"--pathspec-from-file={spec_file}", "--pathspec-file-nul"],
            store, working_dir, timeout=timeout, index_file=index_file,
            extra_env={"GIT_LITERAL_PATHSPECS": "1"} if literal else None)
    return ok, err


def restored_reason(
    run_git: Callable, store: Path, working_dir: str, commit_hash: str, restore_paths: Optional[list[str]],
) -> str:
    if restore_paths == []:
        return "nothing to restore among captured files"
    ok, reason, _ = run_git(["log", "--format=%s", "-1", commit_hash], store, working_dir)
    return reason if ok else "unknown"


def restore_gaps(
    run_git: Callable, store: Path, working_dir: str, tree_ls_z: str, recorded: list[str], exclude_args: list[str],
) -> list[str]:
    """Paths a rollback must leave alone: ``recorded`` in the checkpoint, plus every entry of its tree
    whose path is, holds or lies below something unreadable now (no snapshot can save that first)."""
    root = Path(working_dir)
    entries = {record.split("\t", 1)[1] for record in tree_ls_z.split("\0") if "\t" in record}
    # A fresh index: a corrupt project index must not block an otherwise valid restore.
    with tempfile.TemporaryDirectory(prefix="restore-gaps-", dir=store) as scratch:
        listing = list_work_tree(run_git, store, working_dir, Path(scratch) / "index", exclude_args)
    if listing is None:
        raise OSError("Could not inspect unreadable files")
    now = _outermost([*listing[1], *(entry for entry in entries if is_unreadable(root / entry))])
    return sorted({*recorded, *out_of_reach(tree_ls_z, [*recorded, *now])})
