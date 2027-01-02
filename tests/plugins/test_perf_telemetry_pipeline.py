"""Closed-loop perf telemetry (G5 Wave 3, R10-R12). Synthetic recorder data and logs only."""
import copy
import datetime as dt
import importlib.util
import itertools
import json
import random
import stat
import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2] / 'plugins/cloudseed_mobile'
SCRIPT = PLUGIN / 'scripts/flight-recorder/flight_recorder_report.py'
INBOX = '/api/plugins/cloudseed_mobile/inbox'
FULL_MARKER = {'kind': 'network', 'status': 'satisfied'}  # Light never sends one
SYSTEM_STACK = 'gateway.py:44(run_gateway) -> base_events.py:2064(_run_once) -> events.py:94(_run) -> '


def _load():
    spec = importlib.util.spec_from_file_location('flight_recorder_report_pipeline', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = _load()
engine = report.engine


def day(number):
    return f'2026-11-{number:02d}'


class World:
    """A recorder root and server logs, written in the shapes the app and the server store."""

    def __init__(self, tmp_path):
        self.root, self.logs = tmp_path / 'recorder', tmp_path / 'logs'
        self.ledger = tmp_path / 'state' / 'regressions.json'
        (self.root / 'events').mkdir(parents=True)
        self.logs.mkdir()

    @staticmethod
    def at(on, hour=12.0, seconds=0.0):
        return engine.day_start(on) + hour * 3600 + seconds

    def batch(self, build, events, received, **extra):
        record = {'install_id': 'install', 'app_build': build, 'events': events, **extra}
        with open(self.root / 'events' / f'{received}.jsonl', 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record) + '\n')

    def line(self, ts, level, logger, message, file='agent.log', prefix=''):
        local = dt.datetime.fromtimestamp(ts)
        with open(self.logs / file, 'a', encoding='utf-8') as handle:
            handle.write(f'{prefix}{local:%Y-%m-%d %H:%M:%S},{round(ts % 1 * 1000):03d} {level} {logger}: {message}\n')

    def demand(self, ts, rpm, role=None, **line):
        row = {'label': ['http', INBOX, 'phone', '1.0', '2xx'], 'count': rpm * 5, 'p50_ms': 50, 'p95_ms': 100,
               'p99_ms': 250, 'queue_p95_ms': 5, 'handler_p95_ms': 90} | ({'role': role} if role else {})
        self.line(ts, 'INFO', 'hermes_cli.web_server.route_metrics', f'route_metrics {json.dumps([row])}', **line)

    def gc(self, ts, ms, generation=2, role='gateway', **line):
        self.line(ts, 'INFO', 'hermes_cli.web_server',
                  f'gc pause role={role} pid=7 trigger=auto generation={generation} duration_ms={ms:.1f} '
                  'start_mono=1.000 stop_mono=2.000 collected=3 uncollectable=0', **line)

    def lag(self, ts, seconds, **line):
        self.line(ts, 'WARNING', 'hermes_cli.web_server',
                  f'event loop lag {seconds:.2f}s (threshold 0.25s; 2 events in last 10s, max {seconds:.2f}s)', **line)

    def blocked(self, ts, stack, tag='', **line):
        self.line(ts, 'WARNING', 'hermes_cli.web_server',
                  f'event loop watchdog (gateway) blocked 0.50s (threshold 0.25s) stack={stack}{tag}', **line)

    def release(self, ts, commit):
        record = {'ts': dt.datetime.fromtimestamp(ts, dt.UTC).isoformat(), 'tag': 'gateway.start',
                  'argv': [f'/opt/x/releases/hermes-20261101-{commit}/hermes_cli/main.py', 'gateway', 'run']}
        with open(self.logs / 'gateway-exit-diag.log', 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record) + '\n')

    def latencies(self, on, build, values, rpm=50, hour=8.0, route=INBOX):
        """One request per five-minute window, with that window's server demand."""
        events = [{**FULL_MARKER, 't': int(self.at(on, hour) * 1000)}]
        for index, ms in enumerate(values):
            ts = self.at(on, hour, index * 300 + 60)
            self.demand(ts, rpm)
            events.append({'kind': 'http', 't': int(ts * 1000), 'verb': 'GET', 'route': route, 'outcome': 'ok',
                           'status': 200, 'ms': ms})
        self.batch(build, events, on)

    def analyze(self, on, files=('agent.log',), history=14):
        sources = report._sources([self.logs / name for name in files if name != 'read-plane.journal'],
                                  [self.logs / name for name in files if name == 'read-plane.journal'])
        return engine.analyze(self.root, on, sources, [self.logs / 'gateway-exit-diag.log'], history)

    def run(self, on, now=1_800_000_000, **options):
        engine.update_ledger(self.ledger, self.analyze(on, **options), now)
        return self.items()

    def items(self):
        return json.loads(self.ledger.read_text())['items'] if self.ledger.exists() else {}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def around(center, count, step=3):
    """Distinct values centred on ``center``."""
    return [center + step * (index - (count - 1) / 2) for index in range(count)]


def error(ts, context, code=0, **extra):
    return {'kind': 'error', 't': int(ts * 1000), 'domain': 'app', 'code': code, 'context': context, **extra}


# ------------------------------------------------------------- normalization

def test_memory_and_voice_beacons_become_tables_and_leave_no_error_rows(world, tmp_path):
    on, start = day(10), World.at(day(10))
    beacons = [(100, 0, ''), (200, 0, ':vg'), (300, 4, ''), (900, 6, ':cap'), (950, 41, '')]
    events = [error(start + i, f'mem:fp{mb}:va41{i}:ph{photos}{tail}') for i, (mb, photos, tail) in enumerate(beacons)]
    events += [error(start + 20 + i, f'vmem:{stage}:fp{fp}:d{d}')
               for i, (stage, fp, d) in enumerate([('mic_on', 210, 12), ('mic_on', 230, 30), ('stop', 190, -40)])]
    events.append(error(start + 40, 'decode_failed', code=3))
    world.batch('2026111001', events, on)

    [batch] = report.load_day(world.root, on)[0]
    assert list(report.signatures([batch])) == [('error', 'app', 3, 'decode_failed', '-')]
    memory = engine.client_memory([batch])['2026111001']
    assert (memory['n'], memory['p50'], memory['p95'], memory['max']) == (5, 300, 950, 950)
    assert {bucket: row['n'] for bucket, row in memory['photos'].items()} == {'0': 2, '1-5': 1, '6+': 2}
    voice = engine.voice_memory([batch])
    assert voice['mic_on']['footprint_mb']['max'] == 230 and voice['stop']['delta_mb']['p50'] == -40

    assert report.main(['--root', str(world.root), '--day', on, '--log', str(world.logs / 'agent.log'),
                        '--out-dir', str(tmp_path / 'out')]) == 0
    text = (tmp_path / 'out' / f'{on}.md').read_text()
    assert 'mem:fp' not in text and 'vmem:' not in text
    assert '| 2026111001 | 5 | 300 / 950 / 950 | 100 / 200 / 200 | 300 / 300 / 300 | 900 / 950 / 950 |' in text


