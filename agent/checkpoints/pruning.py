"""Checked history rewrites shared by snapshot limits and store maintenance."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from time import monotonic
from typing import Callable, Optional

from agent.checkpoints.scope import (
    _summarize_witnesses,
    configured_str_list,
    count_dir_files,
    count_dir_files_with_witnesses,
    is_unreadable,
    unstageable_paths,
)

logger = logging.getLogger(__name__)


class PruneError(RuntimeError):
    """Pruning stopped without permission to discard another snapshot."""


GC_PENDING_NAME = ".gc-pending"
SEEDS_DIRNAME = "seeds"
SEED_CHUNK_SIZE = 200
DEFAULT_BACKGROUND_SEED_THRESHOLD_BYTES = 50 * 1024 * 1024
DEFAULT_BACKGROUND_SEED_THRESHOLD_FILES = 1000
# Repacking a multi-GiB store can take minutes. The snapshot command timeout
# is for turn-path Git calls, not for periodic/manual maintenance.
_GC_TIMEOUT_SECONDS = 15 * 60


@dataclass(frozen=True)
class GitResult:
    """Structured Git subprocess outcome preserving exit-code distinctions."""

    returncode: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def is_diff(self) -> bool:
        return self.returncode == 1

    @property
    def is_fatal(self) -> bool:
        return self.returncode not in (0, 1)


def seed_marker_path(store: Path, dir_hash: str) -> Path:
    """Persistent seed-in-progress marker stored separately from published refs."""
    return store / SEEDS_DIRNAME / f"{dir_hash}.json"


def seed_in_progress(store: Path, dir_hash: str) -> bool:
    """Whether an initial or resumed seed is currently in progress for ``dir_hash``."""
    return seed_marker_path(store, dir_hash).is_file()


def read_seed_marker(store: Path, dir_hash: str) -> Optional[dict]:
    """Read the persisted seed-in-progress state, or None if absent/unreadable."""
    path = seed_marker_path(store, dir_hash)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_seed_marker(store: Path, dir_hash: str, state: dict) -> None:
    """Atomically persist the seed-in-progress marker."""
    path = seed_marker_path(store, dir_hash)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def clear_seed_marker(store: Path, dir_hash: str) -> None:
    """Remove the seed-in-progress marker after the first complete ref is published."""
    try:
        seed_marker_path(store, dir_hash).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Could not clear checkpoint seed marker for %s: %s", dir_hash, exc)


def discard_seed_indexes(store: Path) -> None:
    """Drop the index of every unfinished seed, so its next attempt stages from the start.

    No ref reaches what such an index has staged: a prune deletes those objects, while ``git add``
    trusts the entries' stat data and never writes them again.
    """
    for marker in (store / SEEDS_DIRNAME).glob("*.json"):
        (store / "indexes" / marker.stem).unlink(missing_ok=True)


def discard_damaged_seed_index(run_git_result: Callable, store: Path, working_dir: str, index_file: Path) -> bool:
    """Drop an unfinished seed's index that names objects the store no longer has; whether it did."""
    result = run_git_result(["write-tree"], store, working_dir, index_file=index_file, allowed_returncodes={128})
    if "invalid object " not in result.stderr:
        return False
    logger.warning("Checkpoint seed of %s restarts: its staged files are gone from the store", working_dir)
    index_file.unlink(missing_ok=True)
    return True


def load_checkpoint_config() -> dict:
    """Return the active profile's ``checkpoints:`` config section, or ``{}``."""
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        if isinstance(cfg, dict):
            section = cfg.get("checkpoints")
            if isinstance(section, dict):
                return section
    except Exception:  # health: allow BLE001 -- config load failure must never break checkpoints
        logger.debug("Could not read checkpoints config section", exc_info=True)
    return {}


def configured_int(cfg: dict, key: str, default: int = 0) -> int:
    """Read a non-negative integer from ``cfg[key]``, falling back to ``default``."""
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default


def _is_excluded_rel(rel_posix: str, exclude_rel_paths: tuple[str, ...]) -> bool:
    return any(rel_posix == p or rel_posix.startswith(p + "/") for p in exclude_rel_paths)


