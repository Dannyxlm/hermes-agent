#!/usr/bin/env python3
"""Nightly flight-recorder triage for Hermex (round 9 U37; flight recorder plan U6, R10-R11).

Reads one UTC day of the owner-private flight recorder (by event time: a batch is stored under the
day it *arrived*, so the neighbouring files are read too) plus the server's own logs and their
rotations, and writes a Markdown report:

- error signatures, grouped (an error, a failed RPC or a failed REST call); memory and voice
  beacons travel as error events but are measurements, and get their own tables;
- smoothness spans against the round 9 Success Criteria budgets, by budget key;
- every flag, joined to server WARNING/ERROR lines within two minutes;
- the phone's server route timings from ``route_metrics`` (client label ``phone``);
- each build against earlier builds, MetricKit and the server's GC and event-loop signals
  (``perf_telemetry.py``);
- proposed fix items: any signature seen twice or more, any flag, any span key over budget.

A window that no server log covers reports ``unknown``, never zero. Read-only: it opens the
recorder and the logs for reading and writes only the report, plus the files named by ``--json-out``
and ``--ledger-path``. Scheduled by R9-REL after activation, e.g.
``flight_recorder_report.py --out-dir <CloudSeed>/outputs/hermex-flight-recorder``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path


def _load_engine():
    """``perf_telemetry.py`` beside this file. The folder's hyphen rules out a package import."""
    name = 'cloudseed_mobile_perf_telemetry'
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name('perf_telemetry.py'))
    if spec is None or spec.loader is None:
        raise ImportError('perf_telemetry.py is missing beside this script')
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


engine = _load_engine()

JOIN_WINDOW_S = 120
REPEAT_THRESHOLD = 2
# Span name -> (Success Criteria key, p90 budget in ms). Durations only; ScrollInteraction's B10
# budget is a hitch ratio (ms of hitch per s), which a duration span cannot judge.
BUDGETS = {
    'LaunchInboxContent': ('B2', 300),
    'ResumeInboxContent': ('B4', 250),
    'ChatOpenContent': ('B5', 150),
    'ChatReturnToFresh': ('ChatReturnToFresh', None),
    'ComposerFocusToSettled': ('B7', 450),
    'TabFirstContent': ('B9', 150),
    'ScrollInteraction': ('B10', None),
    'app.foreground_fresh': ('app.foreground_fresh', None),
    'chat.history_complete': ('chat.history_complete', None),
    'chat.send_first_delta': ('chat.send_first_delta', None),
    'NotificationOpenToContent': ('NotificationOpenToContent', None),
    'NotificationOpenToNewest': ('NotificationOpenToNewest', None),
    'PushPrewarmTail': ('PushPrewarmTail', None),
    'InboxFreshAfterForeground': ('InboxFreshAfterForeground', None),
    'ChatOpenToBody': ('ChatOpenToBody', None),
    'ChatOpenBodyToTranscript': ('ChatOpenBodyToTranscript', None),
    'ChatOpenDocParse': ('ChatOpenDocParse', None),
    'ChatOpenToDestination': ('ChatOpenToDestination', None),
    'ChatOpenToModel': ('ChatOpenToModel', None),
    'ChatOpenToTranscriptBody': ('ChatOpenToTranscriptBody', None),
    'ChatOpenToTranscriptAppear': ('ChatOpenToTranscriptAppear', None),
    'ChatOpenToPushEnd': ('ChatOpenToPushEnd', None),
    'TabToRootBody': ('TabToRootBody', None),
    'TabToRootAppear': ('TabToRootAppear', None),
    'LaunchToRootMounted': ('LaunchToRootMounted', None),
    'LaunchToAuthRestored': ('LaunchToAuthRestored', None),
    'LaunchToSnapshotRestored': ('LaunchToSnapshotRestored', None),
    'LaunchToShellAppeared': ('LaunchToShellAppeared', None),
}
TIMED_OUTCOMES = frozenset({'ok'})
DEFAULT_LOGS = ('gui.log', 'errors.log', 'agent.log')
READ_PLANE_LOG = 'read-plane-metrics.log'
RELEASE_RECEIPTS = 'gateway-exit-diag.log'
_SERIOUS = frozenset({'WARNING', 'ERROR', 'CRITICAL'})