def test_the_lines_that_describe_a_freeze_are_not_errors_of_their_own(world):
    on, start = day(10), World.at(day(10))
    detail = ['stkh:0:f30:w30:i8:end', 'stki:0:0:7da6e5cfd8173c55ac1ec7a0d5f9da3e:SwiftUICore', 'stkt:0:2',
              'stk:0:0:0.61988:0.14b48', 'stall_w:pin0:foot0:get0:body0', 'stall_r:get0:set0:chg0:flip0:cap0',
              'stall_f:body0:rows99:eval0:hidden0', 'stall_c:cpu1900:pct95:rs1', 'stall_h:cpu280:pct93',
              'bg_stall:s2:au0:ck0:rt0:reminf', 'bg_wake:s2:au0:ck0:rt0:reminf', 'bg_alive:s60:au1:ck1:rt1:reminf',
              'redraw_bg:layers4:ms80:cpu60']
    # Failures that only sound like detail lines: each keeps its own code.
    failures = ['stall_recovery failed', 'stall_timeout', 'stall_abort:net', 'bg_refresh_failed', 'bg_sync:lost', 'stk']
    events = [error(start + i, context, code=2000, screen='chat') for i, context in enumerate(detail)]
    events += [error(start + 20, 'main_thread_stall', code=2000, screen='chat'),
               error(start + 21, 'main_thread_stall_end', code=3000, screen='chat')]
    events += [error(start + 30 + i, context, code=7, screen='chat') for i, context in enumerate(failures)]
    world.batch('2026111001', events, on)
    [batch] = report.load_day(world.root, on)[0]
    assert set(report.signatures([batch])) == {
        ('error', 'app', '>=1000ms', 'main_thread_stall', 'chat'),
        ('error', 'app', '>=1000ms', 'main_thread_stall_end', 'chat'),
        *(('error', 'app', 7, context, 'chat') for context in failures)}


def test_hitches_and_memory_jumps_are_split_by_what_they_mean(world):
    on, start = day(10), World.at(day(10))
    events = [{'kind': 'lifecycle', 't': int(start * 1000) + i, 'state': 'foreground'} for i in range(4)]
    events += [error(start + i, 'main_thread_hitch', code=ms, screen='inbox')
               for i, ms in enumerate([250, 499, 500, 999, 1000, 4000])]
    events += [{'kind': 'memory_jump', 't': int(start * 1000) + 9, 'peak_memory_jump_mb': 300, **origin}
               for origin in ({}, {}, {}, {'from_screen': 'inbox'})]
    events += [{'kind': 'session_summary', 't': int(start * 1000) + 10, 'mode': 'lightweight', 'hitch_ms': hitch,
                'duration_s': seconds} for hitch, seconds in ((600, 60), (900, 5))]
    world.batch('2026111001', events, on)
    batches = report.load_day(world.root, on)[0]
    rows = report.signatures(batches)
    assert {key[2]: group['count'] for key, group in rows.items()} == {
        '250-499ms': 2, '500-999ms': 2, '>=1000ms': 2}
    health = engine.session_health(batches)['2026111001']
    assert (health['launch_warmup_jumps'], health['in_session_jumps']) == (3, 1)
    assert health['in_session_jumps_per_session'] == .25
    assert health['hitch_ratio_ms_per_s']['n'] == 1  # five seconds is too short to have a ratio
    assert health['hitch_ratio_ms_per_s']['max'] == 10
    keys = set(world.analyze(on).observations.samples)
    assert engine.Key('client_hitch', 'session_hitch_ratio', 'lightweight') in keys
    assert not [key for key in keys if key.surface == 'client_error']  # hitches alert on the ratio alone


@pytest.mark.parametrize('raw,shape', [
    ('load 7A1C0DE5-0000-4000-8000-00000000ABCD failed', 'load N failed'),
    ('/api/sessions/20261110_081500_ab12cd/messages', '/api/sessions/N/messages'),
    ('blob deadbeef01 at 0', 'blob N at N'),
    ('retry_17 of 20', 'retry_N of N'),
    ('/api/v1/items/42', '/api/v1/items/N'),
    ('facade added', 'facade added'),
])
def test_identifiers_and_counters_leave_signatures(raw, shape):
    assert engine.normalize(raw) == shape


# ------------------------------------------------------------------ MetricKit

@pytest.mark.parametrize('parse,value,expected', [
    (engine.to_mib, '994483 kB', 948.4), (engine.to_mib, '1,074 MB', 1024.2), (engine.to_mib, '1 GiB', 1024),
    (engine.to_ms, '1.5 sec', 1500), (engine.to_ms, '250 ms', 250), (engine.to_ms, '2 min', 120_000),
    (engine.ratio, '5.25 ms per s', 5.25), (engine.to_mib, '12 parsecs', None), (engine.to_ms, None, None),
])
def test_metrickit_unit_strings(parse, value, expected):
    parsed = parse(value)
    assert parsed == expected or parsed == pytest.approx(expected, abs=.1)


def metric_payload(build, peak='994483 kB'):
    return {'timeStampBegin': '2026-11-09 05:00:00 +0000', 'metaData': {'appBuildVersion': build},
            'memoryMetrics': {'peakMemoryUsage': peak, 'averageSuspendedMemory': {'averageValue': '100000 kB'}},
            'applicationExitMetrics': {
                'foregroundExitData': {'cumulativeNormalAppExitCount': 3, 'cumulativeMemoryResourceLimitExitCount': 1},
                'backgroundExitData': {'cumulativeMemoryPressureExitCount': 2, 'cumulativeAppWatchdogExitCount': 0}},
            'applicationLaunchMetrics': {'histogrammedTimeToFirstDrawKey': {'histogramValue': {
                '10': {'bucketStart': '900 ms', 'bucketEnd': '910 ms', 'bucketCount': 1},
                '2': {'bucketStart': '300 ms', 'bucketEnd': '310 ms', 'bucketCount': 9}}}}}


def app_frames(*offsets):
    return [{'binaryName': 'HermesMobile', 'offsetIntoBinaryTextSegment': offset, 'address': offset + 0x100000000,
             'sampleCount': 5} for offset in offsets]


def disk_write(build, shift=0, writes='1074 MB'):
    """The app stores Apple's tree outermost first, without its nesting."""
    frames = [*app_frames(*(offset + shift for offset in (9_040_000, 9_010_000, 9_012_000))),
              {'binaryName': 'Foundation', 'offsetIntoBinaryTextSegment': 77 + shift, 'sampleCount': 5},
              {'binaryName': 'libsystem_kernel.dylib', 'offsetIntoBinaryTextSegment': 9, 'sampleCount': 5},
              *app_frames(1, 2)]
    return {'diskWriteExceptionDiagnostics': [{
        'diagnosticMetaData': {'appBuildVersion': build, 'writesCaused': writes, 'osVersion': 'iPhone OS 27.0'},
        'callStackTree': {'callStackPerThread': False, 'callStacks': [{'callStackRootFrames': frames}]}}]}