def measure_non_excluded_bytes(
    root: Path,
    excludes: list[str],
    *,
    limit_bytes: int = 0,
    max_file_size_bytes: int = 0,
    exclude_rel_paths: tuple[str, ...] = (),
) -> int:
    """Measure total bytes of non-excluded regular files under ``root``.

    Prunes ``excludes`` (same rules as ``_dir_file_count``) and ``exclude_rel_paths``
    (e.g. an embedded checkpoint store), never follows symlinks, skips individual
    files larger than ``max_file_size_bytes`` (which are never staged), and stops
    early as soon as ``limit_bytes > 0`` is exceeded.
    """
    if not root.is_dir():
        return 0
    dir_patterns = tuple(p[:-1] for p in excludes if p.endswith("/"))
    file_patterns = tuple(p for p in excludes if not p.endswith("/"))
    dir_and_file = dir_patterns + file_patterns
    total = 0
    try:
        for current_dir, dir_names, file_names in os.walk(root, followlinks=False):
            cur = Path(current_dir)
            rel_dir = cur.relative_to(root).as_posix()
            rel_prefix = "" if rel_dir == "." else rel_dir + "/"
            kept_dirs = []
            for name in dir_names:
                rel = rel_prefix + name
                if _is_excluded_rel(rel, exclude_rel_paths):
                    continue
                candidate = cur / name
                if candidate.is_symlink() or any(fnmatch.fnmatchcase(name, p) for p in dir_and_file):
                    continue
                kept_dirs.append(name)
            dir_names[:] = kept_dirs

            for name in file_names:
                rel = rel_prefix + name
                if _is_excluded_rel(rel, exclude_rel_paths):
                    continue
                if any(fnmatch.fnmatchcase(name, p) for p in file_patterns):
                    continue
                try:
                    st = os.lstat(cur / name)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                size = st.st_size
                if max_file_size_bytes > 0 and size > max_file_size_bytes:
                    continue
                total += size
                if limit_bytes > 0 and total > limit_bytes:
                    return total
    except OSError as exc:
        logger.debug("Could not measure non-excluded bytes for %s: %s", root, exc)
    return total


def write_literal_pathspec_file(paths: list[str], *, exclude: bool = False) -> Path:
    """Write NUL-delimited literal pathspecs suitable for ``git add --pathspec-from-file``."""
    fd, raw_path = tempfile.mkstemp(prefix="hermes-checkpoint-", suffix=".pathspec")
    path = Path(raw_path)
    prefix = ":(exclude,top,literal)" if exclude else ":(top,literal)"
    try:
        with os.fdopen(fd, "wb") as handle:
            for rel in paths:
                handle.write(os.fsencode(f"{prefix}{rel}"))
                handle.write(b"\0")
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not clean up pathspec file %s", path)
        raise
    return path


def _filter_seed_candidates(
    raw_stdout: str,
    abs_workdir: Path,
    *,
    excluded_unborn: list[str],
    max_file_size_bytes: int,
    check_readable: bool = True,
) -> list[str]:
    unborn_set = set(excluded_unborn)
    candidates: list[str] = []
    for rel in raw_stdout.split("\x00"):
        if not rel:
            continue
        stripped = rel.rstrip("/")
        if stripped in unborn_set or any(stripped.startswith(u + "/") for u in unborn_set):
            continue
        if check_readable and is_unreadable(abs_workdir / rel):
            continue
        if max_file_size_bytes > 0 and not rel.endswith("/"):
            try:
                p = abs_workdir / rel
                if not p.is_symlink() and p.stat().st_size > max_file_size_bytes:
                    continue
            except OSError as exc:
                logger.debug("Could not stat seed candidate %s: %s", rel, exc)
        candidates.append(stripped if rel.endswith("/") else rel)
    return candidates


def list_untracked_seed_candidates(
    run_git_result: Callable,
    store: Path,
    working_dir: str,
    index_file: Path,
    *,
    exclude_store_args: list[str],
    excluded_unborn: list[str],
    max_file_size_bytes: int,
    check_readable: bool = True,
) -> Optional[list[str]]:
    """Return untracked non-excluded paths remaining to be staged into ``index_file``."""
    res = run_git_result(
        ["ls-files", "--others", "--exclude-standard", "-z", *exclude_store_args],
        store,
        working_dir,
        index_file=index_file,
    )
    if not res.ok:
        return None
    return _filter_seed_candidates(
        res.stdout,
        Path(working_dir).resolve(),
        excluded_unborn=excluded_unborn,
        max_file_size_bytes=max_file_size_bytes,
        check_readable=check_readable,
    )


