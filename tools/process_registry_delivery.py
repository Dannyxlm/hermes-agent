"""Notification disposition stored in the producer's existing completed-result receipt.

``pending`` proves no admission was attempted. ``unknown`` is written before crossing
that boundary: only an exact FIFO receipt can settle it, never age or a missing ACK.
Old result files have no such proof and are deliberately not replayed.
"""
import json
import logging
import re
from pathlib import Path

from gateway.session_finite import current_continuation
from hermes_constants import get_hermes_home
from hermes_cli.active_sessions import _FileLock
from terminal_backends.process_registry_results import OWNER_UNAVAILABLE, completed_result_record, save_completed_record
from terminal_backends.teardown_scope import profile_home_scope
from tools.process_launches import end_process_wait
from utils import atomic_json_write


UNSETTLED = frozenset({'pending', 'unknown'})
PARKED_CROSS_HOME_REASON = 'cross_home_mismatch_parked'
logger = logging.getLogger(__name__)


def uncertain_legacy_notification(state):
    """No durable FIFO was involved, so there is nothing a later scan can reconcile."""
    return state.get('status') == 'unknown' and state.get('reason') in {
        'legacy_consumer_handoff', 'volatile_delivery_after_persistence_failure'}


def parked_cross_home_notification(state):
    """An unresolved cross-home copy parked visibly so it does not hot-replay or cross profiles."""
    return state.get('status') == 'unknown' and state.get('reason') == PARKED_CROSS_HOME_REASON


def result_path(session_id, home=None):
    if not re.fullmatch(r'proc_[\w]+', session_id):
        raise ValueError('invalid process result id')
    return (home or get_hermes_home()) / 'logs' / 'process-results' / f'{session_id}.json'


def completion_event(session, *, durable=False):
    from terminal_backends.process_registry import _completion_output, _redact_process_result
    from tools.process_launches import fields
    event = {
        'type': 'completion', 'session_id': session.id, 'session_key': session.session_key,
        '_process_result_route': session.session_key,
        'parent_session_id': session.parent_session_id, '_process_result_parent': session.parent_session_id,
        'task_id': session.task_id,
        'owner_task_id': session.owner_task_id, 'command': session.command,
        'started_at': session.started_at, 'exit_code': session.exit_code,
        'completion_reason': session.completion_reason, 'termination_source': session.termination_source,
        **fields(session), **_completion_output(session),
        **{key: getattr(session, 'watcher_' + key) for key in (
            'platform', 'chat_id', 'user_id', 'user_name', 'thread_id', 'message_id')},
        '_process_result_home': str(Path(session.owner_profile_home or get_hermes_home()).resolve()),
    }
    if session.awaited:
        event['awaited'] = True  # a thread's brief waits for it: only the gateway may deliver it
    if session.handoff_note:
        event['handoff_note'] = session.handoff_note
    if session._result_persistence_error and not durable:
        event['_process_result_durability_error'] = session._result_persistence_error
    if durable:
        from agent.redact import redact_sensitive_text, redact_terminal_output
        event["output"] = redact_terminal_output(event["output"], event["command"], force=True)
        event["command"] = redact_sensitive_text(event["command"], code_file=True, force=True)
    else:
        _redact_process_result(event)
    return event


def live_event_fields(session):
    """What ties the event a watcher builds to its process's receipt. A thread's process may have been handed over
    since the watcher was built, and a receipt in another profile's home is never its own."""
    fields = {}
    if error := getattr(session, '_result_persistence_error', ''):
        fields['_process_result_durability_error'] = error
    if getattr(session, 'awaited', False):
        fields.update(awaited=True, session_key=session.session_key, parent_session_id=session.parent_session_id,
                      _process_result_home=str(Path(session.owner_profile_home).resolve()))
    return fields


def new_notification(session):
    status, reason = _first_disposition(session)
    return {'identity': ['completion', session.id, session.started_at], 'status': status,
            'event': completion_event(session, durable=True), 'admission_id': None, 'reason': reason}


def _first_disposition(session):
    if session._notification_consumed:
        return 'terminal', 'consumed'
    error = session._result_persistence_error
    if not error or error == OWNER_UNAVAILABLE:  # a turn starts in the owner's scope, which could not be entered
        return 'pending', None
    if session.awaited:  # delivered live or not, the brief's wait proves it (``recover_claimed_receipt``)
        return 'unknown', 'admission_in_progress'
    return 'unknown', 'volatile_delivery_after_persistence_failure'


def _matches(notification, event):
    return (notification.get('identity') == ['completion', event.get('session_id'), event.get('started_at')]
            and notification.get('event', {}).get('parent_session_id') == event.get(
                '_process_result_parent', event.get('parent_session_id'))
            and notification.get('event', {}).get('session_key') == event.get(
                '_process_result_route', event.get('session_key')))


def notification_state(event):
    """Read only in the owning profile; an event from another store cannot settle this one."""
    if event.get('type') != 'completion':
        return None
    home = event.get('_process_result_home')
    if home and Path(home).resolve() != get_hermes_home().resolve():
        raise ValueError('process notification profile mismatch')
    if event.get('_process_result_durability_error'):
        return None  # Live-only fallback: do not pretend there is a valid producer receipt.
    try:
        record = json.loads(result_path(str(event.get('session_id') or '')).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):
        if home:
            raise ValueError('process notification receipt unavailable') from None
        return None
    notification = record.get('notification')
    if notification and _matches(notification, event):
        return notification
    if home:
        raise ValueError('process notification receipt identity mismatch')
    return None


