"""Closed-loop perf telemetry behind ``flight_recorder_report.py`` (G5 Wave 3: R10-R12, KTD9-KTD10).

Four steps, standard library only:

1. **Ingest** the phone's flight recorder by event time (a batch is filed under its *receipt* day, so
   a day's events sit in up to three files), MetricKit payloads by their own build, and the server's
   rotated logs (``route_metrics``, ``gc pause``, ``event loop lag``, ``event loop watchdog``).
2. **Normalize**: memory beacons are measurements, not errors; ids and counters leave signatures;
   a MetricKit stack is keyed on what survives a rebuild.
3. **Compare** each build with pooled samples of earlier builds, only within one recorder mode and
   one server load bucket. Load comes from request demand alone: a bucket derived from GC pauses or
   loop lag would hide exactly the regressions it is meant to control for. The caller can name
   windows when the whole host was starved of CPU; what waited on the host then is not judged.
4. **File** one ledger item per signature (``suspect`` -> ``open`` -> ``recovered``). Only a strictly
   newer build that proves every triggering criterion closes one; missing data never does.

Everything written is content-free: signatures, counts and timings.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hashlib
import itertools
import json
import math
import os
import re
import statistics
import sys
import tempfile
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

try:
    import fcntl
except ImportError:  # Windows: reports work, the ledger refuses to write unserialized
    fcntl = None

REPORT_SCHEMA = 'cloudseed-perf-telemetry.v1'
LEDGER_SCHEMA = 'cloudseed-perf-telemetry-ledger.v1'
ITEM_SCHEMA = 'cloudseed-perf-regression.v1'
HISTORY_DAYS = 14
DAY_S = 86400
WINDOW_S = 300
UNKNOWN_BUILD = 'unknown'
DISK_WRITE_MB = 500
LAG_S = 1.0


# ------------------------------------------------------------- time and builds

def day_start(day: str) -> float:
    return dt.datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=dt.UTC).timestamp()


def day_of(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime('%Y-%m-%d')


def shift_day(day: str, days: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def build_key(build) -> tuple[int, str]:
    """App builds (``2026122301``) and server builds (``20261223093627-1ffdff9``) both lead with a number."""
    match = re.match(r'\d+', str(build or ''))
    return (int(match[0]) if match else -1, str(build or ''))


def newer(build, than) -> bool:
    """Strictly newer; an unidentified build is never newer than anything, nor older."""
    left, right = build_key(build), build_key(than)
    return left[0] >= 0 and right[0] >= 0 and left > right


def quantile(values, fraction: float) -> float:
    """Nearest rank, so every reported number is one that was measured."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


# ------------------------------------------------------------- recorder events

# What the app's Light level never sends (FlightRecorderSessionSummary.swift, isKeptInLight), so one
# of these proves a batch was recorded in full. Older builds send no session_summary to say so.
FULL_ONLY_KINDS = frozenset({'connection', 'network', 'bg_refresh', 'bg_schedule', 'push', 'live_activity'})
HEADLINE_SPANS = frozenset({
    'LaunchInboxContent', 'ResumeInboxContent', 'InboxFreshAfterForeground', 'ChatOpenContent', 'ChatReturnToFresh',
    'NotificationOpenToContent', 'NotificationOpenToNewest', 'chat.send_first_delta', 'ComposerFocusToSettled',
    'TabFirstContent', 'ScrollInteraction'})
LIGHT_KEEPS_REQUEST_MS = 1000
FAILED = frozenset({'error', 'timeout'})


def read_batches(root: Path, first_day: str, last_day: str):
    """``(batches, unreadable lines per file day)`` for every file that can hold the days' events."""
    batches, unreadable = [], Counter()
    day = shift_day(first_day, -1)
    while day <= shift_day(last_day, 1):
        path = root / 'events' / f'{day}.jsonl'
        if path.is_file() and not path.is_symlink():
            with open(path, 'rb') as handle:
                for line in handle:
                    try:
                        batch = json.loads(line)
                    except ValueError:
                        batch = None
                    if isinstance(batch, dict):
                        batches.append(batch | {'_file_day': day})
                    else:
                        unreadable[day] += 1
        day = shift_day(day, 1)
    return batches, unreadable


def batches_on(batches, day: str) -> list[dict]:
    """The batches holding events of one UTC day, each cut to those events.

    A batch that straddles midnight appears in both days, so its drop counters stay with the day of
    its first event (its receipt day when nothing survived validation) and are never counted twice.
    """
    start = day_start(day) * 1000
    end = start + DAY_S * 1000
    kept = []
    for batch in batches:
        events = batch.get('events') or []
        first = min((event.get('t', 0) for event in events), default=None)
        owner = batch.get('_file_day') if first is None else day_of(first / 1000)
        todays = [event for event in events if start <= event.get('t', 0) < end]
        if not todays and (events or owner != day):
            continue
        cut = batch | {'events': todays}
        if owner != day:
            cut = {key: value for key, value in cut.items() if not key.startswith('dropped_')}
        kept.append(cut)
    return kept


def _full_only(event: dict) -> bool:
    kind = event.get('kind')
    if kind in FULL_ONLY_KINDS:
        return True
    if kind == 'span':
        return event.get('name') not in HEADLINE_SPANS
    if kind in ('http', 'rpc'):
        return (event.get('outcome') not in FAILED and event.get('ms', 0) < LIGHT_KEEPS_REQUEST_MS
                and (event.get('status') or 0) < 400)
    return False


def _declared_mode(batch: dict) -> str | None:
    events = batch.get('events') or ()
    for event in events:
        if event.get('kind') == 'session_summary':
            return event.get('mode')
    return 'full' if any(_full_only(event) for event in events) else None


def assign_modes(batches: list[dict]) -> None:
    """Set ``_mode`` on every batch: its own evidence, else its build's nearest earlier, then later, batch."""
    groups = defaultdict(list)
    for batch in batches:
        groups[batch.get('install_id'), batch.get('app_build')].append(batch)
    for group in groups.values():
        modes = [_declared_mode(batch) for batch in group]
        last = None
        for index, mode in enumerate(modes):
            last = modes[index] = mode or last
        fallback = next((mode for mode in modes if mode), 'lightweight')
        for batch, mode in zip(group, modes):
            batch['_mode'] = mode or fallback


# --------------------------------------------------- signature normalization

MEMORY_BEACON = re.compile(r'^mem:fp(\d+):va(\d+):ph(\d+)(?::(cap|vg)[^\s]*)?$')
VOICE_BEACON = re.compile(r'^vmem:([^:]+)(?::fp(-?\d+))?(?::d(-?\d+))?')
HITCH = 'main_thread_hitch'
# What the app writes to explain itself: a freeze's stack, counters and CPU, whether it was still running in the
# background, the cost of a background redraw. The freeze (``main_thread_*``) is the failure and is filed; these only
# describe it. Each is a short head and a colon, so a new failure with a longer name is still filed.
_DETAIL_CONTEXT = re.compile(r'^(?:stk[a-z]?|stall_[a-z]|bg_(?:alive|stall|wake)|redraw_bg):')
# These carry a duration in ``code``; every distinct value would otherwise be its own signature.
_DURATION_CONTEXT = re.compile(r'^main_thread_')
_DYNAMIC = re.compile(
    r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'  # UUID
    r'|\d{8}_\d{6}_[0-9a-f]{4,32}'                                                  # Hermes session id
    r'|(?<![0-9A-Za-z])(?=[A-Fa-f]*\d)[0-9a-fA-F]{8,}(?![0-9A-Za-z])'               # hash
    r'|(?<!/v)-?\d+')                                                               # counter, not an API version


def normalize(text) -> str:
    return _DYNAMIC.sub('N', str(text))


def duration_bucket(ms) -> str:
    if ms < 250:
        return '<250ms'
    return '250-499ms' if ms < 500 else '500-999ms' if ms < 1000 else '>=1000ms'


def is_memory_beacon(event: dict) -> bool:
    context = event.get('context') or ''
    return (event.get('kind') == 'error' and event.get('domain') == 'app'
            and bool(MEMORY_BEACON.match(context) or context.startswith('vmem:')))


def event_signature(event: dict) -> tuple | None:
    """The stable identity of a failure, or None when the event is not one."""
    kind = event.get('kind')
    if kind == 'error':
        if is_memory_beacon(event):
            return None
        context, code = event.get('context') or '-', event.get('code')
        if event.get('domain') == 'app':
            if _DETAIL_CONTEXT.match(context):
                return None
            if _DURATION_CONTEXT.match(context):
                code = duration_bucket(code or 0)
        return ('error', event.get('domain'), code, normalize(context), event.get('screen') or '-')
    if kind == 'rpc' and event.get('outcome') in FAILED:
        return ('rpc', normalize(event.get('method')), event.get('outcome'), event.get('code', '-'))
    if kind == 'http' and event.get('outcome') in FAILED:
        return ('http', event.get('verb'), normalize(event.get('route')), event.get('outcome'),
                event.get('status', '-'))
    return None


def _distribution(values, digits=0) -> dict:
    return {'n': len(values), 'p50': round(quantile(values, .5), digits), 'p95': round(quantile(values, .95), digits),
            'max': round(max(values), digits)}


def client_memory(batches) -> dict:
    """Footprint (MB) per build, whole and by how many photos were loaded."""
    footprints = defaultdict(lambda: defaultdict(list))
    for batch in batches:
        for event in batch['events']:
            if event.get('kind') != 'error' or event.get('domain') != 'app':
                continue
            match = MEMORY_BEACON.match(event.get('context') or '')
            if match:
                photos = int(match[3])
                bucket = '0' if photos == 0 else '1-5' if photos <= 5 else '6+'
                for key in ('all', bucket):
                    footprints[str(batch.get('app_build'))][key].append(int(match[1]))
    return {build: _distribution(groups['all']) | {
        'photos': {bucket: _distribution(groups[bucket]) for bucket in ('0', '1-5', '6+') if bucket in groups}}
        for build, groups in sorted(footprints.items())}


def voice_memory(batches) -> dict:
    """Footprint and change (MB) at each voice stage."""
    stages = defaultdict(lambda: {'fp': [], 'd': []})
    for batch in batches:
        for event in batch['events']:
            context = event.get('context') or ''
            match = VOICE_BEACON.match(context) if event.get('kind') == 'error' else None
            if match:
                stages[match[1]]['fp'].append(int(match[2] or 0))
                stages[match[1]]['d'].append(int(match[3] or 0))
    return {stage: {'footprint_mb': _distribution(seen['fp']), 'delta_mb': _distribution(seen['d'])}
            for stage, seen in sorted(stages.items())}