def crash(build, shift=0, code='0x8BADF00D'):
    chain = {'binaryName': 'libsystem_kernel.dylib', 'offsetIntoBinaryTextSegment': 4, 'subFrames': [
        {'binaryName': 'libdispatch.dylib', 'offsetIntoBinaryTextSegment': 8, 'subFrames': [
            {**app_frames(5_000_000 + shift)[0], 'subFrames': app_frames(5_000_400 + shift)}]}]}
    return {'crashDiagnostics': [{
        'diagnosticMetaData': {'appBuildVersion': build, 'exceptionType': 10, 'exceptionCode': 0, 'signal': 9,
                               'hermex_termination_code': code, 'lowPowerModeEnabled': True},
        'callStackTree': {'callStackPerThread': True, 'callStacks': [
            {'threadAttributed': False, 'callStackRootFrames': app_frames(1)},
            {'threadAttributed': True, 'callStackRootFrames': [chain]}]}}]}


def metrickit(world, on, build, *payloads, hour=12.0):
    world.batch(build, [{'kind': 'metrickit', 't': int(World.at(on, hour, i) * 1000), 'payload': payload}
                        for i, payload in enumerate(payloads)], on)


def test_metrickit_belongs_to_the_build_that_produced_it(world):
    on = day(10)
    unnamed = disk_write('x', writes='600 MB')
    del unnamed['diskWriteExceptionDiagnostics'][0]['diagnosticMetaData']['appBuildVersion']
    envelope = {'timeStampBegin': 'a', 'timeStampEnd': 'b', 'metaData': {'appBuildVersion': '2026110901'}}
    metrickit(world, on, '2026111001', metric_payload('2026110901'), metric_payload('2026110901'), envelope,
              crash('2026110801'), unnamed)
    analysis = world.analyze(on)
    [row] = analysis.metrics  # MetricKit redelivers; one payload is one day
    assert (row['build'], row['peak_memory_mib'], row['suspended_memory_mib']) == ('2026110901', 948.4, 95.4)
    assert row['exits'] == {'foreground:MemoryResourceLimit': 1, 'background:MemoryPressure': 2}
    assert row['launch'] == {'n': 10, 'p50_ms': 310, 'p95_ms': 910}  # bucket "10" sorts after "2"
    assert analysis.empty_metrickit == 1
    killed, wrote = analysis.diagnostics
    assert (killed.build, killed.low_power, killed.reason) == ('2026110801', True, 'exc10.0:sig9:0x8BADF00D')
    assert killed.signature == 'crash:exc10.0:sig9:0x8BADF00D:libsystem_kernel>libdispatch>app[+400]'
    assert (wrote.build, wrote.amounts) == ('2026111001', {'writes_mb': 600})  # its batch, for want of its own


@pytest.mark.parametrize('payload', [disk_write, crash])
def test_a_rebuild_that_moves_the_text_segment_keeps_one_signature(world, payload):
    metrickit(world, day(10), '2026111001', payload('2026111001'))
    metrickit(world, day(11), '2026111101', payload('2026111101', shift=74_216))
    diagnostics = world.analyze(day(11)).diagnostics
    assert [item.build for item in diagnostics] == ['2026111001', '2026111101']
    assert len({item.signature for item in diagnostics}) == 1


def test_a_different_call_site_is_a_different_signature():
    tree = disk_write('b')['diskWriteExceptionDiagnostics'][0]['callStackTree']
    moved = copy.deepcopy(tree)
    moved['callStacks'][0]['callStackRootFrames'][1]['offsetIntoBinaryTextSegment'] += 64
    assert engine.stack_signature(tree) == 'libsystem_kernel>Foundation>app[-2000,+30000]'
    assert engine.stack_signature(moved) != engine.stack_signature(tree)


def test_peak_memory_disk_writes_and_crashes_file_by_severity(world):
    metrickit(world, day(10), '2026111001', metric_payload('2026111001'), crash('2026111001'),
              disk_write('2026111001'), disk_write('2026111001', writes='499 MB'))
    items = {item['surface']: item for item in world.run(day(10)).values()}
    assert {surface: item['state'] for surface, item in items.items()} == {
        'metrickit_crash': 'open', 'metrickit_disk_write': 'open',
        'metrickit_peak_memory': 'suspect', 'metrickit_exit': 'suspect'}
    assert items['metrickit_disk_write']['regressed_stats']['rate:any']['count'] == 1  # 499 MB is under the bar
    assert '948.4 MiB, limit 900' in items['metrickit_peak_memory']['summary']


# ------------------------------------------------- event time and server logs

def test_events_count_on_the_utc_day_they_happened(world):
    midnight = engine.day_start(day(11))
    before, after = (error(midnight + offset, 'late', code=1) for offset in (-.001, 0))
    world.batch('2026111001', [before, after], day(11), dropped_invalid_events=4)
    world.batch('2026111001', [error(midnight - 7200, 'offline', code=2)], day(11))
    world.batch('2026111001', [error(midnight + 86_399, 'phone clock ahead', code=3)], day(10))
    counts, drops = {}, {}
    for on in (day(10), day(11), day(12)):
        batches = report.load_day(world.root, on)[0]
        counts[on] = sorted(event['code'] for batch in batches for event in batch['events'])
        drops[on] = sum(batch.get('dropped_invalid_events', 0) for batch in batches)
    assert counts == {day(10): [1, 2], day(11): [1, 3], day(12): []}
    assert drops == {day(10): 4, day(11): 0, day(12): 0}  # the straddling batch's drops count once


