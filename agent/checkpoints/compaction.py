"""Bring retained checkpoints in line with the current excludes and reclaim what they no longer need.

When a release widens ``DEFAULT_EXCLUDES`` (images, audio), new snapshots stop capturing those
paths at once, but every snapshot taken before keeps pinning their blobs until it ages out of
``max_snapshots``/``retention_days``; a project nobody touches again pins them indefinitely, and
the size cap cannot help while each project's latest snapshot alone is over it.

``compact_checkpoints`` rebuilds every project's history on trees with the now-excluded paths
dropped (same number of restore points, same order, reasons and take times; new hashes), removes
the same paths from each project's index, and runs the same ``git gc --prune=now`` maintenance
uses. It reads and writes only the store: index-only Git commands, never a working tree. Rolling
back to a compacted checkpoint restores everything it restored before except the dropped paths,
which a rollback leaves on disk as they are.
"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from time import monotonic
from typing import Optional

from agent.checkpoints.manager import (
    _REFS_PREFIX, _dir_size_bytes, _index_path, _resolve_checkpoint_base, _run_git, _store_has_head,
    _store_path, _unstage_excluded, _write_default_excludes,
)
from agent.checkpoints.pruning import _GC_TIMEOUT_SECONDS, Pruner, PruneError, store_lock
from hermes_cli.gitlock import clear_stale_index_lock

logger = logging.getLogger(__name__)


def compact_checkpoints(checkpoint_base: Optional[Path] = None) -> dict[str, int]:
    """Drop now-excluded paths from every retained checkpoint, then reclaim their objects.

    Returns ``{"projects", "rewritten", "trees_changed", "errors", "bytes_freed"}``. Never raises.
    """
    base = checkpoint_base or _resolve_checkpoint_base()
    result = {"projects": 0, "rewritten": 0, "trees_changed": 0, "errors": 0, "bytes_freed": 0}
    store = _store_path(base)
    if not _store_has_head(store):
        return result
    size_before = _dir_size_bytes(base)
    try:
        with store_lock(base):
            _compact(store, str(base), result)
    except (PruneError, OSError) as exc:
        result["errors"] += 1
        logger.warning("Checkpoint compaction stopped: %s", exc)
    result["bytes_freed"] = max(0, size_before - _dir_size_bytes(base))
    return result


def _compact(store: Path, cwd: str, result: dict[str, int]) -> None:
    # A store untouched since the upgrade still carries the old exclude list.
    _write_default_excludes(store)
    pruner = Pruner(_run_git, store, cwd, _dir_size_bytes, _REFS_PREFIX)
    ok, refs, err = _run_git(["for-each-ref", "--format=%(refname)", _REFS_PREFIX], store, cwd)
    if not ok:
        raise PruneError(f"could not list checkpoint projects: {err}")
    with tempfile.TemporaryDirectory(prefix="compact-", dir=store) as scratch:
        scratch_index = Path(scratch) / "index"
        for ref in refs.split():
            result["projects"] += 1
            try:
                _compact_project(pruner, store, cwd, scratch_index, ref, result)
            except (PruneError, OSError) as exc:
                # One broken project (a held index lock, unreadable history) must not keep every
                # project after it pinning its blobs on every run.
                result["errors"] += 1
                logger.warning("Checkpoint compaction skipped %s: %s", ref, exc)
    if result["rewritten"] or pruner.gc_pending():
        pruner.reclaim(monotonic() + _GC_TIMEOUT_SECONDS)


def _compact_project(pruner: Pruner, store: Path, cwd: str, scratch_index: Path, ref: str,
                     result: dict[str, int]) -> None:
    changed = pruner.rewrite_trees(ref, lambda tree: _filtered_tree(store, cwd, scratch_index, tree))
    if changed:
        result["rewritten"] += 1
        result["trees_changed"] += changed
    index = _index_path(store, ref.rsplit("/", 1)[-1])
    if not index.exists():
        return
    # The next take would drop them too, but a diff or safe restore stages on this index first.
    clear_stale_index_lock(index)
    if _unstage_excluded(store, cwd, index) is None:
        raise PruneError(f"could not drop excluded paths from {index.name}'s index")


def _filtered_tree(store: Path, cwd: str, index: Path, tree: str) -> str:
    """``tree`` without the paths the store's excludes now cover (the same tree when none)."""
    ok, _, err = _run_git(["read-tree", tree], store, cwd, index_file=index)
    if not ok or _unstage_excluded(store, cwd, index) is None:
        raise PruneError(f"could not filter checkpoint tree {tree[:12]}: {err}")
    ok, filtered, err = _run_git(["write-tree"], store, cwd, index_file=index)
    if not ok or not filtered:
        raise PruneError(f"could not write filtered checkpoint tree: {err}")
    return filtered
