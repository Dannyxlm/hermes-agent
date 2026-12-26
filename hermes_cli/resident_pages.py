"""Bring a process's own memory back within reach before something walks all of it with the GIL held.

Memory nobody touched for hours may be gone from RAM even though the process still counts it as resident: the kernel
swapped it out, or, on a virtual machine, the host paged it out underneath, which no counter in the guest shows. Each
such page then costs its first reader about 0.1 ms. A collection of a heap that sat frozen for hours pays that with
every thread stopped: seconds, for a walk that takes one when the same memory was used recently.

Reading the pages through ``/proc/self/mem`` costs the same wait, but inside a system call, where the GIL is free.
"""
from __future__ import annotations

from collections.abc import Callable
import mmap
import os
import sys

# Between two reads this thread needs the GIL back, so small chunks make it slow beside a busy thread. A large one only
# delays ``should_stop``: 1 MiB that has to be fetched takes tens of milliseconds.
_CHUNK_BYTES = 256 * mmap.PAGESIZE
_PAGEMAP_ENTRY_BYTES = 8
_PRESENT_OR_SWAPPED = 0xC0  # bits 63 and 62 of a little-endian pagemap entry, in its last byte


def _private_writable_spans() -> list[tuple[int, int]]:
    """Address ranges of the heap, the allocators' arenas, the thread stacks and libraries' own variables."""
    spans = []
    with open("/proc/self/maps", encoding="utf-8", errors="replace") as maps:
        for line in maps:
            span, permissions = line.split(maxsplit=2)[:2]
            if permissions.startswith("rw") and permissions.endswith("p"):
                start, end = span.split("-")
                spans.append((int(start, 16), int(end, 16)))
    return spans


def read_resident_pages(should_stop: Callable[[], bool] = lambda: False) -> int:
    """Read this process's private memory, swapped pages included, with the GIL free; returns the bytes read.

    A chunk is read whole if any page of it is in use, and skipped if none is, so reserved memory stays reserved. Ends
    early once ``should_stop()``. Linux only: 0 elsewhere, and where ``/proc`` does not allow it."""
    if sys.platform != "linux":
        return 0
    total, buffer = 0, memoryview(bytearray(_CHUNK_BYTES))
    try:
        spans = _private_writable_spans()
        with open("/proc/self/mem", "rb", buffering=0) as memory, open("/proc/self/pagemap", "rb", buffering=0) as pagemap:
            for start, end in spans:
                for address in range(start, end, _CHUNK_BYTES):
                    if should_stop():
                        return total
                    size = min(_CHUNK_BYTES, end - address)
                    entries = os.pread(pagemap.fileno(), size // mmap.PAGESIZE * _PAGEMAP_ENTRY_BYTES,
                                       address // mmap.PAGESIZE * _PAGEMAP_ENTRY_BYTES)
                    if not any(flags & _PRESENT_OR_SWAPPED for flags in entries[_PAGEMAP_ENTRY_BYTES - 1::_PAGEMAP_ENTRY_BYTES]):
                        continue  # reserved, never used
                    try:
                        total += os.preadv(memory.fileno(), [buffer[:size]], address)
                    except OSError:
                        continue  # unmapped since the list was read
    except OSError:
        pass
    return total
