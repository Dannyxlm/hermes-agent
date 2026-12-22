"""In-process write primitives for the local POSIX backend.

``write_file`` asked the backend shell three questions per write (pre-write probe, atomic write,
sha256 verification): three ``bash`` spawns, ~100 ms on a warm host before any real work.  On the
local POSIX backend the file is on this host, so ``ShellFileOperations`` answers them here instead,
under the same gate as the native read path (``_native_read_enabled``; ``HERMES_NATIVE_FILE_READ=0``
turns both off).  Semantics mirror the shell scripts they replace; anything they cannot answer
(a FIFO, a device, an unexpected error) returns None and the caller takes the shell path.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import stat
from typing import Callable, Optional

from tools.file_operations_common import EntrySnapshot

_UTF8_BOM = b"\xef\xbb\xbf"


def _open_regular(path: str, flags: int = 0) -> Optional[int]:
    """fd of ``path`` when it is a regular file; None when missing; raises ``_NotRegular`` otherwise.
    One lookup with O_NONBLOCK, judged by fstat: a FIFO swapped in never blocks this thread."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | flags)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _NotRegular(path)
    return fd


class _NotRegular(OSError):
    pass


def probe(path: str, want_text: bool) -> Optional[tuple[bool, Optional[bytes]]]:
    """``(has_bom, body)`` for a write target: ``body`` is the whole file when ``want_text`` else its
    first 4 KB (the line-ending sample); ``(False, None)`` when the file is missing; None = ask the shell."""
    try:
        fd = _open_regular(path)
        if fd is None:
            return False, None
        with open(fd, "rb") as fh:
            data = fh.read() if want_text else fh.read(4096)
    except OSError:
        return None
    return data.startswith(_UTF8_BOM), data


def atomic_write(path: str, data: bytes, *, target: Optional[str] = None,
                 refusal: Optional[Callable[[], Optional[str]]] = None) -> Optional[str]:
    """Replace ``path`` with ``data`` atomically; None on success, else an error message.

    Same contract as the shell script: a symlink target is written through (the link survives),
    parent directories are created, the temp file lives in the target's directory so the rename is
    atomic, an existing target's mode is kept and a new one gets the umask default (``O_CREAT`` with
    0o666 applies the process umask itself), and the temp is removed on every failure.

    The temp holds its final mode before the first byte lands: an existing target's temp is created
    0o600 and ``fchmod``-ed to the target's mode, so a private file's new contents are never readable
    through a wider temp (the shell script's ``mktemp`` 0600 temp gave the same guarantee).

    An approved write names the ``target`` that was approved, so a link swapped since is not followed, and a
    ``refusal`` asked once the temp is ready, right before the rename: its reason ends the write."""
    target = target or (os.path.realpath(path) if os.path.islink(path) else path)
    parent = os.path.dirname(target) or "."
    try:
        os.makedirs(parent, exist_ok=True)
        try:
            mode: Optional[int] = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = None
        tmp = os.path.join(parent, f".hermes-tmp.{secrets.token_hex(6)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
                     0o666 if mode is None else 0o600)
    except OSError as e:
        return f"{e.strerror or e}: {e.filename or target}"
    try:
        if mode is not None:
            try:
                os.fchmod(fd, mode)  # before any content: the bytes never sit in a wider file
            except OSError:
                pass  # best effort, as in the shell script (the temp then stays 0o600)
        with open(fd, "wb") as fh:
            fh.write(data)
        if refusal is not None and (why := refusal()):
            os.unlink(tmp)
            return why
        os.replace(tmp, target)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return f"{e.strerror or e}: {e.filename or target}"
    return None


# A hash streams in 1 MiB chunks, so memory stays flat; past this size an entry is not worth binding.
_MAX_BIND_BYTES = 1 << 30


def _kind(mode: int) -> str:
    return {stat.S_IFREG: "file", stat.S_IFLNK: "symlink", stat.S_IFDIR: "dir"}.get(stat.S_IFMT(mode), "other")


def entry_snapshot(path: str, denied: Callable[[str], Optional[str]]) -> EntrySnapshot:
    """Identity of the directory entry ``path`` (a symlink is itself) and of the bytes it leads to. The file
    is opened only where ``denied`` lets its real path through, and only as that file."""
    resolved = os.path.realpath(path)
    if why := denied(resolved):
        return EntrySnapshot(error=why)
    try:
        entry = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return EntrySnapshot(resolved=resolved)
    except OSError as e:
        return EntrySnapshot(error=f"{path}: {e.strerror or e}")
    kind = _kind(entry.st_mode)
    try:
        link_target = os.readlink(path) if kind == "symlink" else None
        try:
            target = os.stat(path)
            target_kind = _kind(target.st_mode)
        except (FileNotFoundError, NotADirectoryError):
            target, target_kind = None, "absent"
        digest = _bounded_sha256(resolved, target) if target is not None and target_kind == "file" else None
    except OSError as e:
        return EntrySnapshot(error=f"{path}: {e.strerror or e}")
    link_ctime = (entry.st_ctime_ns,) if kind == "symlink" else ()
    target_id = (target.st_dev, target.st_ino) if kind == "symlink" and target is not None else None
    return EntrySnapshot(
        kind=kind, target_kind=target_kind, mode=f"{entry.st_mode:o}",
        entry_id=(entry.st_dev, entry.st_ino, *link_ctime), target_id=target_id,
        link_target=link_target, resolved=resolved, sha256=digest)


def _bounded_sha256(path: str, expected: os.stat_result) -> str:
    """Of the file ``expected`` describes: another one put at the resolved ``path`` since is not read."""
    fd = _open_regular(path, getattr(os, "O_NOFOLLOW", 0))
    if fd is None:
        raise FileNotFoundError(errno.ENOENT, "disappeared while it was being read", path)
    digest, seen = hashlib.sha256(), 0
    with open(fd, "rb") as fh:
        if not os.path.samestat(os.fstat(fd), expected):
            raise OSError(errno.ESTALE, "was replaced while it was being read", path)
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            seen += len(chunk)
            if seen > _MAX_BIND_BYTES:
                raise OSError(errno.EFBIG, "too large to fingerprint", path)
            digest.update(chunk)
    return digest.hexdigest()


def sha256_of(path: str) -> Optional[str]:
    """Hex sha256 of the regular file at ``path``; None when it cannot be read natively."""
    try:
        fd = _open_regular(path)
        if fd is None:
            return None
        digest = hashlib.sha256()
        with open(fd, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


__all__ = ["atomic_write", "entry_snapshot", "probe", "sha256_of"]