@dataclass
class _BuildSessions:
    modes: set[str] = field(default_factory=set)
    sessions: int = 0
    launch_jumps: int = 0
    jumps: list[int] = field(default_factory=list)
    hitches: Counter = field(default_factory=Counter)
    ratios: list[float] = field(default_factory=list)

    def take(self, event: dict) -> None:
        kind = event.get('kind')
        if kind == 'lifecycle' and event.get('state') == 'foreground':
            self.sessions += 1
        elif kind == 'memory_jump' and event.get('from_screen'):
            self.jumps.append(event.get('peak_memory_jump_mb', 0))
        elif kind == 'memory_jump':
            self.launch_jumps += 1
        elif kind == 'error' and event.get('context') == HITCH:
            self.hitches[f"{duration_bucket(event.get('code') or 0)} {event.get('screen') or '-'}"] += 1
        elif kind == 'session_summary' and (hitch := _hitch_ratio(event)) is not None:
            self.ratios.append(hitch)


def session_health(batches) -> dict:
    """Per build: sessions, memory jumps inside them (warm-up apart), hitches and the hitch ratio."""
    builds: dict[str, _BuildSessions] = defaultdict(_BuildSessions)
    for batch in batches:
        row = builds[str(batch.get('app_build'))]
        row.modes.add(batch['_mode'])
        for event in batch['events']:
            row.take(event)
    return {build: {
        'modes': sorted(row.modes), 'sessions': row.sessions,
        'launch_warmup_jumps': row.launch_jumps, 'in_session_jumps': len(row.jumps),
        'in_session_jumps_per_session': round(len(row.jumps) / row.sessions, 3) if row.sessions else None,
        'max_in_session_jump_mb': max(row.jumps, default=None),
        'hitches': dict(sorted(row.hitches.items())),
        'hitch_ratio_ms_per_s': _distribution(row.ratios, 2) if row.ratios else None,
    } for build, row in sorted(builds.items())}


MIN_RATIO_SESSION_S = 30


def _hitch_ratio(summary: dict) -> float | None:
    duration = summary.get('duration_s') or 0
    if summary.get('hitch_ms') is None or duration < MIN_RATIO_SESSION_S:
        return None
    return summary['hitch_ms'] / duration


# ------------------------------------------------------------------ MetricKit

_MEASURE = re.compile(r'\s*(-?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(.*?)\s*$')
# Foundation's kB/MB are decimal: Apple's 1 GiB daily write limit arrives as "1074 MB".
_BYTES = {'byte': 1, 'bytes': 1, 'b': 1, 'kb': 1e3, 'mb': 1e6, 'gb': 1e9, 'kib': 1024, 'mib': 1024**2, 'gib': 1024**3}
_MILLIS = {'ns': 1e-6, 'µs': 1e-3, 'μs': 1e-3, 'us': 1e-3, 'ms': 1, 's': 1e3, 'sec': 1e3, 'min': 6e4, 'hr': 3.6e6}
MIB = 1024**2
DIAGNOSTICS = {'crashDiagnostics': 'crash', 'hangDiagnostics': 'hang', 'diskWriteExceptionDiagnostics': 'disk_write',
               'cpuExceptionDiagnostics': 'cpu', 'appLaunchDiagnostics': 'launch'}
_DIAGNOSTIC_AMOUNTS = {'hangDuration': ('hang_ms', _MILLIS), 'writesCaused': ('writes_mb', _BYTES),
                       'totalCPUTime': ('cpu_ms', _MILLIS), 'launchDuration': ('launch_ms', _MILLIS)}
APP_BINARY = re.compile(r'^Hermes')
KERNEL = 'libsystem_kernel.dylib'
# Functions of one source file keep their distances across builds; separate files drift apart.
NEAR_BYTES = 256 * 1024
MAX_SYSTEM_FRAMES = 6
MAX_APP_DELTAS = 4


def measure(value) -> tuple[float, str] | None:
    """``"994483 kB"`` -> ``(994483.0, 'kb')``; bare numbers pass through with no unit."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value), ''
    match = _MEASURE.match(value) if isinstance(value, str) else None
    return (float(match[1].replace(',', '')), match[2].lower()) if match else None


def _scaled(value, units: dict) -> float | None:
    parsed = measure(value)
    return parsed[0] * units[parsed[1]] if parsed and parsed[1] in units else None


def to_mib(value) -> float | None:
    amount = _scaled(value, _BYTES)
    return None if amount is None else amount / MIB


def to_ms(value) -> float | None:
    return _scaled(value, _MILLIS)


def ratio(value) -> float | None:
    """``"5 ms per s"`` -> ``5.0``."""
    parsed = measure(value)
    return parsed[0] if parsed else None


def histogram(value) -> list[tuple[float, int]]:
    """MetricKit's index-keyed buckets as ``[(upper bound ms, count)]``, in order."""
    buckets = (value.get('histogramValue') if isinstance(value, dict) else None) or {}
    rows = []
    for key in sorted(buckets, key=lambda index: int(index) if str(index).isdigit() else 0):
        bucket = buckets[key]
        end = to_ms(bucket.get('bucketEnd')) if isinstance(bucket, dict) else None
        if end is not None and bucket.get('bucketCount'):
            rows.append((end, int(bucket['bucketCount'])))
    return rows


def _histogram_summary(value) -> dict | None:
    rows = histogram(value)
    if not rows:
        return None
    total = sum(count for _end, count in rows)

    def at(fraction):
        seen = 0
        for end, count in rows:
            seen += count
            if seen >= total * fraction:
                return end
        return rows[-1][0]
    return {'n': total, 'p50_ms': at(.5), 'p95_ms': at(.95)}


def _dig(value, *path):
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


_ROUTINE_EXITS = frozenset({'NormalApp'})
# iOS reclaiming a suspended app is housekeeping, not a kill the user sees.
_EXPECTED_EXITS = frozenset({'background:MemoryPressure'})


def _exits(payload: dict) -> dict[str, int]:
    found = {}
    for where in ('foreground', 'background'):
        for name, count in (_dig(payload, 'applicationExitMetrics', f'{where}ExitData') or {}).items():
            reason = re.sub(r'^cumulative|ExitCount$', '', name)
            if reason not in _ROUTINE_EXITS and isinstance(count, int) and count > 0:
                found[f'{where}:{reason}'] = count
    return found


class Diagnostic(NamedTuple):
    t: float
    build: str
    type: str
    signature: str
    reason: str
    amounts: dict
    low_power: bool | None
    os_version: str
    app_version: str


def _metric_row(payload: dict, build: str, t: float) -> dict | None:
    """One daily payload, or None for the ~284-byte ones that carry only their envelope."""
    if not any(payload.get(key) for key in payload if key.endswith('Metrics')):
        return None
    launch = payload.get('applicationLaunchMetrics')
    row = {
        't': t, 'build': build, 'period': str(payload.get('timeStampBegin') or '')[:10],
        'peak_memory_mib': to_mib(_dig(payload, 'memoryMetrics', 'peakMemoryUsage')),
        'suspended_memory_mib': to_mib(_dig(payload, 'memoryMetrics', 'averageSuspendedMemory', 'averageValue')),
        'exits': _exits(payload),
        'launch': _histogram_summary(_dig(launch, 'histogrammedTimeToFirstDrawKey')),
        'resume': _histogram_summary(_dig(launch, 'histogrammedResumeTime')),
        'hangs': _histogram_summary(_dig(payload, 'applicationResponsivenessMetrics', 'histogrammedAppHangTime')),
        'hitch_ratio_ms_per_s': ratio(_dig(payload, 'animationMetrics', 'hitchTimeRatio')),
        'scroll_hitch_ratio_ms_per_s': ratio(_dig(payload, 'animationMetrics', 'scrollHitchTimeRatio')),
        'logical_writes_mib': to_mib(_dig(payload, 'diskIOMetrics', 'cumulativeLogicalWrites')),
    }
    return {key: round(value, 1) if isinstance(value, float) and key != 't' else value for key, value in row.items()}


def _hottest_path(frames: list) -> list[dict]:
    """The heaviest branch, outermost first, from a nested tree or the depth-less list the app stores.

    The app flattens depth-first with the heaviest child first, so a flat path ends where the sample
    count rises again (the next branch) or at the system call the samples were taken in.
    """
    path = []
    if len(frames) == 1 or any(frame.get('subFrames') for frame in frames):
        while frames:
            frame = max(frames, key=lambda item: item.get('sampleCount') or 0)
            path.append(frame)
            frames = frame.get('subFrames') or []
        return path
    for frame in frames:
        if path and (frame.get('sampleCount') or 0) > (path[-1].get('sampleCount') or 0):
            break
        path.append(frame)
        if frame.get('binaryName') == KERNEL:
            break
    return path


def _stack_frames(tree) -> list[dict]:
    """The blamed stack, innermost frame first."""
    stacks = [stack for stack in _dig(tree, 'callStacks') or () if isinstance(stack, dict)]
    if not stacks:
        return []
    stack = next((stack for stack in stacks if stack.get('threadAttributed')), stacks[0])
    frames = [frame for frame in stack.get('callStackRootFrames') or () if isinstance(frame, dict)]
    if not tree.get('callStackPerThread'):
        return _hottest_path(frames)[::-1]
    flat = []
    while frames:  # a crashed thread is one chain, already innermost first
        flat += frames
        frames = frames[-1].get('subFrames') or []
    return flat


def stack_signature(tree) -> str:
    """A stack identity that survives ASLR, a rebuild and an iOS update.

    Load addresses are random and a rebuild moves the whole text segment (74,216 bytes between
    2026122201 and 2026122301), so absolute offsets never match. What does: the system libraries
    above our code, and the distances between neighbouring app frames of one source file.
    """
    libraries: list[str] = []
    offsets: list[int] = []
    for frame in _stack_frames(tree):
        name = str(frame.get('binaryName') or '?')
        if APP_BINARY.match(name):
            offset = int(frame.get('offsetIntoBinaryTextSegment') or 0)
            if offsets and abs(offset - offsets[-1]) > NEAR_BYTES or len(offsets) > MAX_APP_DELTAS:
                break
            offsets.append(offset)
        elif offsets:
            break
        elif len(libraries) < MAX_SYSTEM_FRAMES and (not libraries or libraries[-1] != name):
            libraries.append(name)
    if not libraries and not offsets:
        return 'no-stack'
    system = '>'.join(name.removesuffix('.dylib') for name in libraries)
    if not offsets:
        return system
    deltas = ','.join(f'{after - before:+d}' for before, after in itertools.pairwise(offsets))
    return f'{system}>app[{deltas}]'