def stage_seed_chunk(
    run_git_result: Callable,
    store: Path,
    working_dir: str,
    index_file: Path,
    paths: list[str],
    *,
    timeout: float,
) -> GitResult:
    """Stage one chunk of literal paths into ``index_file``."""
    spec_file = write_literal_pathspec_file(paths, exclude=False)
    try:
        return run_git_result(
            ["add", f"--pathspec-from-file={spec_file}", "--pathspec-file-nul"],
            store,
            working_dir,
            timeout=timeout,
            index_file=index_file,
            allowed_returncodes={1, 128},  # the caller drops unstageable paths, or logs
        )
    finally:
        try:
            spec_file.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove temp seed pathspec %s", spec_file)


def validate_seed_complete(
    run_git_result: Callable,
    store: Path,
    working_dir: str,
    index_file: Path,
    *,
    exclude_store_args: list[str],
    excluded_unborn: list[str],
    max_file_size_bytes: int,
) -> tuple[bool, list[str], str]:
    """Verify no stageable untracked files remain before committing the first ref."""
    remaining = list_untracked_seed_candidates(
        run_git_result,
        store,
        working_dir,
        index_file,
        exclude_store_args=exclude_store_args,
        excluded_unborn=excluded_unborn,
        max_file_size_bytes=max_file_size_bytes,
    )
    if remaining is None:
        return False, [], "could not verify seed completeness"
    if remaining:
        return False, remaining, f"seed incomplete: {len(remaining)} untracked path(s) remain"
    return True, [], ""


def _stageable(paths: list[str], working_dir: str) -> list[str]:
    root = Path(working_dir)
    return [path for path in paths if os.path.lexists(root / path) and not is_unreadable(root / path)]


def commit_tree(run_git: Callable, store: Path, cwd: str, args: list[str], message: str, **kwargs):
    """``git commit-tree`` reading ``message`` from a file: a list of uncaptured paths in it can
    outgrow the kernel's limit for one argument."""
    with tempfile.TemporaryDirectory(prefix="commit-message-", dir=store) as scratch:
        message_file = Path(scratch) / "message"
        message_file.write_bytes(message.rstrip("\n").encode("utf-8", "surrogateescape") + b"\n")
        return run_git(["commit-tree", *args, "--no-gpg-sign", "-F", str(message_file)], store, cwd, **kwargs)