def test_all_four_streams_survive_rotation_and_count_once(world):
    ts = World.at(day(10))
    for index, file in enumerate(('agent.log.2', 'agent.log.1', 'agent.log')):
        world.gc(ts + index, 120 + index, file=file)
    world.gc(ts - 86_400 * 20, 999, file='agent.log.2')  # outside the window
    for file in ('agent.log.1', 'errors.log'):  # errors.log repeats agent.log's warnings
        world.lag(ts + 10, 1.4, file=file)
        world.blocked(ts + 11, 'store.py:9(load)', file=file)
    world.line(ts + 12, 'WARNING', 'hermes_cli.web_server', 'event loop stalled 6.2s (GIL pressure suspected)')
    world.line(ts + 13, 'INFO', 'agent.tools', 'gc pause role=gateway pid=1 trigger=auto generation=2 '
               'duration_ms=9000.0 start_mono=1 stop_mono=2 collected=0 uncollectable=0')  # quoted, not measured
    world.demand(ts + 14, 40)
    world.demand(ts + 15, 40, role='read_plane', file='read-plane.journal', prefix='Nov 10 07:00:15 box hermes[42]: ')
    (world.logs / 'agent.log.old').write_text('not a rotation\n')

    names = [path.name for name in ('agent.log', 'errors.log', 'read-plane.journal')
             for path in engine.rotated(world.logs / name)]
    assert names == ['agent.log.2', 'agent.log.1', 'agent.log', 'errors.log', 'read-plane.journal']
    signals = world.analyze(day(10), files=names).signals
    assert [pause.duration_ms for pause in signals.gc] == [120, 121, 122]
    pause = signals.gc[1]
    assert (pause.role, pause.pid, pause.trigger, pause.generation, pause.collected, pause.uncollectable) == (
        'gateway', 7, 'auto', 2, 3, 0)
    assert [(lag.lag_s, lag.events, lag.max_s) for lag in signals.lag] == [(1.4, 2, 1.4), (6.2, 1, 6.2)]
    assert len(signals.blocks) == 1
    assert signals.files[str(world.logs / 'agent.log.1')] == {'gc_pause': 1, 'loop_lag': 1, 'loop_block': 1}
    assert signals.files[str(world.logs / 'errors.log')] == {}
    assert [summary.role for summary in signals.routes] == ['gateway', 'read_plane']
    [route] = engine.route_table(signals.routes[1:], ts, ts + 60)
    assert (route['count'], route['queue_p95_ms'], route['handler_p95_ms']) == (200, 5, 90)


def test_the_script_reads_rotations_and_a_saved_journal(world, tmp_path, monkeypatch):
    ts = World.at(day(10))
    world.gc(ts, 180, file='agent.log.1')
    world.demand(ts, 40)
    world.demand(ts, 10, file='read-plane.journal')
    monkeypatch.setattr(report, '_hermes_root', lambda: tmp_path)
    out = tmp_path / 'day.json'
    assert report.main(['--root', str(world.root), '--day', day(10), '--json-out', str(out), '--out-dir',
                        str(tmp_path / 'out'), '--journal-file', str(world.logs / 'read-plane.journal')]) == 0
    server = json.loads(out.read_text())['server']
    assert server['files'][str(world.logs / 'agent.log.1')] == {'gc_pause': 1}
    assert {row['role'] for row in server['routes']} == {'gateway', 'read_plane'}
    assert server['load']['peak_rpm'] == 50
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert not list(tmp_path.rglob('regressions.json*'))  # filing is opt-in


def test_collections_are_never_filed_as_blocking_code(world):
    on, idle = day(10), 'selectors.py:452(select)'
    ts = World.at(on)
    for index in range(3):  # enough to file, were it code
        world.demand(ts + index * 300, 50)
        world.blocked(ts + index * 300, SYSTEM_STACK + 'store.py:9(load)', ' gc_overlap=true')
        world.blocked(ts + index * 300 + 60, SYSTEM_STACK + idle, ' gc_overlap=false')
        world.gc(ts + index * 300 + 121, 400)
        world.blocked(ts + index * 300 + 120, SYSTEM_STACK + 'store.py:9(load)')  # untagged, 1 s from a pause
        world.blocked(ts + index * 300 + 180, SYSTEM_STACK + 'route_metrics.py:500(_on_gc)')
        world.blocked(ts + index * 300 + 240, SYSTEM_STACK + f'store.py:{index}(load) -> glob.py:9(glob)')
        world.blocked(ts + index * 300 + 250, SYSTEM_STACK + 'selector_events.py:9(_accept_connection)')
    analysis = world.analyze(on)
    assert [block.cause for block in analysis.signals.blocks[:6]] == ['gc', 'idle', 'gc', 'gc', 'code', 'idle']
    assert analysis.signals.blocks[2].gc_overlap and not analysis.signals.blocks[4].gc_overlap
    blocking = {key.signature: len(rows) for key, rows in analysis.observations.samples.items()
                if key.surface == 'server_blocking'}
    # One signature, whatever the line numbers, and the role's total.
    assert blocking == {'gateway:store.py:load': 3, 'gateway:any_stack': 3}


# ----------------------------------------------------------------- statistics

def permutation_p(candidate, baseline):
    pooled = [*candidate, *baseline]

    def u(chosen):
        rest = [value for index, value in enumerate(pooled) if index not in chosen]
        return sum((pooled[i] > other) + .5 * (pooled[i] == other) for i in chosen for other in rest)
    observed = u(range(len(candidate)))
    splits = list(itertools.combinations(range(len(pooled)), len(candidate)))
    return sum(u(set(split)) >= observed for split in splits) / len(splits)


@pytest.mark.parametrize('candidate,baseline,tolerance', [
    ([9, 7, 8, 3], [1, 2, 4, 5, 6], 1e-12), ([1, 2, 3], [4, 5, 6], 1e-12), ([5, 6, 7, 8], [1, 2, 3, 4], 1e-12),
    ([5, 5, 6, 7, 7], [3, 4, 5, 5, 6, 2], .02),  # ties: the normal approximation
])
def test_mann_whitney_agrees_with_every_permutation(candidate, baseline, tolerance):
    assert engine.mann_whitney_greater(candidate, baseline) == pytest.approx(
        permutation_p(candidate, baseline), abs=tolerance)


def test_mann_whitney_edges():
    assert engine.mann_whitney_greater([], [1]) == engine.mann_whitney_greater([5] * 9, [5] * 9) == 1
    assert engine.mann_whitney_greater(range(100, 160), range(60)) < 1e-15


def bursty(rng, build, on, windows):
    """Latencies as the phone sees them: long-tailed, and every request of a burst shares its moment."""
    rows = []
    for window in range(windows):
        ts, moment = World.at(on, 0, window * 300), rng.lognormvariate(5, .6)
        rows += [engine.Sample(ts + i, on, build, 'medium', moment * rng.lognormvariate(0, .15))
                 for i in range(rng.randint(1, 12))]
    return rows


def test_the_same_app_split_in_two_raises_at_most_one_false_alarm_in_a_hundred():
    rng, check, trials = random.Random(20261224), engine.MedianShift(), 1000
    alarms = judged = as_requests = rank_only = 0
    for _ in range(trials):
        rows = bursty(rng, '1', day(1), 40) + bursty(rng, '2', day(2), 14)
        [verdict] = check.judge(engine.Series(rows, ()), '2', day(2), None)
        judged += 1
        alarms += verdict.breached
        rank_only += verdict.observed['p_value'] < .01
        candidate, baseline = (engine.thin([s for s in rows if s.build == build]) for build in '21')
        as_requests += (statistics.median(candidate) >= 1.2 * statistics.median(baseline)
                        and engine.mann_whitney_greater(candidate, baseline) < .01)
    assert judged == trials and alarms / trials <= .01 and rank_only / trials <= .015
    assert as_requests / trials > .02  # why windows, not requests, are the samples