def _crash_reason(meta: dict) -> str:
    return (f"exc{meta.get('exceptionType', '-')}.{meta.get('exceptionCode', '-')}"
            f":sig{meta.get('signal', '-')}:{meta.get('hermex_termination_code') or '-'}")


def _diagnostics(payload: dict, fallback_build: str, t: float) -> Iterator[Diagnostic]:
    outer = payload.get('metaData') or {}
    for key, kind in DIAGNOSTICS.items():
        for entry in payload.get(key) or ():
            meta = entry.get('diagnosticMetaData') or entry.get('metaData') or outer
            reason = _crash_reason(meta) if kind == 'crash' else ''
            amounts = {}
            for source, (name, units) in _DIAGNOSTIC_AMOUNTS.items():
                amount = _scaled(meta.get(source, entry.get(source)), units)
                if amount is not None:
                    amounts[name] = round(amount / 1e6 if units is _BYTES else amount, 1)
            stack = stack_signature(entry.get('callStackTree') or {})
            yield Diagnostic(t, str(meta.get('appBuildVersion') or fallback_build), kind,
                             ':'.join(part for part in (kind, reason, stack) if part), reason, amounts,
                             meta.get('lowPowerModeEnabled'), str(meta.get('osVersion') or ''),
                             str(meta.get('appVersion') or ''))
        # An oversized payload arrives as counts only (hermex_summary); the event still happened.
        for _ in range(_dig(payload, 'counts', key) or 0):
            yield Diagnostic(t, str(outer.get('appBuildVersion') or fallback_build), kind,
                             f'{kind}:payload-too-large', '', {}, None, '', '')


def parse_metrickit(batches) -> tuple[list[dict], list[Diagnostic], int]:
    """``(daily metric rows, diagnostics, empty payloads skipped)``, each under the build that produced it."""
    metrics, diagnostics, empty = [], [], 0
    seen = set()
    for batch in batches:
        for event in batch['events']:
            if event.get('kind') != 'metrickit' or not isinstance(event.get('payload'), dict):
                continue
            payload, t = event['payload'], event['t'] / 1000
            fallback = str(batch.get('app_build'))
            found = list(_diagnostics(payload, fallback, t))
            row = _metric_row(payload, str(_dig(payload, 'metaData', 'appBuildVersion') or fallback), t)
            identity = json.dumps(payload, sort_keys=True)
            if not found and row is None:
                empty += 1
            elif identity not in seen:  # MetricKit redelivers a payload it was not sure we took
                seen.add(identity)
                diagnostics += found
                metrics += [row] if row else []
    return metrics, diagnostics, empty


# ---------------------------------------------------------------- server logs

# Anchored, so a log line quoted inside tool output is not taken for one. journald puts "host unit[pid]: " first.
LOG_LINE = re.compile(r'(?:[^\[]{0,80}\[\d+\]: )?'
                      r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) ([A-Z]+) (?:\[[^\]]*\] )?([\w.\-]+): ?(.*)')
_SIGNAL_LOGGER = ('hermes_cli.web_server', 'tui_gateway.compute_host')
_GC = re.compile(r'gc pause role=(\w+) pid=(\d+) trigger=(\w+) generation=(\d) duration_ms=([\d.]+)'
                 r'.*? collected=(\d+) uncollectable=(\d+)')
_LAG = re.compile(r'event loop lag ([\d.]+)s \(.*?; (\d+) events in last [\d.]+s, max ([\d.]+)s\)')
_STALL = re.compile(r'event loop stalled ([\d.]+)s')
_WATCHDOG = re.compile(r'event loop watchdog \((\w+)\) blocked ([\d.]+)s')
_GC_TAG = re.compile(r'\bgc_overlap=(true|false)\b')
_STACK = re.compile(r'\bstack=(.*?)(?: gc_overlap=\w+)?\s*$')
_FRAME = re.compile(r'(\S+?):(?:\d+|None)\((.*)\)$')
_ROTATION = re.compile(r'\.(\d+)$')
GC_MATCH_S = 2.0


class LogSource(NamedTuple):
    path: Path
    role: str = 'gateway'  # for the lines that do not name their own


class RouteSummary(NamedTuple):
    t: float
    role: str
    rows: list


class GcPause(NamedTuple):
    t: float
    role: str
    pid: int
    trigger: str
    generation: int
    duration_ms: float
    collected: int
    uncollectable: int


class LoopLag(NamedTuple):
    t: float
    role: str
    lag_s: float
    events: int
    max_s: float


class LoopBlock(NamedTuple):
    t: float
    role: str
    blocked_s: float
    signature: str
    gc_overlap: bool
    cause: str  # 'gc' | 'idle' | 'code'


@dataclass
class ServerSignals:
    routes: list[RouteSummary] = field(default_factory=list)
    gc: list[GcPause] = field(default_factory=list)
    lag: list[LoopLag] = field(default_factory=list)
    blocks: list[LoopBlock] = field(default_factory=list)
    files: dict[str, Counter] = field(default_factory=dict)  # path -> lines taken, by stream
    file_days: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


def rotated(path: Path, since: float = 0.0) -> list[Path]:
    """A log and its ``.1``, ``.2``… rotations, oldest first, without those last written before ``since``."""
    found = [(0, path)] if path.is_file() else []
    if path.parent.is_dir():
        for sibling in path.parent.glob(f'{path.name}.*'):
            match = _ROTATION.search(sibling.name)
            if match and sibling.name == f'{path.name}{match[0]}' and sibling.is_file():
                found.append((int(match[1]), sibling))
    return [item for _index, item in sorted(found, reverse=True) if item.stat().st_mtime >= since]


@functools.lru_cache(maxsize=4096)
def _minute(stamp: str) -> float:
    return dt.datetime.strptime(stamp, '%Y-%m-%d %H:%M').timestamp()


def log_time(stamp: str, millis: str) -> float:
    """Server logs carry the box's local wall time."""
    return _minute(stamp[:16]) + int(stamp[17:19]) + int(millis) / 1000


def _signal_lines(source: LogSource, start: float, end: float) -> Iterator[tuple[float, str]]:
    # Local time sorts as text (an hour's slack covers a clock change), which skips most of a
    # fortnight of log without parsing it.
    low = dt.datetime.fromtimestamp(start - 3600).strftime('%Y-%m-%d %H:%M:%S')
    high = dt.datetime.fromtimestamp(end + 3600).strftime('%Y-%m-%d %H:%M:%S')
    try:
        handle = open(source.path, encoding='utf-8-sig', errors='replace')
    except OSError:
        return
    with handle:
        for raw in handle:
            if 'route_metrics [' not in raw and 'gc pause role=' not in raw and 'event loop ' not in raw:
                continue
            match = LOG_LINE.match(raw)
            # Other loggers can quote these messages; only the one that measures counts.
            if not match or not match[4].startswith(_SIGNAL_LOGGER) or not low <= match[1] <= high:
                continue
            ts = log_time(match[1], match[2])
            if start <= ts < end:
                yield ts, match[5]


def load_server_signals(sources: Iterable[LogSource], start: float, end: float) -> ServerSignals:
    """All four signal streams in ``[start, end)``. ``errors.log`` repeats ``agent.log``'s warnings: once each."""
    signals, blocks, seen = ServerSignals(), [], set()
    for source in sources:
        name = str(source.path)
        if source.path.is_file():
            signals.files[name] = Counter()
        for ts, message in _signal_lines(source, start, end):
            identity = (round(ts, 3), message)
            stream = None if identity in seen else _take(signals, blocks, ts, message, source.role)
            seen.add(identity)
            if stream:
                signals.files[name][stream] += 1
                signals.file_days[name].add(day_of(ts))
    for stream in (signals.routes, signals.gc, signals.lag, blocks):
        stream.sort(key=lambda item: item[0])
    signals.blocks = _classify_blocks(blocks, signals.gc)
    return signals


def _take(signals: ServerSignals, blocks: list, ts: float, message: str, role: str) -> str | None:
    """File one line under its stream and name the stream; None when the line is not a signal after all."""
    if message.startswith('route_metrics ['):
        try:
            rows = json.loads(message[len('route_metrics '):])
        except ValueError:
            return None
        by_role = defaultdict(list)
        for row in rows:
            if isinstance(row, dict) and len(row.get('label') or ()) >= 5:
                by_role[row.get('role') or role].append(row)
        signals.routes += [RouteSummary(ts, name, kept) for name, kept in by_role.items()]
        return 'route_metrics'
    if match := _GC.match(message):
        signals.gc.append(GcPause(ts, match[1], int(match[2]), match[3], int(match[4]), float(match[5]),
                                  int(match[6]), int(match[7])))
        return 'gc_pause'
    if match := _LAG.match(message):
        signals.lag.append(LoopLag(ts, role, float(match[1]), int(match[2]), float(match[3])))
        return 'loop_lag'
    if match := _STALL.match(message):
        signals.lag.append(LoopLag(ts, role, float(match[1]), 1, float(match[1])))
        return 'loop_lag'
    if match := _WATCHDOG.match(message):
        tag, stack = _GC_TAG.search(message), _STACK.search(message)
        blocks.append((ts, match[1], float(match[2]), stack[1] if stack else '', tag and tag[1] == 'true'))
        return 'loop_block'
    return None


_ASYNCIO_FILES = frozenset({'base_events', 'selector_events', 'unix_events', 'runners', 'events', 'tasks', 'futures',
                            'streams', 'sslproto', 'locks'})
_LOOP_DISPATCH = frozenset({('base_events.py', '_run_once'), ('events.py', '_run')})


def _is_stdlib(file: str) -> bool:
    stem = file.removesuffix('.py')
    return file.startswith('<frozen') or stem in sys.stdlib_module_names or stem in _ASYNCIO_FILES


def block_signature(stack: str) -> tuple[str, str]:
    """``(signature, innermost frame)`` of a watchdog stack; no signature when no code is to blame.

    One frame per file run and no line numbers: the sample lands on a different leaf each time, and
    every release moves the lines. Frames above the loop's dispatcher only say how the process started.
    """
    frames = [match.groups() for part in stack.split(' -> ') if (match := _FRAME.search(part.strip()))]
    leaf = f'{frames[-1][0]}:{frames[-1][1]}' if frames else ''
    dispatched = max((index for index, frame in enumerate(frames) if frame in _LOOP_DISPATCH), default=-1)
    ours = [frame for frame in frames[dispatched + 1:] if not _is_stdlib(frame[0])]
    if not ours and dispatched < 0:
        ours = frames
    runs = [frame for index, frame in enumerate(ours) if index == 0 or ours[index - 1][0] != frame[0]]
    return ' > '.join(f'{file}:{name}' for file, name in runs[-4:]), leaf


