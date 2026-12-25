"""Checkpoint scope guards and .gitignore-aware file counting."""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import logging
import os
import re
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tempfile
import threading
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

# Immutable release roots that must never be snapshotted or walked for checkpoints.
DEFAULT_SKIP_PATHS: tuple[str, ...] = (
    "/opt/cloudseed-immutable",
)

_DEFAULT_GIT_COUNT_TIMEOUT_SECONDS = 15.0
_GIT_READ_CHUNK_BYTES = 65536


# ``git add`` errors (LC_ALL=C) about one work-tree file; ``path`` is relative to the work tree.
_UNSTAGEABLE_RE = re.compile(
    r"""(?:unable to stat '|open\("|pathspec ':\(top,literal\))(?P<path>.+?)"""
    r"""(?:(?:'|"\)): (?:No such file or directory|Not a directory|Permission denied|Operation not permitted)$"""
    r"""|' did not match any files$)""",
    re.MULTILINE,
)

# Valid git commit hash pattern: 4–64 hex chars (short or full SHA-1/SHA-256).
_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


def normalize_path(path_value: str) -> Path:
    """Return a canonical absolute path for checkpoint operations."""
    return Path(path_value).expanduser().resolve()


def validate_commit_hash(commit_hash: str) -> Optional[str]:
    """Validate a commit hash to prevent git argument injection."""
    if not commit_hash or not commit_hash.strip():
        return "Empty commit hash"
    if commit_hash.startswith("-"):
        return f"Invalid commit hash (must not start with '-'): {commit_hash!r}"
    if not _COMMIT_HASH_RE.match(commit_hash):
        return f"Invalid commit hash (expected 4-64 hex characters): {commit_hash!r}"
    return None


def validate_file_path(file_path: str, working_dir: str) -> Optional[str]:
    """Validate a file path to prevent path traversal outside the working directory."""
    if not file_path or not file_path.strip():
        return "Empty file path"
    if os.path.isabs(file_path):
        return f"File path must be relative, got absolute path: {file_path!r}"
    abs_workdir = normalize_path(working_dir)
    resolved = (abs_workdir / file_path).resolve()
    try:
        resolved.relative_to(abs_workdir)
    except ValueError:
        return f"File path escapes the working directory via traversal: {file_path!r}"
    return None


def is_unreadable(path: Path) -> bool:
    """A file at ``path`` that Git could not open: no read permission on it, or none to reach it."""
    try:
        mode = os.lstat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return stat.S_ISREG(mode) and not os.access(path, os.R_OK)


def unstageable_paths(git_stderr: str) -> set[str]:
    """Paths ``git add`` blames for failing: unreadable or vanished files, never a store, disk or lock error."""
    return {match.group("path") for match in _UNSTAGEABLE_RE.finditer(git_stderr)}


def too_broad(abs_dir: str) -> bool:
    """``/``, the user's home and every ancestor of it: never a project, always huge."""
    home = Path.home().resolve()
    return Path(abs_dir) in {Path("/"), home, *home.parents}


def configured_str_list(cfg: dict, key: str) -> tuple[str, ...]:
    """Read a tuple of non-empty strings from ``cfg[key]``, or ``()``."""
    raw = cfg.get(key)
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = [item for item in raw if isinstance(item, str)]
    else:
        return ()
    return tuple(stripped for item in items if (stripped := item.strip()))


def configured_skip_paths(
    cfg: dict,
    explicit: Optional[Sequence[str]] = None,
) -> tuple[str, ...]:
    """Combine built-in immutable skip roots with configured/explicit ``skip_paths``."""
    extra = (
        tuple(s for item in explicit if isinstance(item, str) and (s := item.strip()))
        if explicit is not None
        else configured_str_list(cfg, "skip_paths")
    )
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in (*DEFAULT_SKIP_PATHS, *extra):
        if raw not in seen:
            seen.add(raw)
            ordered.append(raw)
    return tuple(ordered)


def _path_within_prefix(candidate: Path, prefix: Path) -> bool:
    try:
        return candidate.is_relative_to(prefix)
    except ValueError:
        return False