@pytest.mark.parametrize('before,after,breached', [
    (around(100, 12), around(160, 8), True),
    (around(100, 12), around(129, 8), False),       # +29 ms
    (around(400, 12), around(470, 8), False),       # +17.5%
    (around(100, 12), [90] * 3 + [400] * 5, False),  # a moved median the ranks do not support
])
def test_latency_needs_size_ratio_and_significance(world, before, after, breached):
    world.latencies(day(10), '2026111001', before)
    world.latencies(day(11), '2026111101', after)
    analysis = world.analyze(day(11))
    analysis.judge({})
    [(_key, build, verdict)] = analysis.verdicts
    assert (build, verdict.load, verdict.breached) == ('2026111101', 'medium', breached)


# ----------------------------------------------------------------- comparator

def test_recorder_modes_are_never_compared(world):
    """Light keeps only slow requests, so against Full every route would look several times slower."""
    world.latencies(day(10), '2026111001', around(100, 12))
    events = [{'kind': 'http', 't': int(World.at(day(11), 8, i * 300) * 1000), 'verb': 'GET', 'route': INBOX,
               'outcome': 'ok', 'status': 200, 'ms': 1500 + i} for i in range(12)]
    events += [{'kind': 'session_summary', 't': int(World.at(day(11), 8, i * 300 + 60) * 1000), 'mode': 'lightweight',
                'duration_s': 60, 'http_routes': {INBOX: {'count': 9, 'p50_ms': 100, 'p95_ms': 250}}}
               for i in range(12)]
    world.batch('2026111101', events, day(11))
    for i in range(12):
        world.demand(World.at(day(11), 8, i * 300 + 60), 50)
    analysis = world.analyze(day(11))
    analysis.judge({})
    samples = {key.mode: [s.value for s in rows] for key, rows in analysis.observations.samples.items()
               if key.surface == 'client_http'}
    assert samples['lightweight'] == [100] * 12  # the summary's histogram, not the slow survivors
    assert len(samples['full']) == 12
    assert not analysis.verdicts and not analysis.findings


def test_scroll_duration_is_not_a_latency(world):
    for on, ms in ((10, 100), (11, 900)):
        world.batch(f'202611{on}01', [
            {'kind': 'span', 't': int(World.at(day(on), 8, i * 300) * 1000), 'name': name, 'outcome': 'ok',
             'ms': ms + i} for i in range(12) for name in ('ScrollInteraction', 'ChatReturnToFresh')], day(on))
    surfaces = {key.signature for key in world.analyze(day(11)).observations.samples}
    assert surfaces == {'ChatReturnToFresh'}


def test_load_is_demand_alone(world):
    ts = World.at(day(10), 8)
    for index, rpm in enumerate((19, 20, 100, 101)):
        world.demand(ts + index * 300, rpm)
    world.line(ts, 'INFO', 'hermes_cli.web_server.route_metrics', 'route_metrics ' + json.dumps(
        [{'label': ['loop', 'event_loop_lag', 'server', 'internal', 'warn'], 'count': 9999}]))
    world.lag(ts, 9.0)
    load = world.analyze(day(10)).load
    assert [load.bucket(ts + index * 300) for index in range(5)] == ['low', 'medium', 'medium', 'high', 'unknown']


def test_a_busy_server_is_not_a_slow_build(world):
    world.latencies(day(10), '2026111001', around(100, 12), rpm=10)
    world.latencies(day(10), '2026111001', around(300, 12), rpm=200, hour=14)
    world.latencies(day(11), '2026111101', around(300, 10), rpm=200)
    analysis = world.analyze(day(11))
    analysis.judge({})
    assert [(v.load, v.breached) for _key, _build, v in analysis.verdicts] == [('high', False)]
    # Only when no bucket has eight earlier samples is every known load compared together.
    world.latencies(day(12), '2026111201', around(300, 10), rpm=50)
    analysis = world.analyze(day(12))
    analysis.judge({})
    assert [verdict.load for _key, _build, verdict in analysis.verdicts] == ['all']


def test_repeated_errors_need_three_and_twice_the_old_rate(world):
    def sessions(on, build, count, failures):
        world.batch(build, [{'kind': 'lifecycle', 't': int(World.at(on, 9, i) * 1000), 'state': 'foreground'}
                            for i in range(count)] + [error(World.at(on, 10, i), context, code=1)
                                                      for context, n in failures.items() for i in range(n)], on)
    sessions(day(10), '2026111001', 40, {'known': 20})
    sessions(day(11), '2026111101', 10, {'known': 9, 'rare': 2, 'new': 3})
    analysis = world.analyze(day(11))
    analysis.judge({})
    assert [finding.key.signature for finding in analysis.findings] == ['error · app · 1 · new · -']


def server_day(world, on, pauses, lags=0, hours=6):
    for window in range(hours * 12):
        world.demand(World.at(on, 6, window * 300), 50)
    for index, ms in enumerate(pauses):
        world.gc(World.at(on, 6, index * 600 + 30), ms)
    for index in range(lags):
        world.lag(World.at(on, 6, index * 600 + 90), 1.5)


@pytest.mark.parametrize('pauses,state,checks', [
    ([150] * 6, None, []),
    ([240] * 6, 'suspect', ['p95_shift']),
    ([310] * 6, 'suspect', ['p95_limit', 'p95_shift']),
    ([700] * 6, 'open', ['p95_limit', 'p95_shift']),  # over twice the limit needs no second opinion
    ([900] * 4, None, []),
])
def test_full_collection_stalls(world, pauses, state, checks):
    world.release(World.at(day(9)), 'aaaaaaa')
    world.release(World.at(day(11), 1), 'bbbbbbb')
    server_day(world, day(10), [160] * 6)
    server_day(world, day(11), pauses)
    items = list(world.run(day(11)).values())
    assert [item['state'] for item in items] == ([state] if state else [])
    if state:
        [item] = items
        assert item['surface'] == 'server_gc' and item['opened_build'].endswith('-bbbbbbb')
        assert sorted(criterion['check'] for criterion in item['trigger_criteria']) == checks


def test_a_loop_nobody_watched_before_has_no_baseline(world):
    for on, commit in ((9, 'aaaaaaa'), (11, 'bbbbbbb'), (12, 'ccccccc')):
        world.release(World.at(day(on), 1), commit)
    files = ('errors.log', 'agent.log', 'gui.log')
    server_day(world, day(10), [])
    for file in files:  # the dashboard's warning reaches every log; only gui.log says whose it is
        world.lag(World.at(day(10), 6), 1.5, file=file)
    server_day(world, day(11), [], lags=6)
    assert world.run(day(11), files=files) == {}
    assert [lag.role for lag in world.analyze(day(11), files=files).signals.lag] == ['dashboard'] + ['gateway'] * 6
    server_day(world, day(12), [], lags=6)
    assert world.run(day(12), files=files) == {}  # the same rate as the first day anyone looked
    server_day(world, day(12), [], lags=12)
    [item] = world.run(day(12), files=files).values()
    assert (item['signature'], item['state']) == ('gateway:lag_over_1s', 'suspect')