def seed_next_chunk(
    run_git_result: Callable,
    store: Path,
    working_dir: str,
    index_file: Path,
    dir_hash: str,
    *,
    reason: str,
    exclude_store_args: list[str],
    excluded_unborn: list[str],
    max_file_size_bytes: int,
    timeout: float,
    dropped: set[str],
    chunk_size: int = SEED_CHUNK_SIZE,
) -> tuple[str, str]:
    """Stage at most one chunk of untracked files, persisting seed-in-progress state.

    ``dropped`` collects the paths that could not be staged. The caller hands the same set to every
    call of one seed, so each is tried once and the seed ends; the full staging afterwards records
    them as gaps, or captures those that came back.

    Returns ``("more", "")`` when a chunk was staged and more may remain,
    ``("complete", "")`` when no untracked candidates remain, or ``("error", msg)``.
    """
    import time

    now = time.time()
    prev = read_seed_marker(store, dir_hash) or {}
    staged_batches = int(prev.get("staged_batches", 0) or 0)
    state = {
        "workdir": working_dir,
        "started_at": prev.get("started_at", now),
        "updated_at": now,
        "staged_batches": staged_batches,
        "reason": reason,
        "pid": os.getpid(),
    }
    write_seed_marker(store, dir_hash, state)
    candidates = list_untracked_seed_candidates(
        run_git_result,
        store,
        working_dir,
        index_file,
        exclude_store_args=exclude_store_args,
        excluded_unborn=excluded_unborn,
        max_file_size_bytes=max_file_size_bytes,
        check_readable=False,  # below, for this chunk only: every candidate on every chunk is quadratic
    )
    if candidates is None:
        return "error", "could not enumerate untracked files for seed"
    root = Path(working_dir)
    chunk: list[str] = []
    waiting = (path for path in candidates if path not in dropped)
    for path in waiting:
        if is_unreadable(root / path):
            dropped.add(path)
            continue
        chunk.append(path)
        if len(chunk) >= max(1, chunk_size):
            break
    if not chunk:
        return "complete", ""
    staged = _stageable(chunk, working_dir)
    while staged:
        res = stage_seed_chunk(run_git_result, store, working_dir, index_file, staged, timeout=timeout)
        if res.ok:
            break
        # Files can vanish, or turn unreadable, after the listing: drop those and only those.
        left = [path for path in _stageable(staged, working_dir) if path not in unstageable_paths(res.stderr)]
        if res.timed_out or left == staged:
            logger.error("Git command failed: git add in %s: %s", working_dir, res.stderr)
            return "error", res.stderr or "seed chunk staging failed"
        staged = left
    if len(staged) < len(chunk):
        dropped.update(set(chunk).difference(staged))
        logger.info("Checkpoint seed of %s: %d file(s) vanished or turned unreadable while being staged",
                    working_dir, len(chunk) - len(staged))
    state["staged_batches"] = staged_batches + 1
    state["updated_at"] = time.time()
    write_seed_marker(store, dir_hash, state)
    return ("more" if next(waiting, None) is not None else "complete"), ""



def dir_size_bytes(path: Path) -> int:
    """Best-effort recursive size in bytes. Returns 0 on error."""
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                continue
    except OSError as exc:
        logger.debug("Could not measure directory size for %s: %s", path, exc)
    return total


def format_checkpoint_list(checkpoints: list[dict], directory: str) -> str:
    """Format checkpoint list for display to user."""
    if not checkpoints:
        return f"No checkpoints found for {directory}"

    lines = [f"📸 Checkpoints for {directory}:\n"]
    for i, cp in enumerate(checkpoints, 1):
        ts = cp["timestamp"]
        if "T" in ts:
            ts = ts.split("T")[1].split("+")[0].split("-")[0][:5]
            date = cp["timestamp"].split("T")[0]
            ts = f"{date} {ts}"

        files = cp.get("files_changed", 0)
        ins = cp.get("insertions", 0)
        dele = cp.get("deletions", 0)
        stat_text = f"  ({files} file{'s' if files != 1 else ''}, +{ins}/-{dele})" if files else ""

        workdir = cp.get("workdir", "")
        if workdir and directory == "all directories":
            workdir_short = Path(workdir).name or workdir
            lines.append(f"  {i}. {cp['short_hash']}  {ts}  [{workdir_short}]  {cp['reason']}{stat_text}")
        else:
            lines.append(f"  {i}. {cp['short_hash']}  {ts}  {cp['reason']}{stat_text}")

    lines.append("\n  /rollback <N>             restore to checkpoint N")
    lines.append("  /rollback diff <N>        preview changes since checkpoint N")
    lines.append("  /rollback <N> <file>      restore a single file from checkpoint N")
    return "\n".join(lines)


_LEDGERS_DIRNAME = "ledgers"
_LEDGER_MAX_ENTRIES = 2000
_STORE_DIRNAME = "store"
_LEGACY_PREFIX = "legacy-"
_PRUNE_MARKER_NAME = ".last_prune"


def ledger_path(store: Path, dir_hash: str) -> Path:
    return store / _LEDGERS_DIRNAME / f"{dir_hash}.json"