def _matches_skip_prefix(
    working_dir: str,
    abs_dir: str,
    skip_paths: tuple[str, ...],
) -> bool:
    if not skip_paths:
        return False
    raw_target = Path(os.path.abspath(os.path.expanduser(working_dir)))
    resolved_target = Path(abs_dir)
    for raw_prefix in skip_paths:
        lexical_prefix = Path(os.path.abspath(os.path.expanduser(raw_prefix)))
        try:
            resolved_prefix = Path(raw_prefix).expanduser().resolve()
        except OSError:
            resolved_prefix = lexical_prefix
        if (
            _path_within_prefix(raw_target, lexical_prefix)
            or _path_within_prefix(resolved_target, resolved_prefix)
            or _path_within_prefix(resolved_target, lexical_prefix)
        ):
            return True
    return False


def _is_readonly_dir(abs_dir: str) -> Optional[str]:
    """Return a skip reason when ``abs_dir`` is an existing read-only directory on POSIX."""
    if os.name != "posix":
        return None
    target = Path(abs_dir)
    try:
        st = target.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
        try:
            if os.statvfs(target).f_flag & os.ST_RDONLY:
                return "read_only_filesystem"
        except OSError as exc:
            logger.debug("Could not statvfs %s: %s", target, exc)
    # Zero write bits (e.g. 0555 immutable release tree) catches read-only dirs even as root.
    if (stat.S_IMODE(st.st_mode) & 0o222) == 0:
        return "read_only_directory"
    if not os.access(target, os.W_OK):
        return "read_only_directory"
    return None


def is_immutable_or_readonly(
    working_dir: str,
    abs_dir: str,
    skip_paths: tuple[str, ...] = DEFAULT_SKIP_PATHS,
) -> Optional[str]:
    """Return a skip reason if ``working_dir``/``abs_dir`` is immutable or read-only, else None."""
    if _matches_skip_prefix(working_dir, abs_dir, skip_paths):
        return "immutable_path"
    return _is_readonly_dir(abs_dir)


def _summarize_witnesses(
    root_str: str,
    contributors: dict[str, int],
    max_witnesses: int,
) -> tuple[tuple[str, ...], bool]:
    cap = max(1, int(max_witnesses))
    others = [(d, n) for d, n in contributors.items() if d != root_str]
    complete = len(others) <= max(0, cap - 1)
    if not complete:
        others.sort(key=lambda item: (-item[1], item[0]))
        others = others[: max(0, cap - 1)]
    witnesses = (root_str, *(d for d, _ in others)) if root_str else tuple(d for d, _ in others)
    return witnesses, complete


def _with_gitignore_witnesses(
    root_str: str,
    witnesses: tuple[str, ...],
) -> tuple[str, ...]:
    """Append existing ``.gitignore`` files governing ``witnesses`` so in-place edits invalidate caches."""
    if not root_str or not witnesses:
        return witnesses
    root_path = Path(root_str)
    checked_dirs: set[Path] = set()
    extra: list[str] = []
    seen = set(witnesses)
    for w in witnesses:
        cur = Path(w)
        while cur not in checked_dirs:
            checked_dirs.add(cur)
            gi = cur / ".gitignore"
            if gi.is_file():
                gi_str = str(gi)
                if gi_str not in seen:
                    seen.add(gi_str)
                    extra.append(gi_str)
            if cur == root_path or cur.parent == cur:
                break
            cur = cur.parent
    return witnesses + tuple(extra) if extra else witnesses


def _is_excluded_rel(rel_posix: str, exclude_rel_paths: tuple[str, ...]) -> bool:
    return any(rel_posix == p or rel_posix.startswith(p + "/") for p in exclude_rel_paths)


def _prepare_synthetic_git_dir(git_dir: Path, excludes: list[str]) -> None:
    """Create a minimal bare GIT_DIR with ``info/exclude`` matching the shadow checkpoint store."""
    (git_dir / "objects").mkdir()
    (git_dir / "refs").mkdir()
    (git_dir / "info").mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    exclude_text = ("\n".join(excludes) + "\n") if excludes else ""
    (git_dir / "info" / "exclude").write_text(exclude_text, encoding="utf-8")


def _parent_dir_for_rel(root_str: str, rel: str) -> str:
    stripped = rel.rstrip("/")
    slash_idx = stripped.rfind("/")
    if slash_idx == -1:
        return root_str
    parent_rel = stripped[:slash_idx]
    if os.sep != "/":
        parent_rel = parent_rel.replace("/", os.sep)
    return os.path.join(root_str, parent_rel)