def _classify_blocks(blocks: list, pauses: list[GcPause]) -> list[LoopBlock]:
    """Say whether each block was a collection, an idle loop starved of the GIL, or code to fix."""
    by_role = defaultdict(list)
    for pause in pauses:
        by_role[pause.role].append(pause)
    ends = {role: [pause.t for pause in rows] for role, rows in by_role.items()}
    found = []
    for ts, role, blocked_s, stack, tagged in blocks:
        overlap = tagged
        if overlap is None:  # older releases do not tag
            rows, first = by_role.get(role, []), bisect_left(ends.get(role, []), ts - blocked_s - GC_MATCH_S)
            overlap = any(pause.t - pause.duration_ms / 1000 <= ts + GC_MATCH_S for pause in rows[first:first + 1])
        signature, leaf = block_signature(stack)
        cause = ('gc' if overlap or leaf.endswith(':_on_gc') else
                 'idle' if leaf.startswith('selectors.py:select') or not signature else 'code')
        found.append(LoopBlock(ts, role, blocked_s, signature, bool(overlap), cause))
    return found


_RELEASE = re.compile(r'/releases/[A-Za-z]+-\d{8}-([0-9a-f]{7,40})')


class ServerBuilds:
    """Which release the server ran at a given time, from the gateway's own start receipts.

    A build is ``<first start of that commit>-<commit>``: it sorts by age, and restarting or rolling
    back to an old release does not make it newer.
    """

    def __init__(self, receipts: Iterable[Path] = ()):
        starts = []
        for path in receipts:
            starts += self._starts(path)
        starts.sort()
        first: dict[str, float] = {}
        for ts, commit in starts:
            if commit:
                first.setdefault(commit, ts)
        self._times = [ts for ts, _commit in starts]
        self._builds = [f'{dt.datetime.fromtimestamp(first[commit], dt.UTC):%Y%m%d%H%M%S}-{commit[:7]}'
                        if commit else UNKNOWN_BUILD for _ts, commit in starts]

    @staticmethod
    def _starts(path: Path) -> list[tuple[float, str]]:
        rows = []
        try:
            lines = path.read_text(encoding='utf-8-sig', errors='replace').splitlines()
        except OSError:
            return rows
        for line in lines:
            if '"gateway.start"' not in line:
                continue
            try:
                record = json.loads(line)
                ts = dt.datetime.fromisoformat(record['ts']).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            match = _RELEASE.search(' '.join(map(str, record.get('argv') or ())))
            rows.append((ts, match[1] if match else ''))
        return rows

    def at(self, ts: float) -> str:
        index = bisect_right(self._times, ts) - 1
        return self._builds[index] if index >= 0 else UNKNOWN_BUILD


LOADS = ('low', 'medium', 'high')


