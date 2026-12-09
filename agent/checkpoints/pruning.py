"""Checked history rewrites shared by snapshot limits and store maintenance."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from time import monotonic
from typing import Callable


class PruneError(RuntimeError):
    """Pruning stopped without permission to discard another snapshot."""


GC_PENDING_NAME = ".gc-pending"
# Repacking a multi-GiB store can take minutes. The snapshot command timeout
# is for turn-path Git calls, not for periodic/manual maintenance.
_GC_TIMEOUT_SECONDS = 15 * 60


def store_lock_path(base: Path) -> Path:
    base = base.resolve()
    return base.with_name(f".{base.name}.lock")


@contextmanager
def store_lock(base: Path):
    """Serialize whole operations, including GC and clear, across processes."""
    from hermes_cli.runtime_state import _lock

    base.parent.mkdir(parents=True, exist_ok=True)
    # Outside base so clear_all and legacy migration cannot replace its inode.
    fd = os.open(store_lock_path(base), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not _lock(fd, wait=False):
            raise PruneError(f"checkpoint store is busy: {base}")
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Pruner:
    run_git: Callable
    store: Path
    cwd: str
    dir_size: Callable[[Path], int]
    refs_prefix: str

    def _git(self, args: list[str], **kwargs) -> str:
        ok, output, error = self.run_git(args, self.store, self.cwd, **kwargs)
        if not ok:
            raise PruneError(f"checkpoint {args[0]} failed: {error}")
        return output

    def reclaim(self, deadline: float) -> None:
        """Run full Git GC within the maintenance pass's shared repack budget."""
        # Retention can already have removed the ref that triggered this run.
        # Preserve the retry even if there are no more refs to prune next time.
        self._mark_gc_pending()
        self._git(["reflog", "expire", "--expire=now", "--all"])
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PruneError("checkpoint repack budget exhausted; retry at the next prune")
        self._git(["gc", "--prune=now", "--quiet"], timeout=remaining)
        # Bare stores must remain usable when gc packs all refs.
        for name in ("refs/heads", "branches"):
            (self.store / name).mkdir(parents=True, exist_ok=True)
        try:
            (self.store / GC_PENDING_NAME).unlink()
        except OSError:
            pass

    def gc_pending(self) -> bool:
        return (self.store / GC_PENDING_NAME).exists()

    def _mark_gc_pending(self) -> None:
        try:
            (self.store / GC_PENDING_NAME).touch()
        except OSError:
            pass

    def _commits(self, ref: str) -> list[str]:
        commits = self._git(["rev-list", "--reverse", ref]).splitlines()
        if not commits:
            raise PruneError(f"checkpoint ref has no readable history: {ref}")
        return commits

    def _rewrite(self, ref: str, original: list[str], keep: list[str]) -> None:
        parent = None
        for sha in keep:
            metadata = self._git(["log", "-1", "--format=%T%x00%aI%x00%cI%x00%B", sha])  # whole body: keeps the take-time line
            fields = metadata.split("\x00", 3)
            if len(fields) != 4:
                raise PruneError(f"invalid checkpoint metadata: {sha}")
            tree, author_date, committer_date, message = fields
            args = ["commit-tree", tree, "--no-gpg-sign", "-m", message]
            if parent is not None:
                args += ["-p", parent]
            parent = self._git(args, extra_env={"GIT_AUTHOR_DATE": author_date, "GIT_COMMITTER_DATE": committer_date})
            if not parent:
                raise PruneError("commit-tree returned no checkpoint identity")
        if parent is None:
            raise PruneError("cannot remove a project's last snapshot")
        # Never overwrite a snapshot published since we read this history.
        self._git(["update-ref", ref, parent, original[-1]])
        self._mark_gc_pending()

    def trim(self, ref: str, keep_count: int) -> None:
        """Snapshot-count budget on the checkpoint-take path: rewrites the ref, defers the gc."""
        commits = self._commits(ref)
        keep_count = max(1, keep_count)
        if len(commits) > keep_count:
            self._rewrite(ref, commits, commits[-keep_count:])

    def mark_gc_if_over_size(self, cap_bytes: int) -> bool:
        """Schedule maintenance without judging what to drop on an uncompacted store."""
        if cap_bytes <= 0 or self.gc_pending() or self.dir_size(self.store) <= cap_bytes:
            return False
        self._mark_gc_pending()
        return True

    def _tip_disk_usage(self, trees: list[str]) -> int:
        # Starting from trees, not commits, excludes history. A single walk
        # deduplicates shared objects across projects at their current packed size.
        if not trees:
            return 0
        size = self._git(["rev-list", "--objects", "--disk-usage", "--stdin"], input_text="\n".join(trees) + "\n")
        try:
            return int(size)
        except ValueError as exc:
            raise PruneError("Git returned an unreadable checkpoint tip size") from exc

    def enforce_size(self, cap_bytes: int, *, reclaim_due: bool = False) -> bool:
        """Reclaim first, then trim toward a feasible size target within one repack budget."""
        if not reclaim_due and (cap_bytes <= 0 or self.dir_size(self.store) <= cap_bytes):
            return True
        started = monotonic()
        deadline = started + _GC_TIMEOUT_SECONDS
        self.reclaim(deadline)
        last_repack_seconds = monotonic() - started
        if cap_bytes <= 0 or self.dir_size(self.store) <= cap_bytes:
            return True
        tips = self._git(["for-each-ref", "--format=%(refname) %(tree)", self.refs_prefix]).splitlines()
        refs, trees = [], []
        for tip in tips:
            ref, _, tree = tip.partition(" ")
            if not tree:
                raise PruneError("checkpoint ref has no readable tip tree")
            refs.append(ref)
            trees.append(tree)
        if self._tip_disk_usage(trees) > cap_bytes:
            raise PruneError("latest checkpoint trees alone exceed the size target at current pack sizes; older history retained")
        # Remeasure after each drop to avoid discarding another project's
        # history needlessly. A slow pass must release the lock before trying again.
        for _ in range(20):
            changed = False
            for ref in refs:
                commits = self._commits(ref)
                if len(commits) <= 1:
                    continue
                if deadline - monotonic() <= last_repack_seconds:
                    raise PruneError("not enough time for another checkpoint repack; retry at the next prune")
                self._rewrite(ref, commits, commits[1:])
                repack_started = monotonic()
                self.reclaim(deadline)
                last_repack_seconds = monotonic() - repack_started
                changed = True
                if self.dir_size(self.store) <= cap_bytes:
                    return True
            if not changed:
                break
        return False