def settle_notification(event, status, *, admission_id=None, reason=None, expected_status=None):
    """Update an exact producer receipt, preserving both result and terminal dispositions."""
    if status not in {'pending', 'unknown', 'admitted', 'terminal'}:
        raise ValueError('invalid process notification disposition')
    if event.get('_process_result_home'):
        notification_state(event)  # Validate ownership even when this profile has no result directory.
    try:
        path = result_path(str(event.get('session_id') or ''))
    except ValueError:
        return False
    if not path.parent.exists():
        return False
    with _FileLock(path.parent.with_suffix('.lock')):
        notification = notification_state(event)
        if (notification is None or notification['status'] not in UNSETTLED
                or (expected_status is not None and notification['status'] != expected_status)):
            return False
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        record['notification'] = {**notification, 'status': status, 'admission_id': admission_id,
                                  'reason': reason}
        atomic_json_write(path, record, mode=0o600)
        return True


def admission_process_events(event):
    """The exact same-owner result receipts carried by one existing completion batch."""
    events = [event] if notification_state(event) is not None else []
    primary = (event.get('_process_result_route', event.get('session_key')),
               event.get('_process_result_parent', event.get('parent_session_id')))
    for raw in event.get('_automation_identities') or ():
        identity = json.loads(raw)
        if len(identity) != 3 or identity[0] != 'completion' or identity[1] == event.get('session_id'):
            continue
        try:
            record = json.loads(result_path(identity[1]).read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            continue  # Legacy siblings need no producer receipt.
        notification = record.get('notification') or {}
        sibling = notification.get('event') or {}
        if (notification.get('identity') == identity
                and (sibling.get('session_key'), sibling.get('parent_session_id')) == primary):
            events.append(sibling)
    return events


def legacy_notification_ready(event):
    """Volatile legacy consumers cannot reconcile an uncertain prior handoff."""
    try:
        state = notification_state(event)
    except ValueError:
        # Missing/pruned or mismatched receipts are not permission to replay. One stale
        # event must not abort the drain and discard other already-popped notices.
        logger.warning('Skipping unavailable process notification %s', event.get('session_id'), exc_info=True)
        return False
    return state is None or state['status'] == 'pending'


def legacy_notification_handoff(event):
    try:
        if notification_state(event) is None:
            return True
        return settle_notification(event, 'unknown', reason='legacy_consumer_handoff', expected_status='pending')
    except ValueError:
        # Another consumer may settle and prune between readiness and the CAS.
        logger.warning('Skipping unavailable process handoff %s', event.get('session_id'), exc_info=True)
        return False


def legacy_notification_submitted(event, accepted):
    """A positive volatile handoff is terminal, not a durable FIFO admission or consumption.

    An explicit refusal proves no turn was accepted and permits retry. An exception
    does not: the pre-handoff unknown must survive without blind replay.
    """
    if notification_state(event) is not None:
        settle_notification(event, 'terminal' if accepted else 'pending',
                            reason='legacy_submit_accepted' if accepted else 'legacy_submit_refused',
                            expected_status='unknown')


def mark_completion_consumed(registry, session):
    registry._completion_consumed.add(session.id)
    session._notification_consumed = True
    if not session.notify_on_complete:
        return
    with profile_home_scope(session.owner_profile_home or None) as owned:
        if owned:  # otherwise the checkpoint files it, consumed, at the next boot
            _persist_consumption(session)
    end_process_wait(session, 'consumed', consumer=current_continuation().admission_id)


def _persist_consumption(session):
    # A waiter can observe exit before the producer writes its first result. Publish its
    # consumption at the same file-lock boundary now; a stale producer snapshot then merges
    # that terminal fact rather than resurrecting a pending notice after restart.
    try:
        event = {'type': 'completion', 'session_id': session.id, 'started_at': session.started_at,
                 'parent_session_id': session.parent_session_id, 'session_key': session.session_key}
        if not settle_notification(event, 'terminal', reason='consumed', expected_status='pending'):
            save_completed_record(completed_result_record(session))
    except (OSError, ValueError, RuntimeError):
        # The output read succeeded. Keep volatile consumption, but do not claim that
        # the receipt was settled; another successful observation can persist it later.
        logger.warning('Could not persist process result consumption for %s', session.id, exc_info=True)


def _offered(target_queue):
    with target_queue.mutex:
        return {(event.get("_process_result_home"), "completion", event.get("session_id"), event.get("started_at"))
                for event in target_queue.queue if event.get("type") == "completion"}


def restore_process_completions(target_queue, awaited_queue=None):
    """Offer pending obligations and unknown receipt reconciliations, never old ambiguous history. What a thread's
    brief waits on goes to *awaited_queue*; a caller without one (a CLI, a dashboard) leaves it for the gateway."""
    from terminal_backends.process_registry_results import _result_paths
    offered = _offered(target_queue) | (_offered(awaited_queue) if awaited_queue is not None else set())
    count = 0
    for path in _result_paths():
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue  # A now-settled history receipt was pruned by another writer.
        notification = record.get('notification') or {}
        if (notification.get('status') not in UNSETTLED
                or uncertain_legacy_notification(notification)
                or parked_cross_home_notification(notification)):
            continue
        event = notification['event']
        identity = (str(get_hermes_home().resolve()), *notification['identity'])
        if identity in offered or not _matches(notification, event):
            continue
        queue = awaited_queue if event.get('awaited') else target_queue
        if queue is None:
            continue
        queue.put({**event, 'restored': True, '_process_completion_recovery': True})
        offered.add(identity)
        count += 1
    return count
