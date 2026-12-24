"""Shared launch titles and terminal causes from execution receipts."""

TERMINAL_CAUSES = frozenset({'success', 'error', 'user_stop', 'parent_stop', 'owner_restart', 'failed_start', 'unknown'})
GATEWAY_SHUTDOWN = 'Gateway shutting down'
GATEWAY_RESTART = 'Gateway restarting'
RESTART_END_REASONS = frozenset({'startup_orphan_reap', 'owner_restart'})
CONTINUATION_END_REASONS = frozenset({'compression', 'compression_in_place'})
#: A thread brief's request id: a message another chat's ``thread`` tool sent.
BRIEF_PREFIX = 'thread-'
#: How long a brief may be owed a background result.
WAIT_LIMIT_S = 24 * 3600
#: Open waits plus follow-up turns one brief may have.
MAX_FOLLOW_UPS = 8


def is_brief(request_id):
    return str(request_id or '').startswith(BRIEF_PREFIX)


def result_cause(result, *, stop_cause=None, outcome=None):
    value = (result or {}).get('result', result or {})
    if value.get('interrupted') or outcome == 'interrupted':
        recorded = value.get('terminal_cause') or stop_cause
        if recorded in TERMINAL_CAUSES:
            return recorded
        return {GATEWAY_RESTART: 'owner_restart', GATEWAY_SHUTDOWN: 'parent_stop'}.get(
            value.get('interrupt_message'), 'unknown')
    if value.get('failed') or value.get('error') or outcome in {'failed', 'rejected'}:
        return 'error'
    if value.get('completed') is True or outcome == 'completed':
        return 'success'
    if value.get('completed') is False:
        return 'error'
    return 'unknown'


def short_title(title):
    return title if title is None or len(title) <= 40 else title[:39] + '…'


def waiting_phrase(waits, *, now=None):
    """What a thread waits on, the one wording every surface uses: ``waiting on 2 background processes: just build;
    npm test``. ``now`` adds how long each has been awaited."""
    waits = list(waits)
    named = [' '.join(str(wait['title'] or wait['process_id']).split())
             + ('' if now is None else f', {_age(now - (wait["awaited_at"] or now))}') for wait in waits[:3]]
    more = [f'{len(waits) - 3} more'] if len(waits) > 3 else []
    return f'{waiting_count(len(waits))}: {"; ".join(named + more)}'


def waiting_count(count):
    return f'waiting on {count} background process{"" if count == 1 else "es"}'


def _age(seconds):
    minutes = max(0, int(seconds // 60))
    return f'{minutes}m' if minutes < 60 else f'{minutes // 60}h {minutes % 60}m'


def process_cause(session):
    if session.completion_reason == 'failed_start' or session.termination_source == 'failed_start':
        return 'failed_start'
    if session.completion_reason == 'killed':
        if session.termination_source == 'gateway_restart':
            return 'owner_restart'
        if session.termination_source in {'process.kill', 'process.stop', 'slash.stop', 'cli.stop'}:
            return 'user_stop'
        return 'parent_stop'
    if session.completion_reason == 'lost' or (session.completion_reason == 'already_exited' and session.exit_code is None):
        return 'unknown'
    return ('success' if session.exit_code == 0 else 'error') if session.exit_code is not None else 'unknown'
