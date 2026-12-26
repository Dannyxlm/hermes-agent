"""Reading a process's own memory back in before a collection walks it."""
import mmap

import pytest

from hermes_cli.mem_trim import collect_memory_snapshot
from hermes_cli.resident_pages import read_resident_pages

MIB = 1024 * 1024


@pytest.mark.platforms("linux")
def test_reads_used_memory_and_leaves_reserved_memory_unused():
    before = read_resident_pages()
    with mmap.mmap(-1, 64 * MIB, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as used, \
            mmap.mmap(-1, 512 * MIB, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS):
        for page in range(0, len(used), mmap.PAGESIZE):
            used[page] = 1
        rss_kib = collect_memory_snapshot()["rss_kib"]
        read = read_resident_pages()
        grown_kib = collect_memory_snapshot()["rss_kib"] - rss_kib
    assert 60 * MIB <= read - before < 256 * MIB, "the used mapping, not the reserved one"
    assert grown_kib < 32 * 1024


@pytest.mark.platforms("linux")
def test_stops_when_told_to():
    answers = iter([False, False, True])
    assert read_resident_pages(lambda: next(answers)) < MIB
    assert next(answers, None) is None, "not asked again after it said stop"


@pytest.mark.platforms("not linux")
def test_does_nothing_without_proc():
    assert read_resident_pages() == 0