def _reap_process(proc: subprocess.Popen[bytes], *, terminate_first: bool) -> None:
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError as exc:
            logger.debug("Could not close git ls-files stdout: %s", exc)
    if terminate_first and proc.poll() is None:
        try:
            proc.terminate()
        except OSError as exc:
            logger.debug("Could not terminate git ls-files process: %s", exc)
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError as exc:
            logger.debug("Could not kill git ls-files process: %s", exc)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            logger.debug("Timed out reaping killed git ls-files process")


def _stream_git_ls_files(
    proc: subprocess.Popen[bytes],
    root_str: str,
    max_files: int,
) -> tuple[int, dict[str, int], bool]:
    """Stream NUL-delimited paths from ``proc.stdout``, stopping once ``count > max_files``."""
    count = 0
    contributors: dict[str, int] = {}
    exceeded = False
    remainder = b""
    stdout = proc.stdout
    if stdout is None:
        return 0, contributors, False
    while True:
        chunk = stdout.read(_GIT_READ_CHUNK_BYTES)
        if not chunk:
            break
        parts = (remainder + chunk).split(b"\x00")
        remainder = parts.pop()
        for raw in parts:
            if not raw:
                continue
            count += 1
            parent_dir = _parent_dir_for_rel(root_str, os.fsdecode(raw))
            contributors[parent_dir] = contributors.get(parent_dir, 0) + 1
            if count > max_files:
                exceeded = True
                return count, contributors, exceeded
    if remainder:
        count += 1
        parent_dir = _parent_dir_for_rel(root_str, os.fsdecode(remainder))
        contributors[parent_dir] = contributors.get(parent_dir, 0) + 1
        exceeded = count > max_files
    return count, contributors, exceeded


