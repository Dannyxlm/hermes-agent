"""Read-only gateway runtime lock probing.

Extracted from :mod:`gateway.status` so POSIX/Linux callers running under
``ProtectHome=read-only`` can probe ``gateway.lock`` without opening the inode
for writing (``a+``/``r+`` raise ``EROFS`` and ``a+`` attempts file creation).
On Linux/POSIX, ``flock(2)`` operates on ``O_RDONLY`` descriptors; normal
read-write lock acquisition paths stay untouched.
"""

from __future__ import annotations

import contextlib
import errno
from pathlib import Path
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_UNINSPECTABLE_NONSTRICT_ERRNOS = frozenset(
    code for code in (errno.EACCES, errno.EPERM, errno.EROFS) if code is not None
)
_CONTENTION_ERRNOS = frozenset(
    code for code in (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)) if code is not None
)


def probe_lock_file(
    handle: Any,
    *,
    try_acquire: Callable[[Any], bool],
    release: Callable[[Any], None],
) -> bool:
    """True when another process holds the lock (a won probe is released); closes *handle*."""
    try:
        held = not try_acquire(handle)
        if not held:
            release(handle)
        return held
    finally:
        with contextlib.suppress(OSError):
            handle.close()


def _probe_posix_handle(handle: Any, *, strict: bool) -> bool:
    """Probe an open POSIX lock handle via non-blocking ``flock``, always closing *handle*."""
    assert fcntl is not None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in _CONTENTION_ERRNOS or (not strict and exc.errno == errno.EACCES):
                return True
            raise
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        with contextlib.suppress(OSError):
            handle.close()


def _probe_posix_lock_path(lock_path: Path, *, strict: bool) -> bool:
    """Probe *lock_path* on POSIX with ``O_RDONLY`` first so read-only ``$HOME`` never hits EROFS."""
    try:
        handle = open(lock_path, "rb")
    except FileNotFoundError:
        return False
    except NotADirectoryError as exc:
        if not strict:
            return False
        raise RuntimeError(f"gateway runtime lock is not inspectable: {exc}") from exc
    except OSError as exc:
        if strict:
            raise RuntimeError(f"gateway runtime lock is not inspectable: {exc}") from exc
        if isinstance(exc, PermissionError) or exc.errno in _UNINSPECTABLE_NONSTRICT_ERRNOS:
            # Unknown ownership is not permission to delete a potentially held inode.
            return True
        raise

    try:
        return _probe_posix_handle(handle, strict=strict)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            # Defensive fallback for exotic POSIX systems where LOCK_EX requires a writable fd.
            try:
                rw_handle = open(lock_path, "r+", encoding="utf-8")
            except FileNotFoundError:
                return False
            except OSError as rw_exc:
                if strict:
                    raise RuntimeError(f"gateway runtime lock is not inspectable: {rw_exc}") from rw_exc
                if isinstance(rw_exc, PermissionError) or rw_exc.errno in _UNINSPECTABLE_NONSTRICT_ERRNOS:
                    return True
                raise
            try:
                return _probe_posix_handle(rw_handle, strict=strict)
            except OSError as rw_probe_exc:
                if strict:
                    raise RuntimeError(f"gateway runtime lock probe failed: {rw_probe_exc}") from rw_probe_exc
                return True
        if strict:
            raise RuntimeError(f"gateway runtime lock probe failed: {exc}") from exc
        return True


def probe_gateway_lock_active(
    lock_path: Path,
    *,
    is_windows: bool,
    probe_handle: Callable[[Any], bool],
) -> bool:
    """Non-strict runtime lock probe: False if absent/free, True if held or uninspectable."""
    if not is_windows and fcntl is not None:
        return _probe_posix_lock_path(lock_path, strict=False)
    if not lock_path.exists():
        return False
    try:
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError as exc:
        if isinstance(exc, PermissionError) or exc.errno in _UNINSPECTABLE_NONSTRICT_ERRNOS:
            return True
        raise
    return probe_handle(handle)


def probe_gateway_lock_active_strict(
    lock_path: Path,
    *,
    is_windows: bool,
    probe_handle: Callable[[Any], bool],
) -> bool:
    """Strict runtime lock probe: False only on confirmed absence/free, raises RuntimeError when unknown."""
    if not is_windows and fcntl is not None:
        return _probe_posix_lock_path(lock_path, strict=True)
    try:
        handle = open(lock_path, "r+", encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RuntimeError(f"gateway runtime lock is not inspectable: {exc}") from exc
    try:
        return probe_handle(handle)
    except OSError as exc:
        raise RuntimeError(f"gateway runtime lock probe failed: {exc}") from exc