def hash_file(path: Path) -> Optional[str]:
    """Streaming sha256 of a file's bytes. None if unreadable/missing."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def load_ledger(store: Path, dir_hash: str) -> dict[str, dict]:
    """Load the agent-write ledger: {relpath: {"sha256": ..., "ts": ...}}."""
    try:
        raw = ledger_path(store, dir_hash).read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ledger(store: Path, dir_hash: str, ledger: dict[str, dict]) -> None:
    """Persist the agent-write ledger, capped to the newest entries."""
    try:
        if len(ledger) > _LEDGER_MAX_ENTRIES:
            newest = sorted(
                ledger.items(),
                key=lambda kv: kv[1].get("ts", 0) if isinstance(kv[1], dict) else 0,
                reverse=True,
            )[:_LEDGER_MAX_ENTRIES]
            ledger = dict(newest)
        path = ledger_path(store, dir_hash)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ledger), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("Failed to save agent-write ledger for %s", dir_hash, exc_info=True)


def migrate_legacy_store(base: Path) -> Optional[Path]:
    """Move pre-v2 per-project shadow repos into a ``legacy-<ts>/`` dir."""
    if not base.exists():
        return None
    legacy_root: Optional[Path] = None
    reserved = {_STORE_DIRNAME, _PRUNE_MARKER_NAME}
    for child in list(base.iterdir()):
        name = child.name
        if name in reserved or name.startswith(_LEGACY_PREFIX):
            continue
        if legacy_root is None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            legacy_root = base / f"{_LEGACY_PREFIX}{stamp}"
            try:
                legacy_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("Could not create legacy archive dir: %s", exc)
                return None
        dest = legacy_root / name
        try:
            shutil.move(str(child), str(dest))
        except OSError as exc:
            logger.warning("Could not archive legacy checkpoint %s: %s", child, exc)
    if legacy_root is not None:
        logger.info(
            "Migrated pre-v2 checkpoint repos to %s. "
            "Clear with `hermes checkpoints clear-legacy` when safe.",
            legacy_root,
        )
    return legacy_root


def pre_v2_shadow_repos(base: Path) -> list[dict]:
    """Return pre-v2 per-project shadow repos still directly under ``base``."""
    out: list[dict] = []
    if not base.exists():
        return out
    for child in base.iterdir():
        if not child.is_dir():
            continue
        if child.name == _STORE_DIRNAME or child.name.startswith(_LEGACY_PREFIX):
            continue
        if not (child / "HEAD").exists():
            continue
        workdir: Optional[str] = None
        marker_unreadable = False
        wd_marker = child / "HERMES_WORKDIR"
        if wd_marker.exists():
            try:
                workdir = wd_marker.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeDecodeError):
                workdir = None
                marker_unreadable = True
        out.append({
            "path": child,
            "workdir": workdir,
            "exists": bool(workdir) and Path(workdir).exists(),
            "marker_unreadable": marker_unreadable,
        })
    return out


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
        discard_seed_indexes(self.store)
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

    def _rewrite(self, ref: str, original: list[str], keep: list[str], trees: Optional[dict[str, str]] = None) -> None:
        parent = None
        for sha in keep:
            metadata = self._git(["log", "-1", "--format=%T%x00%aI%x00%cI%x00%B", sha])  # whole body: keeps the take-time line
            fields = metadata.split("\x00", 3)
            if len(fields) != 4:
                raise PruneError(f"invalid checkpoint metadata: {sha}")
            tree, author_date, committer_date, message = fields
            tree = (trees or {}).get(tree, tree)
            args = [tree] if parent is None else [tree, "-p", parent]
            ok, parent, error = commit_tree(
                self.run_git, self.store, self.cwd, args, message,
                extra_env={"GIT_AUTHOR_DATE": author_date, "GIT_COMMITTER_DATE": committer_date})
            if not ok:
                raise PruneError(f"checkpoint commit-tree failed: {error}")
            if not parent:
                raise PruneError("commit-tree returned no checkpoint identity")
        if parent is None:
            raise PruneError("cannot remove a project's last snapshot")
        # Never overwrite a snapshot published since we read this history.
        self._git(["update-ref", ref, parent, original[-1]])
        self._mark_gc_pending()

    def rewrite_trees(self, ref: str, retree: Callable[[str], str]) -> int:
        """Rebuild every snapshot of ``ref`` on ``retree(tree)``, keeping count, order, dates and messages.

        Returns how many distinct snapshot trees changed; with none the ref is left as it was.
        """
        commits = self._commits(ref)
        trees = {tree: retree(tree) for tree in self._git(["log", "--format=%T", ref]).split()}
        changed = {old: new for old, new in trees.items() if old != new}
        if changed:
            self._rewrite(ref, commits, commits, changed)
        return len(changed)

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