class ServerLoad:
    """Five-minute demand buckets from ``route_metrics`` request counts, and nothing else.

    The server also files its own loop lag as a ``loop`` row in the same summaries; counting it would
    let a stalling server look busy.
    """

    def __init__(self, routes: Iterable[RouteSummary]):
        self.requests, self.routes = Counter(), defaultdict(set)
        self.covered: dict[str, set[int]] = defaultdict(set)
        for summary in routes:
            window = int(summary.t // WINDOW_S)
            self.covered[summary.role].add(window)
            for row in summary.rows:
                if row['label'][0] in ('http', 'rpc', 'other'):
                    self.requests[window] += row.get('count', 0)
                    self.routes[window].add(tuple(row['label'][:2]))
        self._windows = set().union(*self.covered.values())

    def rpm(self, start: float, end: float | None = None) -> float | None:
        windows = range(int(start // WINDOW_S), int((start if end is None else end) // WINDOW_S) + 1)
        known = [window for window in windows if window in self._windows]
        return sum(self.requests[window] for window in known) / len(known) / (WINDOW_S / 60) if known else None

    def bucket(self, start: float, end: float | None = None) -> str:
        rate = self.rpm(start, end)
        if rate is None:
            return 'unknown'
        return 'low' if rate < 20 else 'medium' if rate <= 100 else 'high'

    def summary(self, start: float, end: float) -> dict:
        windows = [window for window in self._windows if start <= window * WINDOW_S < end]
        return {
            'windows': dict(Counter(self.bucket(window * WINDOW_S) for window in windows)),
            'uncovered_windows': int((end - start) // WINDOW_S) - len(windows),
            'peak_rpm': round(max((self.requests[w] for w in windows), default=0) / (WINDOW_S / 60), 1),
            'peak_active_routes': max((len(self.routes[w]) for w in windows), default=0)}


# ----------------------------------------------------------------- statistics

@functools.lru_cache(maxsize=512)
def _u_ways(m: int, n: int) -> tuple[int, ...]:
    """How many of the C(m+n, m) orderings give each value of U (Gaussian binomial coefficients)."""
    ways = [1] + [0] * (m * n)
    for i in range(1, m + 1):
        for u in range(m * n, n + i - 1, -1):
            ways[u] -= ways[u - n - i]
        for u in range(i, m * n + 1):
            ways[u] += ways[u - i]
    return tuple(ways)


def mann_whitney_greater(candidate, baseline) -> float:
    """One-sided p-value that ``candidate`` runs higher than ``baseline``.

    Exact when there are no ties and both sides are small; otherwise the normal approximation with
    tie and continuity corrections.
    """
    m, n = len(candidate), len(baseline)
    if not m or not n:
        return 1.0
    ordered = sorted([(value, 1) for value in candidate] + [(value, 0) for value in baseline])
    rank_sum, tie_term, index = 0.0, 0, 0
    while index < len(ordered):
        stop = index
        while stop < len(ordered) and ordered[stop][0] == ordered[index][0]:
            stop += 1
        size = stop - index
        rank_sum += (index + stop + 1) / 2 * sum(mine for _value, mine in ordered[index:stop])
        tie_term += size**3 - size
        index = stop
    u = rank_sum - m * (m + 1) / 2
    if not tie_term and max(m, n) <= 40:
        ways = _u_ways(m, n)
        return sum(ways[round(u):]) / sum(ways)
    total = m + n
    variance = m * n / 12 * (total + 1 - tie_term / (total * (total - 1)))
    if variance <= 0:
        return 1.0
    return .5 * math.erfc((u - m * n / 2 - .5) / math.sqrt(2 * variance))


# --------------------------------------------------------------- observations

class Sample(NamedTuple):
    t: float
    day: str
    build: str
    load: str
    value: float


class Key(NamedTuple):
    surface: str
    signature: str
    mode: str  # 'full' | 'lightweight' | 'any' (kept alike in both) | 'server'


class Windows:
    """Half-open ``[start, end)`` spans of epoch seconds, merged where they touch."""

    def __init__(self, spans: Iterable[tuple[float, float]] = ()):
        self.spans: list[tuple[float, float]] = []
        for start, end in sorted((start, end) for start, end in spans if end > start):
            if self.spans and start <= self.spans[-1][1]:
                self.spans[-1] = (self.spans[-1][0], max(end, self.spans[-1][1]))
            else:
                self.spans.append((start, end))
        self._starts = [start for start, _end in self.spans]

    def __bool__(self) -> bool:
        return bool(self.spans)

    def __contains__(self, t: float) -> bool:
        index = bisect_right(self._starts, t) - 1
        return index >= 0 and t < self.spans[index][1]

    def hours(self, low: float, high: float) -> float:
        return sum(max(0.0, min(end, high) - max(start, low)) for start, end in self.spans) / 3600


def read_windows(path: Path) -> Windows:
    """``{"windows": [[start, end], ...]}`` in epoch seconds. Anything else raises ``ValueError``."""
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    rows = data.get('windows') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(
            isinstance(row, list) and len(row) == 2
            and all(isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) for t in row)
            for row in rows):
        raise ValueError(f'{path} is not a list of [start, end] windows')
    return Windows((start, end) for start, end in rows)


def waits_on_host(key: Key) -> bool:
    """Whether a CPU-starved host could have caused this. Crashes, hitches and the app's own errors
    happen on the phone and count at any hour."""
    if key.surface == 'client_error':
        return not key.signature.startswith('error · app ·')
    return key.mode == 'server' or key.surface in ('client_span', 'client_http', 'client_rpc')


@dataclass
class Observations:
    samples: dict[Key, list[Sample]] = field(default_factory=lambda: defaultdict(list))
    exposure: dict[str, list[Sample]] = field(default_factory=lambda: defaultdict(list))
    excluded: Windows = field(default_factory=lambda: Windows())

    def series(self, key: Key) -> Series:
        stream = f"{key.surface}:{key.signature.split(':')[0]}" if key.mode == 'server' else 'sessions'
        samples, exposure = self.samples.get(key, []), self.exposure.get(stream, [])
        if self.excluded and waits_on_host(key):
            # Both sides go: exposure kept without its samples would read as quiet, healthy hours.
            samples = [s for s in samples if s.t not in self.excluded]
            exposure = [s for s in exposure if s.t not in self.excluded]
        return Series(samples, exposure)


class ClientObserver:
    """Turns recorder events into samples, never mixing what Full and Light record differently."""

    def __init__(self, observations: Observations, load: ServerLoad):
        self.obs, self.load = observations, load
        self._handlers = {'span': self._span, 'http': self._request, 'rpc': self._request,
                          'session_summary': self._summary, 'lifecycle': self._lifecycle, 'error': self._error}

    def take(self, batches) -> None:
        for batch in batches:
            build, mode = str(batch.get('app_build')), batch['_mode']
            for event in batch['events']:
                handler = self._handlers.get(event.get('kind'))
                if handler:
                    handler(event, build, mode)

    def _add(self, key: Key, event: dict, build: str, value: float, since: float = 0.0) -> None:
        t = event['t'] / 1000
        self.obs.samples[key].append(Sample(t, day_of(t), build, self.load.bucket(t - since, t), value))

    def _span(self, event, build, mode) -> None:
        # ScrollInteraction's ms is how long the finger moved, not a latency.
        if event.get('outcome') == 'ok' and event.get('name') != 'ScrollInteraction':
            self._add(Key('client_span', event['name'], mode), event, build, event.get('ms', 0))

    def _request(self, event, build, mode) -> None:
        self._error(event, build, mode)
        if mode != 'full' or event.get('outcome') != 'ok' or (event.get('status') or 0) >= 400:
            return  # Light keeps only slow requests: as latencies they would always look like a regression
        name = event.get('method') if event['kind'] == 'rpc' else event.get('route')
        self._add(Key(f"client_{event['kind']}", normalize(name), mode), event, build, event.get('ms', 0))

    def _summary(self, event, build, mode) -> None:
        since = event.get('duration_s') or 0
        hitch = _hitch_ratio(event)
        if hitch is not None:
            self._add(Key('client_hitch', 'session_hitch_ratio', mode), event, build, hitch, since)
        if mode != 'lightweight':
            return  # the raw rows are all there
        for field_name, surface in (('http_routes', 'client_http'), ('rpc_methods', 'client_rpc'),
                                    ('spans', 'client_span')):
            for name, bucket in (event.get(field_name) or {}).items():
                # Light still sends every headline span itself, and those rows carry their outcome;
                # the summary's percentile mixes abandoned ones in.
                if bucket.get('p50_ms') is not None and not (surface == 'client_span' and name in HEADLINE_SPANS):
                    self._add(Key(surface, normalize(name) if surface != 'client_span' else name, mode),
                              event, build, bucket['p50_ms'], since)

    def _lifecycle(self, event, build, _mode) -> None:
        if event.get('state') == 'foreground':
            t = event['t'] / 1000
            self.obs.exposure['sessions'].append(Sample(t, day_of(t), build, self.load.bucket(t), 1))

    def _error(self, event, build, _mode) -> None:
        signature = event_signature(event)
        if signature and signature[3:4] != (HITCH,):  # hitches alert on the session ratio instead
            self._add(Key('client_error', ' · '.join(map(str, signature)), 'any'), event, build, 1)


def observe_metrickit(obs: Observations, metrics: list[dict], diagnostics: list[Diagnostic]) -> None:
    def add(surface, signature, t, build, value):
        obs.samples[Key(surface, signature, 'any')].append(Sample(t, day_of(t), build, 'unknown', value))

    for row in metrics:
        if row['peak_memory_mib'] is not None:
            add('metrickit_peak_memory', 'daily_peak_memory', row['t'], row['build'], row['peak_memory_mib'])
        for reason, count in row['exits'].items():
            if reason not in _EXPECTED_EXITS:
                add('metrickit_exit', reason, row['t'], row['build'], count)
    for item in diagnostics:
        if item.type == 'disk_write' and item.amounts.get('writes_mb', DISK_WRITE_MB) < DISK_WRITE_MB:
            continue
        add(f'metrickit_{item.type}', item.signature, item.t, item.build, 1)


ANY_STACK = 'any_stack'
# A stalled loop is caught on a different line each time: 2026-12-25 was one bad day and 190 stacks.
MAX_STACKS = 5


def observe_server(obs: Observations, signals: ServerSignals, load: ServerLoad, builds: ServerBuilds) -> None:
    def sample(t, value):
        return Sample(t, day_of(t), builds.at(t), load.bucket(t), value)

    first_line: dict[tuple[str, str], float] = {}
    for stream, rows in (('server_gc', signals.gc), ('server_loop_lag', signals.lag),
                         ('server_blocking', signals.blocks)):
        for row in rows:
            first_line.setdefault((stream, row.role), row.t)
    for pause in signals.gc:
        if pause.generation == 2:
            key = Key('server_gc', f'{pause.role}:gen2_pause', 'server')
            obs.samples[key].append(sample(pause.t, pause.duration_ms))
    for lag in signals.lag:
        if max(lag.lag_s, lag.max_s) > LAG_S:
            obs.samples[Key('server_loop_lag', f'{lag.role}:lag_over_1s', 'server')].append(sample(lag.t, 1))
    for block in signals.blocks:
        if block.cause == 'code':
            for signature in (block.signature, ANY_STACK):
                obs.samples[Key('server_blocking', f'{block.role}:{signature}', 'server')].append(sample(block.t, 1))
    # Hours before a stream's first line are hours nobody was measuring, not hours without a problem.
    for (stream, role), since in first_line.items():
        obs.exposure[f'{stream}:{role}'] = [
            sample(window * WINDOW_S, WINDOW_S / 3600)
            for window in sorted(load.covered[role]) if (window + 1) * WINDOW_S > since]


# ----------------------------------------------------------------- comparator

POOL = 40
RECOVERY_TOLERANCE = 1.10


def _in_load(sample: Sample, load: str) -> bool:
    """``any`` ignores load, ``all`` is every *known* load, otherwise exactly one bucket."""
    return load == 'any' or (sample.load != 'unknown' if load == 'all' else sample.load == load)


def thin(samples: list[Sample], limit: int = POOL) -> list[float]:
    """Evenly spaced values. The last 40 in a row would be one network and one mood; 40 across the
    period are closer to the independent samples the test assumes."""
    if len(samples) <= limit:
        return [sample.value for sample in samples]
    return [samples[index * len(samples) // limit].value for index in range(limit)]


class Series:
    """One signature's samples and the exposure they are rated against."""

    def __init__(self, samples: Iterable[Sample], exposure: Iterable[Sample]):
        self.samples, self.exposure = sorted(samples), sorted(exposure)

    @functools.cached_property
    def windows(self) -> Series:
        """The same signature with one median per five minutes and build.

        Requests come in bursts that share one network and one moment on the server, so counting each
        as its own sample makes a rank test far too sure: over nine ordinary days (2026-12-13 to 21)
        that flagged 34 of 820 build comparisons (4.1%), against 3 of 461 (0.7%) counted this way.
        """
        groups = defaultdict(list)
        for sample in self.samples:
            groups[int(sample.t // WINDOW_S), sample.build, sample.day, sample.load].append(sample.value)
        return Series([Sample(window * WINDOW_S, day, build, load, statistics.median(values))
                       for (window, build, day, load), values in groups.items()], self.exposure)

    def on(self, build: str, day: str, load: str) -> list[Sample]:
        return [s for s in self.samples if s.build == build and s.day == day and _in_load(s, load)]

    def after(self, build: str, load: str) -> list[Sample]:
        return [s for s in self.samples if newer(s.build, build) and _in_load(s, load)]

    def pool(self, usable: Callable[[str], bool], load: str) -> list[Sample]:
        """Recent earlier builds, newest first, until there are enough samples and at least two builds."""
        by_build = defaultdict(list)
        for sample in self.samples:
            if usable(sample.build) and _in_load(sample, load):
                by_build[sample.build].append(sample)
        picked: list[Sample] = []
        for count, build in enumerate(sorted(by_build, key=build_key, reverse=True)):
            if count >= 2 and len(picked) >= POOL:
                break
            picked += by_build[build]
        return sorted(picked)

    @staticmethod
    def builds(samples: Iterable[Sample]) -> list[str]:
        return sorted({s.build for s in samples}, key=build_key)

    def exposed(self, keep: Callable[[Sample], bool], load: str) -> float:
        return sum(s.value for s in self.exposure if keep(s) and _in_load(s, load))


def baseline_filter(item: dict | None, build: str) -> Callable[[str], bool]:
    """Earlier builds that are fair to compare with: never the ones a ledger item says regressed.

    Without this a regression becomes its own baseline on the next build and confirms nothing.
    """
    if item is None:
        return lambda other: newer(build, other)
    first, last = item['opened_build'], item['last_seen_build']
    if item['state'] == 'recovered':
        return lambda other: newer(build, other) and not build_key(first) <= build_key(other) <= build_key(last)
    return lambda other: newer(build, other) and newer(first, other)


def frozen(item: dict | None, check_id: str) -> dict | None:
    if item is None or item['state'] == 'recovered':
        return None
    return item['baseline_stats'].get(check_id)


@dataclass(frozen=True)
class Verdict:
    """One check on one build and load bucket."""
    check: str
    load: str
    breached: bool
    severe: bool
    thresholds: dict
    baseline: dict
    observed: dict

    @property
    def id(self) -> str:
        return f'{self.check}:{self.load}'

    def criterion(self) -> dict:
        return {'id': self.id, 'check': self.check, 'load_bucket': self.load, **self.thresholds}


def _by_load(judge: Callable[[str], Verdict | None]) -> list[Verdict]:
    """Each matched load bucket; every known load together only when none has enough samples."""
    matched = [verdict for load in LOADS if (verdict := judge(load))]
    fallback = None if matched else judge('all')
    return matched or ([fallback] if fallback else [])


@dataclass(frozen=True)
class MedianShift:
    """Build-over-build latency: a median that moved enough to feel, and Mann-Whitney agrees.

    Every ``n`` counts five-minute windows, not requests (``Series.windows``).
    """
    min_delta: float = 30.0
    unit: str = 'ms'
    min_ratio: float = 1.20
    alpha: float = .01
    n_base: int = 10
    n_candidate: int = 8

    def judge(self, series: Series, build: str, day: str, item: dict | None) -> list[Verdict]:
        return _by_load(lambda load: self._judge(series.windows, build, day, item, load))

    def _judge(self, series, build, day, item, load) -> Verdict | None:
        candidate = thin(series.on(build, day, load))
        if len(candidate) < self.n_candidate:
            return None
        held = frozen(item, f'median_shift:{load}')
        pool = [] if held else series.pool(baseline_filter(item, build), load)
        base = held['samples'] if held else thin(pool)
        if len(base) < (self.n_base if load == 'all' else 8):
            return None
        if len(base) < self.n_base:
            return Verdict('median_shift', load, False, False, {}, {'n': len(base)}, {'n': len(candidate)})
        before, after = statistics.median(base), statistics.median(candidate)
        moved = after >= before * self.min_ratio and after - before >= self.min_delta
        p = mann_whitney_greater(candidate, base)
        return Verdict(
            'median_shift', load, moved and p < self.alpha, False,
            {'unit': self.unit, 'min_ratio': self.min_ratio, 'min_delta': self.min_delta, 'alpha': self.alpha,
             'recover_at_most': round(before * RECOVERY_TOLERANCE, 3), 'recover_n': self.n_candidate},
            held or {'n': len(base), 'median': before, 'p95': quantile(base, .95), 'samples': base,
                     'builds': Series.builds(pool)},
            {'n': len(candidate), 'median': after, 'p95': quantile(candidate, .95), 'p_value': float(f'{p:.3g}')})

    @staticmethod
    def recovered(criterion: dict, series: Series, item: dict) -> dict | str:
        found = series.windows.after(item['last_seen_build'], criterion['load_bucket'])
        if len(found) < criterion['recover_n']:
            return f"{len(found)} of {criterion['recover_n']} five-minute windows from a newer build"
        median = statistics.median(s.value for s in found)
        if median > criterion['recover_at_most']:
            return f"median {median:g} is still over {criterion['recover_at_most']:g}"
        return _proof(found, median=median)


@dataclass(frozen=True)
class Ceiling:
    """An absolute limit on a quantile, judged on every sample whatever the load."""
    limit: float
    q: float
    unit: str
    n_candidate: int
    recover_n: int

    def judge(self, series: Series, build: str, day: str, _item: dict | None) -> list[Verdict]:
        values = [s.value for s in series.on(build, day, 'any')]
        if len(values) < self.n_candidate:
            return []
        value = quantile(values, self.q)
        return [Verdict('ceiling', 'any', value > self.limit, False,
                        {'unit': self.unit, 'quantile': self.q, 'limit': self.limit, 'recover_n': self.recover_n},
                        {'limit': self.limit}, {'n': len(values), 'value': value, 'max': max(values)})]

    @staticmethod
    def recovered(criterion: dict, series: Series, item: dict) -> dict | str:
        found = series.after(item['last_seen_build'], criterion['load_bucket'])
        if len(found) < criterion['recover_n']:
            return f"{len(found)} of {criterion['recover_n']} samples from a newer build"
        value = quantile([s.value for s in found], criterion['quantile'])
        if value > criterion['limit']:
            return f"{value:g} is still over {criterion['limit']:g}"
        return _proof(found, value=value)


@dataclass(frozen=True)
class PauseTail:
    """Full garbage collections: a p95 that jumped, or one that is simply too long."""
    n: int = 5
    min_p95: float = 200.0
    min_ratio: float = 1.25
    min_delta: float = 50.0
    sustained: float = 300.0
    severe_ratio: float = 2.0
    expected_pauses: float = 10.0

    def judge(self, series: Series, build: str, day: str, item: dict | None) -> list[Verdict]:
        found = [self._judge(series, build, day, item, load) for load in LOADS]
        if not any(found):
            found = [self._judge(series, build, day, item, 'all')]
        return [verdict for verdicts in found for verdict in verdicts]

    def _judge(self, series, build, day, item, load) -> list[Verdict]:
        candidate = [s.value for s in series.on(build, day, load)]
        if len(candidate) < self.n:
            return []
        p95 = quantile(candidate, .95)
        hours = max(series.exposed(lambda s: s.build == build and s.day == day, load), WINDOW_S / 3600)
        observed = {'n': len(candidate), 'median': statistics.median(candidate), 'p95': p95, 'max': max(candidate),
                    'per_hour': round(len(candidate) / hours, 2)}
        # Pauses under 50 ms are never logged, so a cured build goes quiet: silence counts as recovery
        # only over enough served hours that the old rate would have produced this many.
        clean = {'unit': 'ms', 'recover_n': self.n,
                 'quiet_hours': round(min(24.0, max(1.0, self.expected_pauses * hours / len(candidate))), 2)}
        held = frozen(item, f'p95_shift:{load}')
        pool = [] if held else series.pool(baseline_filter(item, build), load)
        base = held['samples'] if held else thin(pool)
        verdicts = [Verdict('p95_limit', load, p95 >= self.sustained, p95 > self.severe_ratio * self.sustained,
                            clean | {'limit': self.sustained, 'recover_at_most': self.sustained},
                            {'limit': self.sustained}, observed)]
        if len(base) >= self.n:
            before = quantile(base, .95)
            jumped = (p95 >= self.min_p95 and p95 >= before * self.min_ratio and p95 - before >= self.min_delta)
            verdicts.append(Verdict(
                'p95_shift', load, jumped, jumped and p95 > self.severe_ratio * before,
                clean | {'min_p95': self.min_p95, 'min_ratio': self.min_ratio, 'min_delta': self.min_delta,
                         'recover_at_most': round(before * RECOVERY_TOLERANCE, 3)},
                held or {'n': len(base), 'median': statistics.median(base), 'p95': before, 'samples': base,
                         'builds': Series.builds(pool)}, observed))
        return verdicts

    @staticmethod
    def recovered(criterion: dict, series: Series, item: dict) -> dict | str:
        load, last = criterion['load_bucket'], item['last_seen_build']
        found = series.after(last, load)
        hours = series.exposed(lambda s: newer(s.build, last), load)
        if len(found) < criterion['recover_n'] and hours < criterion['quiet_hours']:
            return (f"{len(found)} of {criterion['recover_n']} pauses and {hours:.1f} of "
                    f"{criterion['quiet_hours']:g} served hours on a newer build")
        p95 = quantile([s.value for s in found], .95) if found else 0.0
        if p95 > criterion['recover_at_most'] or p95 >= criterion.get('limit', math.inf):
            return f"p95 {p95:g} ms is still over {criterion['recover_at_most']:g} ms"
        exposed = [s for s in series.exposure if newer(s.build, last) and _in_load(s, load)]
        return _proof(found or exposed, p95=p95, pauses=len(found), served_hours=round(hours, 2))


@dataclass(frozen=True)
class Occurrences:
    """Events per session or served hour: new, or at least twice as often as before."""
    min_count: int
    immediate: bool = False
    matched_load: bool = False
    unit: str = 'session'
    min_ratio: float = 2.0
    min_base_exposure: float = 20.0
    needs_history: bool = True
    clean: tuple[float, float] = (20.0, 200.0)
    clean_days: int = 1

    def judge(self, series: Series, build: str, day: str, item: dict | None) -> list[Verdict]:
        def judge(load):
            return self._judge(series, build, day, item, load)
        if self.matched_load:
            return _by_load(judge)
        verdict = judge('any')
        return [verdict] if verdict else []

    def _judge(self, series, build, day, item, load) -> Verdict | None:
        count = sum(s.value for s in series.on(build, day, load))
        if count < self.min_count:
            return None
        held = frozen(item, f'rate:{load}')
        usable = baseline_filter(item, build)
        before = held or {
            'count': sum(s.value for s in series.samples if usable(s.build) and _in_load(s, load)),
            'exposure': round(series.exposed(lambda s: usable(s.build), load), 2),
            'builds': Series.builds(s for s in series.exposure if usable(s.build) and _in_load(s, load))}
        if self.needs_history and before['exposure'] < self.min_base_exposure:
            return None
        # A crash can arrive from a build that was not opened that day; it still counts against one unit.
        exposure = max(series.exposed(lambda s: s.build == build and s.day == day, load), 1.0)
        rate, base_rate = count / exposure, before['count'] / max(before['exposure'], 1.0)
        breached = not before['count'] or rate >= base_rate * self.min_ratio
        low, high = self.clean
        return Verdict(
            'rate', load, breached, breached and self.immediate,
            {'unit': f'per {self.unit}', 'min_count': self.min_count, 'min_ratio': self.min_ratio,
             'recover_at_most': round(base_rate * RECOVERY_TOLERANCE, 6),
             # Three times the old gap between events: 95% sure the rate really dropped.
             'min_clean_exposure': round(min(high, max(low, 3 * exposure / count)), 2),
             'min_clean_days': self.clean_days},
            {**before, 'rate': round(base_rate, 6)},
            {'count': count, 'exposure': round(exposure, 2), 'rate': round(rate, 4)})

    @staticmethod
    def recovered(criterion: dict, series: Series, item: dict) -> dict | str:
        load, last = criterion['load_bucket'], item['last_seen_build']
        exposed = [s for s in series.exposure if newer(s.build, last) and _in_load(s, load)]
        total, days = sum(s.value for s in exposed), len({s.day for s in exposed})
        if total < criterion['min_clean_exposure'] or days < criterion['min_clean_days']:
            unit = criterion['unit'].removeprefix('per ')
            return (f"{total:.1f} of {criterion['min_clean_exposure']:g} clean {unit}s"
                    f" over {days} of {criterion['min_clean_days']} days on a newer build")
        count = sum(s.value for s in series.after(last, load))
        if count / total > criterion['recover_at_most']:
            return f'{count:g} more in {total:.1f} on a newer build'
        return _proof(exposed, count=count, exposure=round(total, 2), days=days)


def _proof(samples: list[Sample], **measured) -> dict:
    return {'builds': Series.builds(samples), 'n': len(samples),
            'last_evidence_at': iso(max(s.t for s in samples)), **measured}


# p90 budgets in ms, by span: the round 9 Success Criteria that a duration can judge.
SPAN_BUDGETS = {'LaunchInboxContent': 300, 'ResumeInboxContent': 250, 'ChatOpenContent': 150,
                'ComposerFocusToSettled': 450, 'TabFirstContent': 150}
_LATENCY = (MedianShift(),)
_DIAGNOSTIC = (Occurrences(1, needs_history=False, clean_days=2),)
_KILL = (Occurrences(1, immediate=True, needs_history=False, clean_days=2),)
_SERVER_RATE = (Occurrences(3, matched_load=True, unit='served hour', min_base_exposure=1.0, clean=(2.0, 24.0)),)
CHECKS: dict[str, tuple] = {
    'client_span': _LATENCY, 'client_http': _LATENCY, 'client_rpc': _LATENCY,
    'client_hitch': (MedianShift(min_delta=1.0, unit='ms/s'),),
    'client_error': (Occurrences(3),),
    'metrickit_crash': _KILL, 'metrickit_disk_write': _KILL,
    'metrickit_hang': _DIAGNOSTIC, 'metrickit_cpu': _DIAGNOSTIC, 'metrickit_launch': _DIAGNOSTIC,
    'metrickit_exit': _DIAGNOSTIC,
    'metrickit_peak_memory': (Ceiling(900, 1.0, 'MiB', n_candidate=1, recover_n=2),),
    'server_gc': (PauseTail(),),
    'server_loop_lag': _SERVER_RATE, 'server_blocking': _SERVER_RATE,
}
_RECOVERY = {'median_shift': MedianShift.recovered, 'ceiling': Ceiling.recovered, 'p95_shift': PauseTail.recovered,
             'p95_limit': PauseTail.recovered, 'rate': Occurrences.recovered}


def checks_for(key: Key) -> tuple:
    budget = SPAN_BUDGETS.get(key.signature) if key.surface == 'client_span' else None
    return CHECKS[key.surface] + ((Ceiling(budget, .9, 'ms', n_candidate=8, recover_n=8),) if budget else ())


@dataclass(frozen=True)
class Finding:
    """What one build did wrong on one day, for one signature."""
    key: Key
    day: str
    build: str
    t: float
    verdicts: tuple[Verdict, ...]

    @property
    def work_id(self) -> str:
        return work_id(self.key)

    @property
    def severe(self) -> bool:
        return any(verdict.severe for verdict in self.verdicts)

    @property
    def lead(self) -> Verdict:
        """The check to headline: a measured change says more than a crossed limit."""
        return min(self.verdicts, key=lambda v: (v.check in ('ceiling', 'p95_limit'), -v.observed.get('n', 0)))


def work_id(key: Key) -> str:
    return 'wrk:perf:' + hashlib.sha256('|'.join(key).encode()).hexdigest()[:12]


# --------------------------------------------------------------------- ledger

def fold_stack_floods(findings: list[Finding], tracked: Iterable[str]) -> list[Finding]:
    """One finding for a loop that blocks everywhere, instead of one per stack it was caught on.

    Up to ``MAX_STACKS`` stacks name the code to fix. More than that on one build is one problem, filed
    under ``ANY_STACK``. So is a loop that blocked too often on stacks too scattered to file any one of
    them. The total, once ``tracked``, keeps being updated on quieter days too."""
    def role(finding):
        return finding.build, finding.key.signature.split(':')[0]

    def is_total(finding):
        return finding.key.signature.endswith(f':{ANY_STACK}')

    blocking = [finding for finding in findings if finding.key.surface == 'server_blocking']
    totals = {role(finding) for finding in blocking if is_total(finding)}
    stacks = Counter(role(finding) for finding in blocking if not is_total(finding))
    # Without a total to stand in for them (no baseline yet), the stacks are all there is to file.
    flooded = {where for where, count in stacks.items() if count > MAX_STACKS and where in totals}
    tracked = set(tracked)
    return [finding for finding in findings if finding.key.surface != 'server_blocking' or (
        role(finding) in flooded or not stacks[role(finding)] or finding.work_id in tracked
        if is_total(finding) else role(finding) not in flooded)]


class LedgerError(RuntimeError):
    """The ledger exists but cannot be trusted; it is left exactly as it was."""


@contextlib.contextmanager
def _locked(path: Path) -> Generator[None]:
    if fcntl is None:
        raise LedgerError('the regression ledger needs POSIX file locks')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(f'{path}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


def read_ledger(path: Path) -> dict:
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return {'schema_version': LEDGER_SCHEMA, 'updated_at': None, 'items': {}}
    try:
        ledger = json.loads(text)
    except ValueError as error:
        raise LedgerError(f'{path} is not valid JSON') from error
    if not isinstance(ledger, dict) or ledger.get('schema_version') != LEDGER_SCHEMA \
            or not isinstance(ledger.get('items'), dict):
        raise LedgerError(f'{path} is not a {LEDGER_SCHEMA} ledger')
    return ledger


def write_private(path: Path, text: str) -> None:
    """Replace ``path`` in one step, 0600 (``mkstemp``'s mode); a reader sees the old file or the new one."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if hasattr(os, 'O_DIRECTORY'):
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        os.unlink(temporary)
        raise


def _rounded(value):
    """Statistics rounded for storage, so a rerun writes the same bytes."""
    if isinstance(value, float):
        return float(f'{value:.10g}')
    if isinstance(value, dict):
        return {key: _rounded(inner) for key, inner in value.items()}
    return [_rounded(inner) for inner in value] if isinstance(value, (list, tuple)) else value


_CHANGES = {
    'median_shift': 'median {base[median]:g} -> {seen[median]:g} {unit} (n={seen[n]}, p={seen[p_value]})',
    'p95_shift': 'p95 {base[p95]:g} -> {seen[p95]:g} ms (n={seen[n]})',
    'p95_limit': 'p95 {seen[p95]:g} ms, limit {base[limit]:g} ms (n={seen[n]})',
    'ceiling': 'p{percent:g} {seen[value]:g} {unit}, limit {base[limit]:g}',
    'rate': '{seen[count]:g}x, {seen[rate]:g} {unit} vs {base[rate]:g}',
}


def _describe(finding: Finding) -> str:
    verdict = finding.lead
    change = _CHANGES[verdict.check].format(
        base=verdict.baseline, seen=verdict.observed, unit=verdict.thresholds['unit'],
        percent=verdict.thresholds.get('quantile', 0) * 100)
    where = f'on build {finding.build}' + ('' if verdict.load == 'any' else f' at {verdict.load} load')
    return f'{finding.key.surface} {finding.key.signature}: {change} {where}'[:300]


def _open_fields(finding: Finding, seen_at: str) -> dict:
    lead = finding.lead
    baseline_builds = [b for v in finding.verdicts for b in v.baseline.get('builds', ())]
    return _rounded({
        'load_bucket': lead.load, 'opened_at': seen_at, 'opened_build': finding.build,
        'baseline_build': max(baseline_builds, key=build_key, default=None),
        'baseline_stats': {verdict.id: verdict.baseline for verdict in finding.verdicts},
        'trigger_criteria': [verdict.criterion() for verdict in finding.verdicts], 'added_criteria': [],
        'seen_observations': [], 'occurrences': 0,
        'recovered_at': None, 'recovered_build': None, 'recovery_proof': None})


class Ledger:
    """The items of one run. Rules live here; locking and disk are ``update_ledger``'s job."""

    def __init__(self, items: dict, day: str, now: str, evidence: Callable[[Key], list[str]],
                 history_days: int = HISTORY_DAYS):
        self.items, self.day, self.now, self.evidence = items, day, now, evidence
        self.history_days = history_days
        self.transitions: list[dict] = []
        self.pending: dict[str, str] = {}

    def _log(self, item: dict, change: str) -> None:
        item['updated_at'] = self.now
        self.transitions.append({'work_id': item['work_id'], 'change': change, 'state': item['state'],
                                 'build': item['last_seen_build'], 'summary': item['summary']})

    def _set(self, item: dict, state: str) -> None:
        item['state'] = item['status'] = state

    def file(self, finding: Finding) -> None:
        item = self.items.get(finding.work_id)
        observation = [finding.day, finding.build]
        if item is None:
            item = self.items[finding.work_id] = self._new(finding)
            change = 'opened' if finding.severe else 'suspected'
        elif observation in item['seen_observations']:
            self._refresh(item, finding)
            return
        elif item['state'] == 'recovered':
            if not self._relapsed(item, finding):
                return
            item.update(_open_fields(finding, iso(finding.t)), reopen_count=item['reopen_count'] + 1)
            self._set(item, 'open')
            change = 'reopened'
        elif item['state'] == 'suspect' and self._stale(item):
            item.update(_open_fields(finding, iso(finding.t)))
            self._set(item, 'open' if finding.severe else 'suspect')
            change = 'opened' if finding.severe else 'suspected'
        elif item['state'] == 'suspect':
            distinct_day = any(obs[0] != finding.day for obs in item['seen_observations'])
            if finding.severe or distinct_day:
                change = 'confirmed'
                self._set(item, 'open')
            else:
                change = 'suspected'
            self._extend(item, finding)
        else:
            change = 'seen_again'
            self._set(item, 'open')
            self._extend(item, finding)
        self._see(item, finding, observation)
        self._log(item, change)

    @staticmethod
    def _relapsed(item: dict, finding: Finding) -> bool:
        """The build that proved the recovery can still relapse on a later day; an older one proves nothing new."""
        return (newer(finding.build, item['recovered_build'])
                or finding.build == item['recovered_build'] and finding.day > item['recovered_at'][:10])

    def _new(self, finding: Finding) -> dict:
        key, state = finding.key, 'open' if finding.severe else 'suspect'
        return {'schema_version': ITEM_SCHEMA, 'work_id': finding.work_id, 'kind': 'perf_regression',
                'owner': 'perf-telemetry', 'source': 'g5-perf-telemetry', 'status': state, 'state': state,
                'expires_at': None, 'surface': key.surface, 'signature': key.signature, 'recorder_mode': key.mode,
                'reopen_count': 0, 'last_seen_at': None, 'last_seen_build': None, 'evidence_paths': [],
                **_open_fields(finding, iso(finding.t))}

    @staticmethod
    def _extend(item: dict, finding: Finding) -> None:
        """A breach in another bucket must recover too; what the item opened on is never rewritten."""
        added = item.setdefault('added_criteria', [])
        for verdict in finding.verdicts:
            if verdict.id not in item['baseline_stats']:
                added.append(_rounded(verdict.criterion()))
                item['baseline_stats'][verdict.id] = _rounded(verdict.baseline)

    def _see(self, item: dict, finding: Finding, observation: list) -> None:
        item['seen_observations'] = sorted([*item['seen_observations'], observation])
        item['occurrences'] = len(item['seen_observations'])
        # A backfilled older day adds an occurrence without moving "last seen" backwards.
        if item['last_seen_build'] is None or not newer(item['last_seen_build'], finding.build):
            item['last_seen_build'] = finding.build
            item['last_seen_at'] = max(item['last_seen_at'] or '', iso(finding.t))
            item['regressed_stats'] = _rounded({verdict.id: verdict.observed for verdict in finding.verdicts})
            item['summary'] = _describe(finding)
        item['evidence_paths'] = sorted({*item['evidence_paths'], *self.evidence(finding.key)})[-10:]

    def _refresh(self, item: dict, finding: Finding) -> None:
        """The same day read again: nothing new happened, though a partial day may have filled in."""
        stats = _rounded({verdict.id: verdict.observed for verdict in finding.verdicts})
        latest = [finding.day, finding.build] == item['seen_observations'][-1]
        if item['state'] != 'recovered' and latest and stats != item['regressed_stats']:
            item.update(regressed_stats=stats, summary=_describe(finding), updated_at=self.now)
        if item['state'] == 'suspect' and finding.severe:
            self._set(item, 'open')
            self._log(item, 'opened')

    def _stale(self, item: dict) -> bool:
        return item['last_seen_at'][:10] < shift_day(self.day, -self.history_days)

    @staticmethod
    def _is_native_item(item: object) -> bool:
        if not isinstance(item, dict) or item.get('state') not in ('suspect', 'open', 'recovered'):
            return False
        criteria = item.get('trigger_criteria')
        if not isinstance(criteria, list) or not criteria:
            return False
        added = item.get('added_criteria', ())
        if not isinstance(added, (list, tuple)):
            return False
        if not all(isinstance(item.get(field), str) for field in ('surface', 'signature', 'recorder_mode')):
            return False
        return all(isinstance(c, dict) and c.get('check') in _RECOVERY and isinstance(c.get('id'), str)
                   for c in (*criteria, *added))

    def close(self, observations: Observations) -> None:
        """Recover what a newer build has proven, and say what is still missing for the rest."""
        for item_id, item in list(self.items.items()):
            if not self._is_native_item(item) or item['state'] == 'recovered':
                continue
            series = observations.series(Key(item['surface'], item['signature'], item['recorder_mode']))
            proofs, missing = {}, []
            for criterion in (*item['trigger_criteria'], *item.get('added_criteria', ())):
                result = _RECOVERY[criterion['check']](criterion, series, item)
                if isinstance(result, str):
                    missing.append(f"{criterion['id']}: {result}")
                else:
                    proofs[criterion['id']] = result
            if missing:
                self.pending[item_id] = '; '.join(missing)
                if item['state'] == 'suspect' and self._stale(item):
                    self._drop(item)
            elif item['state'] == 'suspect':
                self._drop(item)
            else:
                self._recover(item, proofs)

    def _drop(self, item: dict) -> None:
        """A suspicion nobody confirmed was noise; keeping it would let two flukes a year apart open an item."""
        self.pending.pop(item['work_id'], None)
        del self.items[item['work_id']]
        self._log(item, 'suspect_dropped')

    def _recover(self, item: dict, proofs: dict) -> None:
        self._set(item, 'recovered')
        item['recovered_at'] = max(proof['last_evidence_at'] for proof in proofs.values())
        item['recovered_build'] = max((b for proof in proofs.values() for b in proof['builds']), key=build_key)
        item['recovery_proof'] = _rounded(proofs)
        self._log(item, 'recovered')


# ------------------------------------------------------------------- analysis

@dataclass
class Analysis:
    """One UTC day against its history. Reads everything once; judging touches no disk."""
    root: Path
    day: str
    history_days: int
    signals: ServerSignals
    load: ServerLoad
    observations: Observations
    batches: list[dict]
    metrics: list[dict]
    diagnostics: list[Diagnostic]
    empty_metrickit: int
    verdicts: list[tuple[Key, str, Verdict]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    ledger: Ledger | None = None

    @property
    def start(self) -> float:
        return day_start(self.day)

    def judge(self, items: dict[str, dict]) -> None:
        """Judge every signature seen on the day, oldest build first, so a later build of the same day
        is measured against the baseline the earlier one opened with."""
        self.verdicts, self.findings = [], []
        for key in sorted(self.observations.samples):
            series = self.observations.series(key)
            builds = {s.build for s in series.samples if s.day == self.day}
            for build in sorted(builds, key=build_key):
                item = items.get(work_id(key))
                if not Ledger._is_native_item(item):
                    item = None
                if item is None or item['state'] == 'recovered':
                    item = self._sighted_today(key) or item
                if item and newer(item['opened_build'], build):
                    item = None  # what a later build was measured against says nothing about this one
                verdicts = [v for check in checks_for(key) for v in check.judge(series, build, self.day, item)]
                self.verdicts += [(key, build, verdict) for verdict in verdicts]
                breached = tuple(verdict for verdict in verdicts if verdict.breached)
                if breached:
                    last = max(s.t for s in series.samples if s.day == self.day and s.build == build)
                    self.findings.append(Finding(key, self.day, build, last, breached))
        self.findings = fold_stack_floods(self.findings, items)

    def _sighted_today(self, key: Key) -> dict | None:
        first = next((finding for finding in self.findings if finding.key == key), None)
        return None if first is None else {
            'state': 'suspect', 'opened_build': first.build, 'last_seen_build': first.build,
            'baseline_stats': {verdict.id: verdict.baseline for verdict in first.verdicts}}

    def evidence(self, key: Key) -> list[str]:
        if key.mode == 'server':
            return [name for name, days in self.signals.file_days.items() if self.day in days]
        return [str(self.root / 'events' / f'{self.day}.jsonl')]

    def as_json(self) -> dict:
        end = self.start + DAY_S
        today = [row for row in self.signals.gc if self.start <= row.t < end]
        lag = [row for row in self.signals.lag if self.start <= row.t < end]
        blocks = [row for row in self.signals.blocks if self.start <= row.t < end]
        return _rounded({
            'schema_version': REPORT_SCHEMA, 'day': self.day, 'history_days': self.history_days,
            'events': sum(len(batch['events']) for batch in self.batches),
            'client': {'builds': session_health(self.batches), 'memory_mb': client_memory(self.batches),
                       'voice_memory': voice_memory(self.batches)},
            'metrickit': {'metrics': [{k: v for k, v in row.items() if k != 't'} for row in self.metrics
                                      if day_of(row['t']) == self.day],
                          'diagnostics': [item._asdict() | {'t': iso(item.t)} for item in self.diagnostics
                                          if day_of(item.t) == self.day],
                          'empty_payloads_skipped': self.empty_metrickit},
            'excluded_hours': round(self.observations.excluded.hours(self.start, end), 2),
            'server': {'files': {name: dict(streams) for name, streams in self.signals.files.items()},
                       'load': self.load.summary(self.start, end),
                       'routes': route_table(self.signals.routes, self.start, end),
                       'gc_pauses': gc_table(today), 'loop_lag': lag_table(lag), 'loop_blocks': block_table(blocks)},
            'comparisons': [{'surface': key.surface, 'signature': key.signature, 'recorder_mode': key.mode,
                             'build': build, 'check': v.check, 'load_bucket': v.load, 'breached': v.breached,
                             'baseline': {k: x for k, x in v.baseline.items() if k != 'samples'},
                             'observed': v.observed} for key, build, v in self.verdicts],
            'findings': [{'work_id': f.work_id, 'surface': f.key.surface, 'signature': f.key.signature,
                          'recorder_mode': f.key.mode, 'build': f.build, 'severe': f.severe,
                          'summary': _describe(f)} for f in self.findings],
            'ledger': None if self.ledger is None else {
                'states': dict(Counter(
                    item.get('state') or item.get('status') or 'foreign'
                    for item in self.ledger.items.values() if isinstance(item, dict))),
                'transitions': self.ledger.transitions, 'pending_recovery': self.ledger.pending}})


def route_table(routes: Iterable[RouteSummary], start: float, end: float) -> list[dict]:
    """The day's requests per role and route: total count and the worst interval of each percentile."""
    table: dict[tuple, dict] = {}
    for summary in routes:
        if not start <= summary.t < end:
            continue
        for row in summary.rows:
            if row['label'][0] not in ('http', 'rpc'):
                continue
            key = (summary.role, row['label'][0], row['label'][1])
            merged = table.setdefault(key, dict(zip(('role', 'kind', 'route'), key)) | {'count': 0})
            merged['count'] += row.get('count', 0)
            for name in ('p50_ms', 'p95_ms', 'p99_ms', 'queue_p95_ms', 'handler_p95_ms'):
                if row.get(name) is not None:
                    # "overflow" marks a request past the last histogram bound, so it outranks every number.
                    merged[name] = max((merged.get(name, 0), row[name]),
                                       key=lambda value: math.inf if value == 'overflow' else value)
    return sorted(table.values(), key=lambda row: -row['count'])


def gc_table(pauses: Iterable[GcPause]) -> list[dict]:
    groups = defaultdict(list)
    for pause in pauses:
        groups[pause.role, pause.generation, pause.trigger].append(pause)
    return [{'role': role, 'generation': generation, 'trigger': trigger,
             **_distribution([row.duration_ms for row in rows], 1), 'processes': len({row.pid for row in rows}),
             'collected': sum(row.collected for row in rows), 'uncollectable': sum(row.uncollectable for row in rows)}
            for (role, generation, trigger), rows in sorted(groups.items())]


def lag_table(lags: Iterable[LoopLag]) -> list[dict]:
    groups = defaultdict(list)
    for lag in lags:
        groups[lag.role].append(lag)
    return [{'role': role, 'warnings': len(rows), 'events': sum(row.events for row in rows),
             'over_1s': sum(max(row.lag_s, row.max_s) > LAG_S for row in rows), 'max_s': max(row.max_s for row in rows)}
            for role, rows in sorted(groups.items())]


def block_table(blocks: Iterable[LoopBlock]) -> list[dict]:
    groups = defaultdict(list)
    for block in blocks:
        groups[block.cause, block.role, block.signature if block.cause == 'code' else '-'].append(block.blocked_s)
    return [{'cause': cause, 'role': role, 'signature': signature, 'count': len(times), 'max_s': max(times)}
            for (cause, role, signature), times in sorted(groups.items(), key=lambda item: -len(item[1]))]


def analyze(root: Path, day: str, sources: Iterable[LogSource], receipts: Iterable[Path] = (),
            history_days: int = HISTORY_DAYS, excluded: Windows | None = None) -> Analysis:
    first_day, start = shift_day(day, -history_days), day_start(day)
    signals = load_server_signals(sources, start - history_days * DAY_S, start + DAY_S)
    load, observations = ServerLoad(signals.routes), Observations(excluded=excluded or Windows())
    batches, _unreadable = read_batches(root, first_day, day)
    assign_modes(batches)
    low, high = (start - history_days * DAY_S) * 1000, (start + DAY_S) * 1000
    window = [batch | {'events': [e for e in batch.get('events') or () if low <= e.get('t', 0) < high]}
              for batch in batches]
    ClientObserver(observations, load).take(window)
    metrics, diagnostics, _empty = parse_metrickit(window)
    observe_metrickit(observations, metrics, diagnostics)
    observe_server(observations, signals, load, ServerBuilds(receipts))
    today = batches_on(batches, day)
    return Analysis(root, day, history_days, signals, load, observations, today, metrics, diagnostics,
                    parse_metrickit(today)[2])


def update_ledger(path: Path, analysis: Analysis, now: float) -> Ledger:
    """Judge the day against the ledger's frozen baselines and file the result, all under one lock."""
    with _locked(path):
        document = read_ledger(path)
        before = json.dumps(document['items'], sort_keys=True)
        analysis.judge(document['items'])
        ledger = Ledger(document['items'], analysis.day, iso(now), analysis.evidence, analysis.history_days)
        for finding in analysis.findings:
            ledger.file(finding)
        ledger.close(analysis.observations)
        if json.dumps(document['items'], sort_keys=True) != before:
            document['updated_at'] = ledger.now
            write_private(path, json.dumps(document, indent=1, sort_keys=True) + '\n')
    analysis.ledger = ledger
    return ledger
