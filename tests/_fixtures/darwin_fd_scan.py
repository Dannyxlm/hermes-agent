"""Keep the macOS deleted-WAL scan of a test to the processes that can hold the test's files.

Every state.db writer open walks the descriptors of every process on the host (``persistence.sqlite.
_state.darwinfds``): about 10,000 descriptors and 0.1-0.2 s on a workstation. A file that opens
stores 170 times spent a third to a half of its run reading the descriptors of browsers and editors.

A test's databases live under temp roots made for this run, so no process older than this one can
hold a retired sidecar of them. The walk still covers this process and everything started since
(each child a test spawns, detached or reparented), through the same product code. The Linux walk
reads ``/proc`` and is left alone.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys

import pytest

_SCAN_MODULE = "persistence.sqlite._state.darwinfds"
# struct proc_bsdinfo (<sys/proc_info.h>): pbi_start_tvsec and pbi_start_tvusec close the record.
_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136
_START_OFFSET = 120


def _started(lib, pid: int) -> tuple[int, int] | None:
    record = ctypes.create_string_buffer(_BSDINFO_SIZE)
    if lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, record, _BSDINFO_SIZE) < _BSDINFO_SIZE:
        return None
    return struct.unpack_from("<QQ", record.raw, _START_OFFSET)


@pytest.fixture(autouse=True)
def _darwin_scan_skips_older_processes(monkeypatch):
    scan = sys.modules.get(_SCAN_MODULE) if sys.platform == "darwin" else None
    if scan is None:
        return
    every_pid = scan._darwin_all_pids

    def pids_since_this_process(lib) -> list[int]:
        ours = _started(lib, os.getpid())
        pids = every_pid(lib)
        if ours is None:
            return pids
        # One whose start time is unreadable stays in: the walk decides whether it can be inspected.
        return [pid for pid in pids if (began := _started(lib, pid)) is None or began >= ours]

    monkeypatch.setattr(scan, "_darwin_all_pids", pids_since_this_process)