def test_server_regressions_close_on_quiet_served_hours_but_not_on_missing_logs(world):
    for on, commit in ((9, 'aaaaaaa'), (11, 'bbbbbbb'), (13, 'ccccccc')):
        world.release(World.at(day(on), 1), commit)
    server_day(world, day(10), [110] * 6)
    server_day(world, day(11), [700] * 6, lags=6)
    assert {item['surface']: item['state'] for item in world.run(day(11)).values()} == {'server_gc': 'open'}
    server_day(world, day(12), [700] * 6, lags=6)
    assert {item['surface']: item['state'] for item in world.run(day(12)).values()} == {'server_gc': 'open'}
    # The fixed release logs no pause over 50 ms. A day without any server log proves nothing.
    assert [item['state'] for item in world.run(day(13)).values()] == ['open']
    server_day(world, day(14), [], hours=12)
    [item] = world.run(day(14)).values()
    assert item['state'] == 'recovered' and item['recovered_build'].endswith('-ccccccc')
    assert item['recovery_proof']['p95_limit:medium']['pauses'] == 0


# --------------------------------------------------------------------- ledger

G1_FIELDS = {'schema_version', 'work_id', 'kind', 'owner', 'source', 'status', 'state', 'expires_at', 'surface',
             'signature', 'recorder_mode', 'load_bucket', 'opened_at', 'opened_build', 'baseline_build', 'last_seen_at',
             'last_seen_build', 'seen_observations', 'occurrences', 'baseline_stats', 'trigger_criteria',
             'regressed_stats', 'recovered_at', 'recovered_build', 'recovery_proof', 'reopen_count', 'summary',
             'updated_at', 'evidence_paths'}
OLD, SLOW, FIXED, WORSE = '2026111001', '2026111101', '2026111501', '2026111801'


def test_a_regression_from_first_sight_to_recovery_and_back(world):
    world.latencies(day(10), OLD, around(100, 12))
    world.latencies(day(11), SLOW, around(200, 10))
    [item] = world.run(day(11)).values()
    assert (item['state'], item['occurrences'], item['load_bucket']) == ('suspect', 1, 'medium')
    assert (item['opened_build'], item['baseline_build']) == (SLOW, OLD)
    opened = copy.deepcopy(item)

    before = world.ledger.read_bytes()
    world.run(day(11), now=1_900_000_000)
    assert world.ledger.read_bytes() == before  # a rerun changes nothing, not even a timestamp

    world.latencies(day(12), SLOW, around(210, 10))
    [item] = world.run(day(12)).values()
    assert (item['state'], item['occurrences']) == ('open', 2)
    assert item['seen_observations'] == [[day(11), SLOW], [day(12), SLOW]]
    for held in ('baseline_stats', 'trigger_criteria', 'opened_at', 'work_id'):
        assert item[held] == opened[held]

    before = world.ledger.read_bytes()
    world.run(day(13))  # nobody used the app
    world.latencies(day(14), SLOW, around(100, 10))  # the same build on a good day
    world.latencies(day(14), OLD, around(100, 10), hour=14)
    world.run(day(14))
    world.latencies(day(15), FIXED, around(100, 10), rpm=5)  # newer and fast, but on an idle server
    world.run(day(15))
    world.latencies(day(16), FIXED, around(100, 7))  # matched, one window short
    world.run(day(16))
    assert world.ledger.read_bytes() == before

    world.latencies(day(17), FIXED, around(104, 6))
    [item] = world.run(day(17)).values()
    assert (item['state'], item['status'], item['recovered_build']) == ('recovered', 'recovered', FIXED)
    proof = item['recovery_proof']['median_shift:medium']
    assert proof['n'] == 13 and proof['median'] <= 110 and proof['builds'] == [FIXED]
    assert item['reopen_count'] == 0
    before = world.ledger.read_bytes()
    world.run(day(12))  # an old day replayed after the recovery
    assert world.ledger.read_bytes() == before

    world.latencies(day(18), WORSE, around(190, 10))
    [item] = world.run(day(18)).values()
    assert (item['state'], item['reopen_count'], item['opened_build']) == ('open', 1, WORSE)
    assert item['work_id'] == opened['work_id'] and item['recovery_proof'] is None

    assert G1_FIELDS <= set(item)
    assert item['schema_version'] == 'cloudseed-perf-regression.v1' and item['expires_at'] is None
    assert (item['kind'], item['owner'], item['source']) == ('perf_regression', 'perf-telemetry', 'g5-perf-telemetry')
    assert item['evidence_paths'] == sorted(str(world.root / 'events' / f'{day(n)}.jsonl') for n in (11, 12, 18))
    document = json.loads(world.ledger.read_text())
    assert document['schema_version'] == 'cloudseed-perf-telemetry-ledger.v1'
    assert document['items'] == {item['work_id']: item} and document['updated_at']
    assert item['work_id'].startswith('wrk:perf:') and len(item['work_id']) == len('wrk:perf:') + 12


def test_a_rerun_does_not_judge_an_older_build_by_a_newer_ones_baseline(world):
    """2026111002 is normal beside its own predecessors, and slow beside the ones 2026111101 is measured against."""
    world.latencies(day(8), '2026110801', around(300, 40))
    world.latencies(day(9), '2026110901', around(100, 40, step=1))
    world.latencies(day(11), '2026111002', around(160, 10), hour=2)
    world.latencies(day(11), SLOW, around(300, 10), hour=14)
    [item] = world.run(day(11)).values()
    assert item['seen_observations'] == [[day(11), SLOW]]
    before = world.ledger.read_bytes()
    world.run(day(11))
    assert world.ledger.read_bytes() == before


def test_a_still_slow_newer_build_does_not_close(world):
    world.latencies(day(10), OLD, around(100, 12))
    for number, build, ms in ((11, SLOW, 200), (12, SLOW, 200), (15, FIXED, 125)):
        world.latencies(day(number), build, around(ms, 10))
        items = world.run(day(number))
    [item] = items.values()
    assert (item['state'], item['last_seen_build']) == ('open', SLOW)  # +25 ms is no breach, and no recovery


def test_every_criterion_must_recover(world):
    for hour, rpm in ((2, 5), (8, 50)):
        world.latencies(day(10), OLD, around(100, 12), rpm=rpm, hour=hour)
        world.latencies(day(11), SLOW, around(200, 10), rpm=rpm, hour=hour)
        world.latencies(day(12), SLOW, around(200, 10), rpm=rpm, hour=hour)
    world.run(day(11))
    [item] = world.run(day(12)).values()
    assert [criterion['id'] for criterion in item['trigger_criteria']] == ['median_shift:low', 'median_shift:medium']
    world.latencies(day(15), FIXED, around(100, 10))
    assert [item['state'] for item in world.run(day(15)).values()] == ['open']
    world.latencies(day(16), FIXED, around(100, 10), rpm=5)
    assert [item['state'] for item in world.run(day(16)).values()] == ['recovered']


