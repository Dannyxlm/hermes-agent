"""How this host starts a shell on a command: bash reads the script from an inherited fd.

With ``bash -c <script>`` the script is the shell's own argv, so ``pkill -f <pattern>`` inside a
command matches the shell running it and kills the command before it finishes. From an fd the argv
is a constant bootstrap that names no part of the command, and a script larger than one argument
(128 KiB on Linux, ``MAX_ARG_STRLEN``) still starts.

Local bash only. Other shells (``read -d`` is not POSIX), Windows (no ``pass_fds``) and the remote
backends (SSH, Docker, Modal: no fd reaches the far shell) keep ``-c``.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, BinaryIO

if os.name == "posix":
    import fcntl

# The NUL after the script makes ``read`` return 0 (``bash -e``, exported SHELLOPTS=errexit), so a
# non-zero read can only mean a missing or truncated fd, which must never pass for success. The
# script starts on the bootstrap's first line, so LINENO and syntax errors count as under ``-c``.
# ``LC_ALL=C`` prevents incomplete trailing multibyte bytes from swallowing the NUL delimiter,
# ``builtin`` guards against exported functions shadowing read/exec/eval/unset, and a neutral
# variable name keeps ``pkill -f hermes`` from matching every command's shell.
_BOOTSTRAP_MARKER = "__cmd_fd_src"
_BOOTSTRAP = (
    'IFS= LC_ALL=C builtin read -r -d "" __cmd_fd_src <&{fd} '
    '|| {{ echo "shell_launch: failed to read script fd {fd}" >&2; exit 126; }}; '
    'exec {fd}<&-; '
    'builtin eval -- "builtin unset __cmd_fd_src; $__cmd_fd_src"'
)
# Login files run before the script is read and may take a low fd for good (`exec 3>&1`, a shared
# `exec 9>lock`); bash allocates its own from 10 up, around the ones already open.
_LOWEST_SCRIPT_FD = 64


def is_fd_launcher_cmdline(cmdline: Sequence[str] | None) -> bool:
    """True when *cmdline* is our bash FD bootstrap wrapper."""
    return bool(cmdline) and any(_BOOTSTRAP_MARKER in arg for arg in cmdline)


@dataclass(frozen=True)
class ShellLaunch:
    """What to spawn, valid for a single spawn inside the ``shell_launch`` block that made it."""

    argv: list[str]
    pass_fds: tuple[int, ...] = ()

    def pty_kwargs(self) -> dict[str, Any]:
        """What ``PtyProcess.spawn`` needs to hand the fds over: nothing without one, so winpty, which
        knows neither argument, never sees them. ``ptyprocess`` only skips closing its ``pass_fds``;
        close-on-exec is lifted in the child, where no other thread's spawn can inherit them."""
        return {"pass_fds": self.pass_fds, "preexec_fn": self._share_fds} if self.pass_fds else {}

    def _share_fds(self) -> None:
        for fd in self.pass_fds:
            os.set_inheritable(fd, True)


def reads_script_from_fd(shell: str) -> bool:
    return os.name == "posix" and os.path.basename(shell) == "bash"


def _script_file() -> BinaryIO:
    """An anonymous file, close-on-exec in this process: in memory on Linux, unlinked elsewhere."""
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("cmd_fd")
        return os.fdopen(fd, "w+b")
    return tempfile.TemporaryFile(mode="w+b")


@contextmanager
def shell_launch(shell: str, flags: Sequence[str], script: str) -> Iterator[ShellLaunch]:
    """Start one child on ``script`` under ``shell`` inside this block. ``flags`` end with the
    one that takes the script (``-c``, ``-lic``). The fd offset is shared, so spawn at most once
    per block. Falls back to ``-c`` if creating or duping the fd fails with ``OSError``."""
    if "\0" in script:
        raise ValueError("command contains a NUL byte (\\x00), which no shell can execute")
    if not reads_script_from_fd(shell):
        yield ShellLaunch([shell, *flags, script])
        return
    try:
        with _script_file() as script_file:
            # surrogateescape: the bytes Popen would have put in argv.
            script_file.write(script.encode("utf-8", "surrogateescape") + b"\0")
            script_file.seek(0)  # also flushes; the child shares this offset
            fd = fcntl.fcntl(script_file.fileno(), fcntl.F_DUPFD_CLOEXEC, _LOWEST_SCRIPT_FD)
    except OSError:
        yield ShellLaunch([shell, *flags, script])
        return
    try:
        yield ShellLaunch([shell, *flags, _BOOTSTRAP.format(fd=fd)], (fd,))
    finally:
        os.close(fd)