# ------------------------------------------------------------------ inputs

def load_day(root: Path, day: str):
    """``(batches, flags, unreadable_lines)`` for one UTC day of the recorder, by event time."""
    stored, unreadable_by_file = engine.read_batches(root, day, day)
    engine.assign_modes(stored)
    unreadable, flags = unreadable_by_file[day], []
    start = engine.day_start(day) * 1000
    for folder_day in (engine.shift_day(day, -1), day, engine.shift_day(day, 1)):
        for entry, flag in _stored_flags(root / 'flags' / folder_day):
            if flag is None:
                unreadable += folder_day == day
            elif start <= flag.get('t', start if folder_day == day else 0) < start + engine.DAY_S * 1000:
                flags.append(flag | {'_dir': str(entry)})
    return engine.batches_on(stored, day), flags, unreadable


def _stored_flags(folder: Path):
    """``(folder, flag)`` for each stored flag; the flag is None when its record cannot be read."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for entry in sorted(folder.iterdir()):
        record = entry / 'flag.json'
        if entry.is_dir() and not entry.is_symlink() and record.is_file():
            try:
                flag = json.loads(record.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                flag = None
            yield entry, flag if isinstance(flag, dict) else None


def load_logs(paths):
    """``[(path, first_ts, last_ts, lines)]`` for readable logs; a log and its rotations are one entry.

    ``lines`` keeps only what the report joins (WARNING and above, ``route_metrics``
    summaries); the first/last timestamps still cover every line, so coverage is honest.
    """
    families = defaultdict(list)
    for path in paths:
        families[re.sub(r'\.\d+$', '', str(path))].append(path)
    logs = []
    for name, members in families.items():
        lines, times = [], []
        for path in members:
            try:
                handle = open(path, encoding='utf-8-sig', errors='replace')
            except OSError:
                continue
            with handle:
                for raw in handle:
                    match = engine.LOG_LINE.match(raw)
                    if not match:
                        continue
                    ts = engine.log_time(match[1], match[2])
                    times = [min(ts, *times[:1]), max(ts, *times[1:])] if times else [ts, ts]
                    if match[3] in _SERIOUS or match[4].endswith('route_metrics'):
                        lines.append((ts, match[3], match[4], match[5]))
        if times:
            rotations = len(members) - 1
            logs.append((f'{name} (+{rotations} rotated)' if rotations else str(members[0]), *times, lines))
    return logs


# ---------------------------------------------------------------- analysis

def _signature_text(message: str) -> str:
    """A log message reduced to its shape: quoted text and numbers removed, bounded."""
    shape = re.sub(r"'[^']*'|\"[^\"]*\"", "'…'", message)
    shape = re.sub(r'[0-9a-f]{8,}|\d+', 'N', shape)
    return shape[:100]


def signatures(batches):
    """Failure signatures -> {count, installs, first, last}."""
    groups = defaultdict(lambda: {'count': 0, 'installs': set(), 'first': None, 'last': None})
    for batch in batches:
        for event in batch.get('events', ()):
            key = engine.event_signature(event)
            if key is None:
                continue
            group = groups[key]
            group['count'] += 1
            group['installs'].add(batch.get('install_id'))
            t = event.get('t')
            group['first'] = t if group['first'] is None else min(group['first'], t)
            group['last'] = t if group['last'] is None else max(group['last'], t)
    return dict(groups)


def span_budgets(batches):
    """Per span name: timed count, p50/p90/max, budget, verdict and other outcomes."""
    timed, others = defaultdict(list), defaultdict(Counter)
    for batch in batches:
        for event in batch.get('events', ()):
            if event.get('kind') != 'span':
                continue
            if event.get('outcome') in TIMED_OUTCOMES:
                timed[event.get('name')].append(event.get('ms', 0))
            else:
                others[event.get('name')][event.get('outcome')] += 1
    rows = {}
    for name, (key, budget) in BUDGETS.items():
        values = timed.get(name, [])
        row = {'key': key, 'budget_ms': budget, 'count': len(values), 'other_outcomes': dict(others.get(name, {}))}
        if values:
            row.update(p50=engine.quantile(values, .5), p90=engine.quantile(values, .9), max=max(values),
                       over_budget=sum(v > budget for v in values) if budget is not None else None)
            row['verdict'] = ('not gated' if budget is None else 'over' if row['p90'] > budget else 'within')
        else:
            row['verdict'] = 'no data'
        rows[name] = row
    return rows


def join_flag(flag, logs, window=JOIN_WINDOW_S):
    """Server WARNING/ERROR shapes within ``window`` s of a flag, or None when no log covers it."""
    t = flag.get('t', 0) / 1000
    start, end = t - window, t + window
    covering = [log for log in logs if log[1] <= start and log[2] >= end]
    if not covering:
        return None
    found = Counter()
    for _path, _first, _last, lines in covering:
        for ts, level, logger, message in lines:
            if start <= ts <= end and level in _SERIOUS:
                found[(level, logger, _signature_text(message))] += 1
    return found


def phone_routes(logs, day_start, day_end):
    """Worst p95/p99 per phone route from route_metrics summaries in the day, or None."""
    rows, seen = {}, False
    for _path, _first, _last, lines in logs:
        for ts, _level, logger, message in lines:
            if not logger.endswith('route_metrics') or not day_start <= ts < day_end:
                continue
            try:
                summary = json.loads(message.split('route_metrics ', 1)[1])
            except (IndexError, ValueError):
                continue
            seen = True
            for item in summary:
                label = item.get('label') or []
                if len(label) < 5 or label[2] != 'phone':
                    continue
                key = (label[0], label[1], label[4])
                row = rows.setdefault(key, {'count': 0, 'p95_ms': 0, 'p99_ms': 0})
                row['count'] += item.get('count', 0)
                for pct in ('p95_ms', 'p99_ms'):
                    row[pct] = _worse(row[pct], item.get(pct))
    return rows if seen else None


def _worse(current, value):
    """Bucket bounds compare numerically; the explicit overflow marker beats every bound."""
    if 'overflow' in (current, value):
        return 'overflow'
    return max(current, value) if isinstance(value, (int, float)) else current


# ------------------------------------------------------------------ report

def _utc(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.UTC).strftime('%H:%M:%S') if ms else '-'


def _drop_totals(records):
    return {key: sum(record.get(key, 0) for record in records)
            for key in ('dropped_invalid_events', 'dropped_unknown_spans')}


def _table(headings, rows):
    return [f"| {' | '.join(headings)} |", '|' + '---|' * len(headings),
            *(f"| {' | '.join('-' if cell is None else str(cell) for cell in row)} |" for row in rows)]


def _spread(stats):
    return f"{stats['p50']} / {stats['p95']} / {stats['max']}" if stats else None


def _client_sections(batches):
    """What the phone measured: memory, voice stages, sessions and hitches, MetricKit."""
    out = ['', '## Client memory by build (MB)', '']
    memory = engine.client_memory(batches)
    out += _table(['build', 'samples', 'p50 / p95 / max', '0 photos', '1-5 photos', '6+ photos'], [
        [build, row['n'], _spread(row), *(_spread(row['photos'].get(bucket)) for bucket in ('0', '1-5', '6+'))]
        for build, row in memory.items()]) if memory else ['None recorded.']
    voice = engine.voice_memory(batches)
    if voice:
        out += ['', '## Voice memory stages (MB)', '', *_table(['stage', 'samples', 'footprint', 'change'], [
            [stage, row['footprint_mb']['n'], _spread(row['footprint_mb']), _spread(row['delta_mb'])]
            for stage, row in voice.items()])]
    out += ['', '## Sessions, memory jumps and hitches', '', *_table(
        ['build', 'recorder', 'sessions', 'launch warm-up jumps', 'in-session jumps (per session)',
         'hitch ratio ms/s p50 / p95 / max', 'hitches'],
        [[build, '+'.join(row['modes']), row['sessions'], row['launch_warmup_jumps'],
          f"{row['in_session_jumps']} ({row['in_session_jumps_per_session']})", _spread(row['hitch_ratio_ms_per_s']),
          ', '.join(f'{name} {count}' for name, count in row['hitches'].items()) or None]
         for build, row in engine.session_health(batches).items()])]
    metrics, diagnostics, empty = engine.parse_metrickit(batches)
    out += ['', '## MetricKit', '', f'- Payloads with data {len(metrics)}, diagnostics {len(diagnostics)}, '
            f'empty payloads skipped {empty}.']
    for row in metrics:
        exits = ', '.join(f'{name} {count}' for name, count in row['exits'].items()) or 'none'
        out.append(f"- {row['period']} build {row['build']}: peak memory {row['peak_memory_mib']} MiB, "
                   f"hitch ratio {row['hitch_ratio_ms_per_s']} ms/s, logical writes {row['logical_writes_mib']} MiB, "
                   f'kills: {exits}.')
    for item in diagnostics:
        amounts = ', '.join(f'{name} {value:g}' for name, value in item.amounts.items())
        out.append(f"- {_utc(item.t * 1000)} build {item.build}: `{item.signature}`{f' ({amounts})' if amounts else ''}"
                   f"{', Low Power Mode' if item.low_power else ''}.")
    return out


def _server_sections(server):
    load = server['load']
    windows = ', '.join(f'{name} {count}' for name, count in sorted(load['windows'].items())) or 'none'
    taken = '; '.join(f"{Path(name).name}: " + (', '.join(f'{k} {v}' for k, v in sorted(streams.items())) or 'none')
                      for name, streams in server['files'].items()) or 'none'
    out = ['', '## Server runtime', '', f'- Signal lines read, history included: {taken}.',
           f"- Demand in 5-minute windows: {windows}; {load['uncovered_windows']} uncovered. "
           f"Peak {load['peak_rpm']} requests/min over {load['peak_active_routes']} routes."]
    if server['gc_pauses']:
        out += ['', *_table(['role', 'gc generation', 'trigger', 'pauses over 50 ms', 'p50 / p95 / max ms'], [
            [row['role'], row['generation'], row['trigger'], row['n'], _spread(row)] for row in server['gc_pauses']])]
    out += [f"\n- Event-loop lag, {row['role']}: {row['warnings']} warnings, {row['over_1s']} over 1 s, "
            f"worst {row['max_s']} s." for row in server['loop_lag']]
    if server['loop_blocks']:
        out += ['', *_table(['blocked by', 'role', 'code', 'count', 'worst s'], [
            [row['cause'], row['role'], f"`{row['signature']}`", row['count'], row['max_s']]
            for row in server['loop_blocks']])]
    return out


def _regression_sections(summary):
    compared = [row for row in summary['comparisons'] if row['check'] == 'median_shift' and 'median' in row['observed']]
    out = ['', '## Build-over-build', '',
           f"- Latency comparisons with enough matched samples: {len(compared)}. "
           f"Signatures over a threshold today: {len(summary['findings'])}."]
    if summary['excluded_hours']:
        out.append(f"- Host starved of CPU for {summary['excluded_hours']:g} h: what waited on it then is not judged.")
    out += [f"- {'SEVERE ' if row['severe'] else ''}`{row['work_id']}` {row['summary']}" for row in summary['findings']]
    ledger = summary['ledger']
    if ledger is None:
        return out
    states = ', '.join(f'{state} {count}' for state, count in sorted(ledger['states'].items())) or 'empty'
    out += ['', '## Regression ledger', '', f'- Items: {states}.']
    out += [f"- {row['change'].replace('_', ' ')}: `{row['work_id']}` {row['summary']}"
            for row in ledger['transitions']]
    out += [f'- still waiting: `{item}` {reason}' for item, reason in ledger['pending_recovery'].items()]
    return out


def build_report(root: Path, day: str, log_paths, summary=None) -> str:
    """The day's Markdown. ``summary`` is the engine's JSON, for the sections that need history."""
    batches, flags, unreadable = load_day(root, day)
    logs = load_logs(log_paths)
    day_start = dt.datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=dt.UTC).timestamp()
    sigs = signatures(batches)
    spans = span_budgets(batches)
    events = sum(len(b.get('events', ())) for b in batches)
    installs = {b.get('install_id') for b in batches}
    builds = sorted({b.get('app_build') for b in batches if b.get('app_build')})
    dropped = _drop_totals((*batches, *flags))
    out = [f'# Hermex flight recorder: {day} (UTC)', '',
           f'- Batches {len(batches)}, events {events}, installations {len(installs)}, flags {len(flags)}.',
           f'- Dropped telemetry: dropped_invalid_events={dropped["dropped_invalid_events"]}, '
           f'dropped_unknown_spans={dropped["dropped_unknown_spans"]}.',
           f'- App builds: {", ".join(builds) if builds else "none"}.',
           f'- Server logs read: {", ".join(p for p, *_ in logs) if logs else "none (joins are unknown)"}.']
    if unreadable:
        out.append(f'- Unreadable stored lines: {unreadable}.')
    out += ['', '## Error signatures', '']
    if sigs:
        out += ['| signature | count | installs | first | last |', '|---|---|---|---|---|']
        for key, group in sorted(sigs.items(), key=lambda item: (-item[1]['count'], str(item[0]))):
            out.append(f"| `{' · '.join(str(part) for part in key)}` | {group['count']} | {len(group['installs'])} "
                       f"| {_utc(group['first'])} | {_utc(group['last'])} |")
    else:
        out.append('None recorded.')
    out += _client_sections(batches)
    out += ['', '## Smoothness spans against the budgets', '',
            '| span | key | budget p90 | count | p50 | p90 | max | over budget | verdict | other outcomes |',
            '|---|---|---|---|---|---|---|---|---|---|']
    for name, row in spans.items():
        budget = f"{row['budget_ms']} ms" if row['budget_ms'] is not None else 'hitch ratio'
        others = ', '.join(f'{k} {v}' for k, v in sorted(row['other_outcomes'].items())) or '-'
        out.append(f"| {name} | {row['key']} | {budget} | {row['count']} | {row.get('p50', '-')} | "
                   f"{row.get('p90', '-')} | {row.get('max', '-')} | {row.get('over_budget', '-')} | "
                   f"{row['verdict']} | {others} |")
    out += ['', '## Flags', '']
    joins = []
    if not flags:
        out.append('None sent.')
    for flag in flags:
        found = join_flag(flag, logs)
        joins.append(found)
        note = ' '.join(str(flag.get('note', '')).split())[:280]
        out.append(f"- {_utc(flag.get('t'))} on `{flag.get('screen')}`, build {flag.get('app_build')}, "
                   f"screenshot {'yes' if flag.get('has_screenshot') else 'no'}: {note or '(no note)'}  ")
        out.append(f"  `{flag.get('_dir')}`")
        if found is None:
            out.append(f'  - Server log lines within {JOIN_WINDOW_S // 60} min: unknown (no log covers this window).')
        elif not found:
            out.append(f'  - Server log lines within {JOIN_WINDOW_S // 60} min: 0 WARNING/ERROR.')
        else:
            for (level, logger, shape), count in found.most_common(10):
                out.append(f'  - {count} × {level} {logger}: {shape}')
    out += ['', '## Phone server route timings (route_metrics)', '']
    routes = phone_routes(logs, day_start, day_start + 86400)
    if routes is None:
        out.append('unknown (no route_metrics summary in the logs for this day).')
    elif not routes:
        out.append('No phone-labelled rows.')
    else:
        out += ['| route | status | count | worst p95 | worst p99 |', '|---|---|---|---|---|']
        for (kind, template, status), row in sorted(routes.items(), key=lambda item: -item[1]['count'])[:25]:
            out.append(f"| {kind} {template} | {status} | {row['count']} | {row['p95_ms']} | {row['p99_ms']} |")
    if summary is not None:
        out += _server_sections(summary['server']) + _regression_sections(summary)
    # Hitches are judged by their share of a session, above; a count only says the phone was used.
    proposals = [f"Fix signature `{' · '.join(str(p) for p in key)}` ({group['count']}×)"
                 for key, group in sigs.items() if group['count'] >= REPEAT_THRESHOLD and engine.HITCH not in key]
    proposals += [f"Investigate flag at {_utc(flag.get('t'))} on `{flag.get('screen')}`" for flag in flags]
    proposals += [f"{name} ({row['key']}) p90 {row['p90']} ms is over its {row['budget_ms']} ms budget"
                  for name, row in spans.items() if row['verdict'] == 'over']
    out += ['', '## Proposed items', '']
    out += [f'- {item}' for item in proposals] or ['None.']
    return '\n'.join(out) + '\n'


def _hermes_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root()


def _default_logs(since: float) -> list[Path]:
    root = _hermes_root()
    names = [root / 'logs' / name for name in DEFAULT_LOGS] + [root / 'cache' / READ_PLANE_LOG]
    return [path for name in names for path in engine.rotated(name, since)]


def _sources(logs, journals):
    """Every log with the process that wrote it, in the order repeated lines are credited.

    ``gui.log`` is the dashboard's own copy of lines that also reach ``agent.log``, and the only sign
    that they are not the gateway's: until release c60a826 the dashboard's loop was the only one
    watched, so read as the gateway's its few warnings made the first day of measuring look like a
    hundredfold regression. ``errors.log`` only repeats ``agent.log``.
    """
    roles = {'gui.log': 'dashboard', 'agent.log': 'gateway', 'errors.log': 'gateway', READ_PLANE_LOG: 'read_plane'}
    families = {path: re.sub(r'\.\d+$', '', path.name) for path in logs}
    ordered = sorted(logs, key=lambda path: [*roles, families[path]].index(families[path]))
    return ([engine.LogSource(path, roles.get(families[path], 'gateway')) for path in ordered]
            + [engine.LogSource(path, 'read_plane') for path in journals])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', type=Path, help='flight recorder root (default: <Hermes root>/mobile/flight-recorder)')
    parser.add_argument('--day', help='UTC day YYYY-MM-DD (default: yesterday)')
    parser.add_argument('--log', action='append', dest='logs', type=Path,
                        help='server log to join, read as given (repeatable; default: gui.log, errors.log, agent.log '
                             'and cache/read-plane-metrics.log, each with its rotations)')
    parser.add_argument('--journal-file', action='append', dest='journals', type=Path, default=[],
                        help='saved journalctl output of the read plane (repeatable)')
    parser.add_argument('--out-dir', type=Path, help='write <day>.md here (0600); default prints to stdout')
    parser.add_argument('--json-out', type=Path, help='also write the full analysis as JSON (0600)')
    parser.add_argument('--ledger-path', type=Path,
                        help='file, confirm and close regressions in this ledger (default: none, nothing is filed)')
    parser.add_argument('--exclude-windows', type=Path,
                        help='JSON {"windows": [[start, end], ...]} in epoch seconds when the host was starved of CPU: '
                             'latencies, server signals and failed requests from then are not judged')
    parser.add_argument('--history-days', type=int, default=engine.HISTORY_DAYS,
                        help='days of earlier builds to compare with (default: %(default)s)')
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    root = args.root or _hermes_root() / 'mobile' / 'flight-recorder'
    day = args.day or (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).strftime('%Y-%m-%d')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        parser.error('--day must be YYYY-MM-DD')
    if args.history_days < 1:
        parser.error('--history-days must be at least 1')
    start = engine.day_start(day)
    logs = args.logs or _default_logs(start - args.history_days * engine.DAY_S)
    receipts = sorted({path.parent / RELEASE_RECEIPTS for path in logs})
    try:
        excluded = engine.read_windows(args.exclude_windows) if args.exclude_windows else None
    except (OSError, ValueError) as error:
        parser.error(f'--exclude-windows: {error}')
    analysis = engine.analyze(root, day, _sources(logs, args.journals), receipts, args.history_days, excluded)
    failure = None
    if args.ledger_path is None:
        analysis.judge({})
    else:
        try:
            engine.update_ledger(args.ledger_path, analysis, time.time())
        except (engine.LedgerError, OSError) as error:  # the day's report is still worth having
            failure = f'regression ledger not updated: {error}'
            analysis.judge({})
    summary = analysis.as_json()
    joined = args.logs or [path for path in logs if path.stat().st_mtime >= start - JOIN_WINDOW_S]
    report = build_report(root, day, joined, summary)
    if failure:
        print(failure, file=sys.stderr)
        report += f'\n{failure}\n'
    if args.json_out is not None:
        engine.write_private(args.json_out, json.dumps(summary, indent=1, ensure_ascii=False) + '\n')
    if args.out_dir is None:
        sys.stdout.write(report)
        return 1 if failure else 0
    args.out_dir.mkdir(parents=True, exist_ok=True)
    target = args.out_dir / f'{day}.md'
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(report)
    print(target)
    return 1 if failure else 0


if __name__ == '__main__':
    raise SystemExit(main())