def test_an_unconfirmed_suspicion_is_dropped(world):
    world.latencies(day(10), OLD, around(100, 12))
    world.latencies(day(11), SLOW, around(200, 10))
    assert [item['state'] for item in world.run(day(11)).values()] == ['suspect']
    world.latencies(day(15), FIXED, around(100, 10))
    assert world.run(day(15)) == {}


def test_a_crash_closes_only_after_enough_clean_use(world):
    def use(on, build, sessions):
        world.batch(build, [{'kind': 'lifecycle', 't': int(World.at(on, 9, i) * 1000), 'state': 'foreground'}
                            for i in range(sessions)], on)
    use(day(11), SLOW, 10)
    metrickit(world, day(11), SLOW, crash(SLOW))
    [item] = world.run(day(11)).values()
    assert item['state'] == 'open' and item['trigger_criteria'][0]['min_clean_exposure'] == 30
    use(day(15), FIXED, 40)
    assert [item['state'] for item in world.run(day(15)).values()] == ['open']  # enough sessions, one day
    use(day(16), FIXED, 5)
    [item] = world.run(day(16)).values()
    assert item['state'] == 'recovered'
    assert item['recovery_proof']['rate:any'] | {'last_evidence_at': None} == {
        'builds': [FIXED], 'n': 45, 'last_evidence_at': None, 'count': 0, 'exposure': 45, 'days': 2}


def test_the_ledger_is_private_and_concurrent_runs_lose_nothing(world, tmp_path):
    worlds = []
    for index in range(6):
        other = World(tmp_path / f'w{index}')
        metrickit(other, day(10), OLD, crash(OLD, code=f'0x{index}'))
        worlds.append(other.analyze(day(10)))
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda analysis: engine.update_ledger(world.ledger, analysis, 1_800_000_000), worlds))
    assert len(world.items()) == 6
    assert stat.S_IMODE(world.ledger.stat().st_mode) == 0o600
    assert sorted(path.name for path in world.ledger.parent.iterdir()) == ['regressions.json', 'regressions.json.lock']


@pytest.mark.parametrize('content', ['{"items": ', '{"schema_version": "someone-elses.v1", "items": {}}'])
def test_a_ledger_it_cannot_trust_is_left_alone(world, tmp_path, capsys, content):
    metrickit(world, day(10), OLD, crash(OLD))
    world.ledger.parent.mkdir()
    world.ledger.write_text(content)
    code = report.main(['--root', str(world.root), '--day', day(10), '--log', str(world.logs / 'agent.log'),
                        '--out-dir', str(tmp_path / 'out'), '--ledger-path', str(world.ledger)])
    assert code == 1 and 'ledger not updated' in capsys.readouterr().err
    assert world.ledger.read_text() == content
    assert '0x8BADF00D' in (tmp_path / 'out' / f'{day(10)}.md').read_text()  # the day's report still arrives


def test_foreign_ledger_items_are_preserved_without_crashing(world):
    """Items filed by CloudSeed's perf_telemetry_ledger CLI lack added_criteria and check keys; keep them intact."""
    foreign_id = 'wrk:perf:aabbccddeeff'
    foreign_item = {
        'schema_version': 'cloudseed-perf-regression.v1',
        'work_id': foreign_id,
        'kind': 'perf_regression',
        'owner': 'perf-telemetry',
        'source': 'g5-perf-telemetry',
        'status': 'open',
        'state': 'open',
        'expires_at': None,
        'surface': 'server_route',
        'signature': 'GET /api/chat',
        'recorder_mode': 'server',
        'load_bucket': 'medium',
        'opened_at': '2026-12-23T00:00:00Z',
        'opened_build': '2026122301',
        'last_seen_at': '2026-12-23T00:00:00Z',
        'last_seen_build': '2026122301',
        'baseline_build': '2026122201',
        'baseline_stats': {'median_ms': 100.0},
        'regressed_stats': {'median_ms': 220.0},
        'trigger_criteria': [{'metric': 'median_ms', 'op': '<=', 'threshold': 120.0, 'min_samples': 8}],
        'seen_observations': [['2026-12-23', '2026122301']],
        'occurrences': 1,
        'reopen_count': 0,
        'summary': 'manual CLI regression',
        'evidence_paths': ['/tmp/evidence.json'],
        'updated_at': '2026-12-23T00:00:00Z',
    }
    world.ledger.parent.mkdir(parents=True, exist_ok=True)
    world.ledger.write_text(json.dumps({
        'schema_version': 'cloudseed-perf-telemetry-ledger.v1',
        'updated_at': '2026-12-23T00:00:00Z',
        'items': {foreign_id: foreign_item},
    }))
    world.latencies(day(10), OLD, around(100, 12))
    world.latencies(day(11), SLOW, around(200, 10))
    items = world.run(day(11))
    assert foreign_id in items
    assert items[foreign_id] == foreign_item
    assert len(items) == 2


def test_same_day_second_build_keeps_non_severe_suspect_until_distinct_day(world):
    """Two slow builds on the same single UTC day should not confirm a non-severe suspect until a second day."""
    world.latencies(day(10), OLD, around(100, 12))
    world.latencies(day(11), SLOW, around(200, 10), hour=10)
    world.latencies(day(11), FIXED, around(205, 10), hour=16)
    [item] = world.run(day(11)).values()
    assert item['state'] == 'suspect'
    assert item['occurrences'] == 2

    world.latencies(day(12), FIXED, around(205, 10))
    [item] = world.run(day(12)).values()
    assert item['state'] == 'open'
    assert item['occurrences'] == 3


def test_malformed_or_status_only_foreign_items_and_compute_host_gc_are_handled(world):
    """Foreign items lacking state (or non-dict) never crash close(); compute_host GC and :None frames parse."""
    world.ledger.parent.mkdir(parents=True, exist_ok=True)
    world.ledger.write_text(json.dumps({
        'schema_version': 'cloudseed-perf-telemetry-ledger.v1',
        'updated_at': '2026-12-23T00:00:00Z',
        'items': {
            'wrk:perf:statusonly01': {'status': 'open', 'surface': 'other'},
            'wrk:perf:nondict00001': 'opaque-third-party-marker',
        },
    }))
    ts = engine.day_start(day(11)) + 600
    world.line(ts, 'INFO', 'tui_gateway.compute_host',
               'gc pause role=compute_host pid=4242 trigger=auto generation=2 duration_ms=142.5 collected=10 uncollectable=0')
    world.line(ts + 5, 'WARNING', 'hermes_cli.web_server',
               'event loop watchdog (gateway) blocked 0.6s: stack=foo.py:None(helper) -> bar.py:12(run) gc_overlap=false')
    items = world.run(day(11))
    assert items['wrk:perf:statusonly01'] == {'status': 'open', 'surface': 'other'}
    assert items['wrk:perf:nondict00001'] == 'opaque-third-party-marker'
    signals = engine.load_server_signals([engine.LogSource(world.logs / 'agent.log', 'gateway')],
                                         engine.day_start(day(11)), engine.day_start(day(12)))
    assert any(p.role == 'compute_host' and p.duration_ms == 142.5 for p in signals.gc)
    assert any('foo.py:helper' in b.signature and 'bar.py:run' in b.signature for b in signals.blocks)
    # Also ensure as_json() handles status-only and non-dict foreign items cleanly.
    analysis = engine.analyze(world.root, day(11), [engine.LogSource(world.logs / 'agent.log', 'gateway')])
    engine.update_ledger(world.ledger, analysis, engine.day_start(day(12)))
    assert isinstance(analysis.as_json()['ledger']['states'], dict)


