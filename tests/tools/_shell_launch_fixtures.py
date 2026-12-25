"""What a spawned shell was told to run, for tests that replace the spawn itself."""

import os


def launched_script(argv, pass_fds=()) -> str:
    """The script behind *argv*: read from the inherited fd when bash takes it there, else the ``-c``
    argument. Call it inside the fake spawn: the launcher closes the fd right after."""
    for fd in pass_fds:
        if f"<&{fd} " in argv[-1]:
            return os.pread(fd, 1 << 24, 0).removesuffix(b"\0").decode("utf-8", "surrogateescape")
    return argv[-1]


def pty_spawn_recorder(scripts, pty):
    """A ``PtyProcess.spawn`` stand-in: appends the launched script to *scripts* and returns *pty*."""
    def spawn(argv, pass_fds=(), **_kwargs):
        scripts.append(launched_script(argv, pass_fds))
        return pty
    return spawn