def _count_dir_files_git(
    root: Path,
    excludes: list[str],
    max_files: int,
    *,
    max_witnesses: int,
    exclude_rel_paths: tuple[str, ...],
    git_env_fn: Optional[Callable[[dict[str, str]], dict[str, str]]],
    git_timeout: float,
) -> Optional[tuple[int, tuple[str, ...], bool]]:
    """Count checkpoint candidates using git's own ``.gitignore`` + ``info/exclude`` engine.

    Uses a lightweight temporary bare ``GIT_DIR`` + ``GIT_WORK_TREE=root`` + absent index
    so the count matches the shadow checkpoint store's exact ``git add -A`` view across
    both git repositories and non-git directories with ``.gitignore``, without reading
    ``root/.git/config`` or mutating either ``root`` or the live checkpoint store.
    Returns ``None`` if git is unavailable, fails, or times out (caller falls back to walk).
    """
    from hermes_cli._subprocess_compat import (
        selected_git_env as _default_selected_git_env,
        windows_hide_flags,
    )
    from hermes_platform.resolver.git import resolve_usable_git
    from terminal_backends.local import build_subprocess_env

    base_env = build_subprocess_env(scrub_secrets=False, inherit_profile_home=False)
    env = (git_env_fn or _default_selected_git_env)(base_env)
    git = resolve_usable_git(env)
    if git is None:
        return None

    root_str = str(root)
    cmd = [git, "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "-z"]
    if exclude_rel_paths:
        cmd.extend(["--", ".", *(f":(exclude,top,literal){p}" for p in exclude_rel_paths)])

    try:
        with tempfile.TemporaryDirectory(prefix="hermes-ckpt-count-") as scratch:
            git_dir = Path(scratch)
            _prepare_synthetic_git_dir(git_dir, excludes)
            env["GIT_DIR"] = str(git_dir)
            env["GIT_WORK_TREE"] = root_str
            env["GIT_INDEX_FILE"] = str(git_dir / "index")
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_SYSTEM"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            env.pop("GIT_NAMESPACE", None)
            env.pop("GIT_ALTERNATE_OBJECT_DIRECTORIES", None)

            proc = subprocess.Popen(
                cmd,
                cwd=root_str,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=windows_hide_flags(),
            )
            timed_out = False

            def _kill_on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                try:
                    proc.kill()
                except OSError as exc:
                    logger.debug("Could not kill timed-out git ls-files: %s", exc)

            timer = threading.Timer(max(1.0, float(git_timeout)), _kill_on_timeout)
            timer.daemon = True
            timer.start()
            exceeded = False
            try:
                count, contributors, exceeded = _stream_git_ls_files(proc, root_str, max_files)
            finally:
                timer.cancel()
                _reap_process(proc, terminate_first=exceeded or timed_out)

            if exceeded:
                witnesses, complete = _summarize_witnesses(root_str, contributors, max_witnesses)
                return count, _with_gitignore_witnesses(root_str, witnesses), complete
            if timed_out or proc.returncode != 0:
                logger.debug(
                    "git ls-files count fallback for %s (timed_out=%s rc=%s)",
                    root_str,
                    timed_out,
                    proc.returncode,
                )
                return None
            return count, (root_str,), True
    except OSError as exc:
        logger.debug("git ls-files count failed for %s: %s", root_str, exc)
        return None


@dataclass(frozen=True, slots=True)
class _GitignoreRule:
    pattern: str
    negated: bool
    dir_only: bool
    anchored: bool
    base_prefix: str


def _parse_gitignore(gitignore_path: Path, base_prefix: str) -> list[_GitignoreRule]:
    """Parse ``.gitignore`` lines for the pure-Python fallback walker."""
    try:
        raw_lines = gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rules: list[_GitignoreRule] = []
    for raw_line in raw_lines:
        line = raw_line.rstrip("\r\n")
        # Strip trailing unescaped spaces per gitignore(5).
        while line.endswith(" ") and not line.endswith("\\ "):
            line = line[:-1]
        if not line or line.startswith("#"):
            continue
        negated = False
        if line.startswith("\\#") or line.startswith("\\!"):
            line = line[1:]
        elif line.startswith("!"):
            negated = True
            line = line[1:]
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        anchored = "/" in line
        if line.startswith("/"):
            line = line.lstrip("/")
        if not line:
            continue
        rules.append(_GitignoreRule(line, negated, dir_only, anchored, base_prefix))
    return rules


def _match_gitignore_glob(local_rel: str, pattern: str) -> bool:
    if "**" in pattern:
        try:
            if PurePosixPath(local_rel).match(pattern):
                return True
        except ValueError as exc:
            logger.debug("Invalid gitignore glob %r: %s", pattern, exc)
        # Handle ``a/**/b`` matching ``a/b`` as well as ``a/x/b``.
        if "/**/" in pattern and fnmatch.fnmatchcase(local_rel, pattern.replace("/**/", "/")):
            return True
    return fnmatch.fnmatchcase(local_rel, pattern)


def _is_gitignored(
    rules: list[_GitignoreRule],
    rel_posix: str,
    name: str,
    *,
    is_dir: bool,
) -> bool:
    ignored = False
    for rule in rules:
        if rule.dir_only and not is_dir:
            continue
        if rule.base_prefix:
            if not rel_posix.startswith(rule.base_prefix):
                continue
            local_rel = rel_posix[len(rule.base_prefix):]
        else:
            local_rel = rel_posix
        matched = (
            _match_gitignore_glob(local_rel, rule.pattern)
            if rule.anchored
            else fnmatch.fnmatchcase(name, rule.pattern)
        )
        if matched:
            ignored = not rule.negated
    return ignored


def _active_gitignore_rules(
    root: Path,
    cur: Path,
    rules_by_dir: dict[Path, list[_GitignoreRule]],
) -> list[_GitignoreRule]:
    """Collect active ``.gitignore`` rules from ``root`` down to ``cur``."""
    chain: list[Path] = []
    node = cur
    while True:
        chain.append(node)
        if node == root or node.parent == node:
            break
        node = node.parent
    chain.reverse()
    active: list[_GitignoreRule] = []
    for directory in chain:
        if directory not in rules_by_dir:
            gi = directory / ".gitignore"
            rel_dir = directory.relative_to(root).as_posix()
            prefix = "" if rel_dir == "." else rel_dir + "/"
            rules_by_dir[directory] = _parse_gitignore(gi, prefix) if gi.is_file() else []
        active.extend(rules_by_dir[directory])
    return active


def _count_dir_files_walk(
    root: Path,
    excludes: list[str],
    max_files: int,
    *,
    max_witnesses: int,
    exclude_rel_paths: tuple[str, ...],
) -> tuple[int, tuple[str, ...], bool]:
    """Pure-Python fallback counter honoring ``excludes`` and ``.gitignore``."""
    count = 0
    contributors: dict[str, int] = {}
    root_str = str(root)
    dir_patterns = tuple(p[:-1] for p in excludes if p.endswith("/"))
    file_patterns = tuple(p for p in excludes if not p.endswith("/"))
    dir_and_file = dir_patterns + file_patterns
    rules_by_dir: dict[Path, list[_GitignoreRule]] = {}

    for current_dir, dir_names, file_names in os.walk(root, followlinks=False):
        cur = Path(current_dir)
        rel_dir = cur.relative_to(root).as_posix()
        rel_prefix = "" if rel_dir == "." else rel_dir + "/"
        active_rules = _active_gitignore_rules(root, cur, rules_by_dir)

        retained: list[str] = []
        dir_added = 0
        for name in dir_names:
            rel = rel_prefix + name
            if _is_excluded_rel(rel, exclude_rel_paths):
                continue
            candidate = cur / name
            if candidate.is_symlink():
                if any(fnmatch.fnmatchcase(name, p) for p in file_patterns):
                    continue
                if active_rules and _is_gitignored(active_rules, rel, name, is_dir=False):
                    continue
                count += 1
                dir_added += 1
            elif (
                not any(fnmatch.fnmatchcase(name, p) for p in dir_and_file)
                and not (active_rules and _is_gitignored(active_rules, rel, name, is_dir=True))
            ):
                retained.append(name)
            if count > max_files:
                if dir_added:
                    contributors[current_dir] = contributors.get(current_dir, 0) + dir_added
                witnesses, complete = _summarize_witnesses(root_str, contributors, max_witnesses)
                return count, _with_gitignore_witnesses(root_str, witnesses), complete
        dir_names[:] = retained

        for name in file_names:
            rel = rel_prefix + name
            if _is_excluded_rel(rel, exclude_rel_paths):
                continue
            if any(fnmatch.fnmatchcase(name, p) for p in file_patterns):
                continue
            if active_rules and _is_gitignored(active_rules, rel, name, is_dir=False):
                continue
            count += 1
            dir_added += 1
            if count > max_files:
                contributors[current_dir] = contributors.get(current_dir, 0) + dir_added
                witnesses, complete = _summarize_witnesses(root_str, contributors, max_witnesses)
                return count, _with_gitignore_witnesses(root_str, witnesses), complete
        if dir_added:
            contributors[current_dir] = contributors.get(current_dir, 0) + dir_added

    return count, (root_str,), True


def count_dir_files_with_witnesses(
    path: str,
    excludes: list[str],
    max_files: int,
    *,
    max_witnesses: int = 128,
    exclude_rel_paths: tuple[str, ...] = (),
    git_env_fn: Optional[Callable[[dict[str, str]], dict[str, str]]] = None,
    git_timeout: float = _DEFAULT_GIT_COUNT_TIMEOUT_SECONDS,
) -> tuple[int, tuple[str, ...], bool]:
    """Count checkpoint candidates honoring ``excludes`` and ``.gitignore``, capturing witness dirs.

    Returns ``(count, witness_dirs, witnesses_complete)``. When ``count > max_files``,
    ``witness_dirs`` includes the root plus every directory whose files contributed to
    crossing ``max_files`` (capped at ``max_witnesses`` heaviest directories; ``witnesses_complete``
    is True when every contributing directory fit inside the cap) plus any governing ``.gitignore``
    files so nested deletions and in-place ``.gitignore`` edits both invalidate caches.
    """
    try:
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            return 0, (), True
        git_result = _count_dir_files_git(
            root,
            excludes,
            max_files,
            max_witnesses=max_witnesses,
            exclude_rel_paths=exclude_rel_paths,
            git_env_fn=git_env_fn,
            git_timeout=git_timeout,
        )
        if git_result is not None:
            return git_result
        return _count_dir_files_walk(
            root,
            excludes,
            max_files,
            max_witnesses=max_witnesses,
            exclude_rel_paths=exclude_rel_paths,
        )
    except OSError as exc:
        logger.debug("Could not count files in %s: %s", path, exc)
        return 0, (), True


def count_dir_files(
    path: str,
    excludes: list[str],
    max_files: int,
    *,
    exclude_rel_paths: tuple[str, ...] = (),
    git_env_fn: Optional[Callable[[dict[str, str]], dict[str, str]]] = None,
    git_timeout: float = _DEFAULT_GIT_COUNT_TIMEOUT_SECONDS,
) -> int:
    """Count checkpoint candidates honoring ``excludes`` and ``.gitignore``."""
    count, _witnesses, _complete = count_dir_files_with_witnesses(
        path,
        excludes,
        max_files,
        exclude_rel_paths=exclude_rel_paths,
        git_env_fn=git_env_fn,
        git_timeout=git_timeout,
    )
    return count