# ------------------------------------------------- a starved host, a flood of stacks

def test_a_starved_host_neither_files_nor_heals_what_waited_on_it(world):
    slow = around(400, 10)
    for on, build, values in ((day(10), '2026111001', around(100, 10)), (day(12), '2026111201', slow)):
        world.latencies(on, build, values)
    start = world.at(day(12), 8.0)
    starved = engine.Windows([(start, start + 3600)])
    assert [f.key.surface for f in _judged(world, day(12))] == ['client_http']
    assert _judged(world, day(12), starved) == []

    # Filed on an ordinary day, it is not closed by healthy-looking samples from a starved one.
    world.run(day(12))
    world.run(day(13), now=1_800_000_100)
    world.latencies(day(14), '2026111401', around(100, 10))
    analysis = world.analyze(day(14))
    analysis.observations.excluded = engine.Windows([(world.at(day(14), 8.0), world.at(day(14), 9.0))])
    ledger = engine.update_ledger(world.ledger, analysis, 1_800_000_200)
    assert [row['state'] for row in world.items().values()] == ['suspect'] and len(ledger.pending) == 1


def _judged(world, on, excluded=None):
    analysis = world.analyze(on)
    analysis.observations.excluded = excluded or engine.Windows()
    analysis.judge({})
    return analysis.findings


def test_crashes_and_app_errors_count_even_while_the_host_is_starved(world):
    on = day(12)
    world.batch('2026111001', [{'kind': 'lifecycle', 'state': 'foreground', 't': int(world.at(day(10), 9, i) * 1000)}
                               for i in range(30)], day(10))
    failed = [{'kind': 'rpc', 'method': 'inbox.list', 'outcome': 'timeout', 't': int(world.at(on, 12, i) * 1000)}
              for i in range(4)]
    world.batch('2026111201', [error(world.at(on, 12, i), 'decode_failed') for i in range(4)] + failed, on)
    metrickit(world, on, '2026111201', crash('2026111201'))
    whole_day = engine.Windows([(engine.day_start(on), engine.day_start(on) + 86400)])
    assert sorted(f.key.signature.split(' ')[0] for f in _judged(world, on) if f.key.surface == 'client_error') == [
        'error', 'rpc']
    assert sorted((f.key.surface, f.key.signature.split(':')[0][:11]) for f in _judged(world, on, whole_day)) == [
        ('client_error', 'error · app'), ('metrickit_crash', 'crash')]


def _blocked_day(world, on, stacks, times=3, hours=3):
    for window in range(hours * 12):
        world.demand(world.at(on, 9, window * 300), 50)
    for index in range(stacks):
        for repeat in range(times):
            world.blocked(world.at(on, 9, 60 + index * 7 + repeat * 600),
                          f'{SYSTEM_STACK}module_{index}.py:10(work)', ' gc_overlap=false')


def test_a_loop_blocked_everywhere_is_one_item_and_a_few_stacks_stay_named(world):
    world.release(world.at(day(9), 0), 'aaaaaaa1')
    _blocked_day(world, day(10), 1, times=1)
    world.release(world.at(day(11), 0), 'bbbbbbb2')
    _blocked_day(world, day(11), engine.MAX_STACKS)
    assert sorted(row['signature'] for row in world.run(day(11)).values()) == [
        f'gateway:module_{index}.py:work' for index in range(engine.MAX_STACKS)]

    world.release(world.at(day(12), 0), 'ccccccc3')
    _blocked_day(world, day(12), engine.MAX_STACKS + 3)
    items = {row['signature']: row for row in world.run(day(12), now=1_800_000_100).values()}
    assert len(items) == engine.MAX_STACKS + 1
    total = items['gateway:any_stack']
    assert total['state'] == 'suspect' and total['regressed_stats']['rate:medium']['count'] == 24

    # Once filed, the total keeps being tracked on a day with too few stacks to flood.
    world.release(world.at(day(13), 0), 'ddddddd4')
    _blocked_day(world, day(13), 2, times=12)
    items = {row['signature']: row for row in world.run(day(13), now=1_800_000_200).values()}
    assert items['gateway:any_stack']['state'] == 'open'


def test_a_loop_blocked_on_stacks_too_scattered_to_name_is_still_filed(world):
    world.release(world.at(day(9), 0), 'aaaaaaa1')
    _blocked_day(world, day(10), 1, times=1)
    world.release(world.at(day(11), 0), 'bbbbbbb2')
    _blocked_day(world, day(11), 20, times=2)
    [item] = world.run(day(11)).values()
    assert item['signature'] == 'gateway:any_stack' and item['regressed_stats']['rate:medium']['count'] == 40


def test_windows_merge_and_bad_window_files_are_refused(world, tmp_path, capsys):
    windows = engine.Windows([(10, 20), (20, 30), (50, 40), (100, 110)])
    assert windows.spans == [(10, 30), (100, 110)]
    assert [t in windows for t in (9, 10, 29.9, 30, 105, 110)] == [False, True, True, False, True, False]
    path = tmp_path / 'windows.json'
    for content in ('[]', '{"windows": [[1]]}', '{"windows": [[1, NaN]]}', 'nope'):
        path.write_text(content)
        with pytest.raises(SystemExit):
            report.main(['--root', str(world.root), '--day', day(10), '--log', str(world.logs / 'agent.log'),
                         '--ledger-path', str(world.ledger), '--exclude-windows', str(path)])
        assert '--exclude-windows' in capsys.readouterr().err
    assert not world.ledger.exists()


def test_the_report_says_how_long_the_host_was_starved(world, tmp_path, capsys):
    world.latencies(day(10), '2026111001', around(100, 10))
    path = tmp_path / 'windows.json'
    path.write_text(json.dumps({'windows': [[world.at(day(10), 23), world.at(day(10), 26)]]}))
    assert report.main(['--root', str(world.root), '--day', day(10), '--log', str(world.logs / 'agent.log'),
                        '--exclude-windows', str(path)]) == 0
    assert 'Host starved of CPU for 1 h' in capsys.readouterr().out
