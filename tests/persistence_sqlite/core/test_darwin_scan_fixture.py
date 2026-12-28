"""``tests/_fixtures/darwin_fd_scan.py`` may only drop processes that cannot hold a test's files."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from persistence.sqlite._state import darwinfds
from persistence.sqlite._state.dbfile import iter_deleted_sqlite_sidecar_holders

# Leaves the parent's session and hands the descriptor to a grandchild whose own parent exits.
_DETACHED_HOLDER = """
import os, sys
held = open(sys.argv[1], "wb")
if os.fork():
    os._exit(0)
os.setsid()
print(os.getpid(), flush=True)
sys.stdin.read()
"""


@pytest.mark.platforms("macos")
def test_scan_drops_older_processes_and_still_finds_a_detached_holder(tmp_path):
    pids = darwinfds._darwin_all_pids(darwinfds._darwin_libproc())
    assert os.getpid() in pids
    assert os.getppid() not in pids  # older than this process, so it cannot hold a file made here

    db = tmp_path / "state.db"
    child = subprocess.Popen([sys.executable, "-c", _DETACHED_HOLDER, f"{db}-wal"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdin is not None and child.stdout is not None
    try:
        holder = int(child.stdout.readline())
        child.wait(timeout=30)
        os.unlink(f"{db}-wal")
        assert [pid for pid, _path in iter_deleted_sqlite_sidecar_holders(db)] == [holder]
    finally:
        child.stdin.close()  # ends the holder
        child.stdout.close()
