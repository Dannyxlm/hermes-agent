"""Ordinary-process obligations use the existing session automation FIFO and receipts."""
import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Optional

from tools.process_registry_delivery import admission_process_events, notification_state, settle_notification

logger = logging.getLogger(__name__)


def acknowledge_process_admission(event, receipt):
    for member in admission_process_events(event):
        settle_notification(member, 'admitted', admission_id=receipt.admission_id, reason='fifo_accepted')


def claim_process_notifications(events):
    """Refund only this attempt's claims when preparation fails before FIFO admission."""
    from persistence.core.errors import AuthorityRefusal
    from tools.process_registry_delivery import settle_notification
    claimed = []
    try:
        for member in events:
            if not settle_notification(member, 'unknown', reason='admission_in_progress', expected_status='pending'):
                raise AuthorityRefusal('outcome_unknown')
            claimed.append(member)
    except (OSError, ValueError, RuntimeError):
        for member in claimed:
            try:
                settle_notification(member, 'pending', reason='admission_not_attempted', expected_status='unknown')
            except (OSError, ValueError, RuntimeError):
                logger.warning('Could not refund unattempted process admission for %s',
                               member.get('session_id'), exc_info=True)
        raise


def reconcile_process_admission(runner, event):
    from gateway.session_automation import completion_admission
    row = completion_admission(runner, event)
    if row is not None:
        settle_notification(event, 'admitted', admission_id=row['admission_id'], reason='fifo_receipt')
    return row


_PROVEN_ADMITTED_REASONS = frozenset({'fifo_accepted', 'fifo_receipt'})


def _owning_profile_duplicate_admission_id(runner, event) -> Optional[str]:
    """Return the owning profile's durable FIFO admission id ONLY when producer identity, route,
    and an admitted owning FIFO receipt (``admitted`` + ``fifo_accepted``/``fifo_receipt``) prove
    an exact duplicate of *event*. Runs inside the owning profile's scope."""
    import json
    from tools.process_registry_delivery import _matches, result_path

    session_id = str(event.get('session_id') or '')
    if not session_id or event.get('started_at') is None:
        return None
    try:
        record = json.loads(result_path(session_id).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, ValueError, OSError):
        return None
    owner_notification = record.get('notification')
    if not isinstance(owner_notification, dict) or not _matches(owner_notification, event):
        return None
    if (
        owner_notification.get('status') == 'admitted'
        and owner_notification.get('reason') in _PROVEN_ADMITTED_REASONS
        and owner_notification.get('admission_id')
    ):
        return str(owner_notification['admission_id'])
    from gateway.session_automation import completion_admission
    row = completion_admission(runner, event)
    if row is not None and row.get('admission_id'):
        admission_id = str(row['admission_id'])
        owner_event = dict(owner_notification.get('event') or {})
        if owner_event:
            settle_notification(owner_event, 'admitted', admission_id=admission_id, reason='fifo_receipt')
        return admission_id
    return None


def _reconcile_or_park_cross_home_copy(runner, event, *, copy_home: Path, owner_home: Path) -> None:
    """Handle a process-completion receipt whose ``_process_result_home`` is another served profile
    home on this gateway than the routed owning profile.

    Reconciles the conflicting copy ONLY when the owning profile proves an exact duplicate via
    producer identity, route, and durable FIFO acceptance; otherwise visibly parks the copy in its
    home as ``unknown`` (``cross_home_mismatch_parked``) without hot replay, deletion, or
    cross-profile delivery.
    """
    from gateway.run import _profile_runtime_scope
    from tools.process_registry_delivery import PARKED_CROSS_HOME_REASON, parked_cross_home_notification

    admission_id = _owning_profile_duplicate_admission_id(runner, event)
    with _profile_runtime_scope(copy_home, hydrate_secrets=False):
        try:
            copy_state = notification_state(event)
        except ValueError:
            logger.warning(
                'Cross-home process completion %s in %s has unavailable/mismatched receipt; skipping replay',
                event.get('session_id'), copy_home,
            )
            return
        if copy_state is None or copy_state['status'] in {'admitted', 'terminal'}:
            return
        if admission_id is not None:
            settle_notification(
                event, 'admitted', admission_id=admission_id, reason='cross_home_duplicate_reconciled',
            )
            logger.info(
                'Reconciled cross-home duplicate process completion %s in %s against admitted owning '
                'receipt in %s (admission_id=%s)',
                event.get('session_id'), copy_home, owner_home, admission_id,
            )
            return
        if parked_cross_home_notification(copy_state):
            return
        settle_notification(event, 'unknown', reason=PARKED_CROSS_HOME_REASON)
        logger.warning(
            'Parked ambiguous cross-home process completion %s in %s (routed to %s without matching '
            'admitted owning FIFO receipt; preserved on disk without cross-profile delivery)',
            event.get('session_id'), copy_home, owner_home,
        )


async def deliver_process_completion(runner, text, event, *, sibling_claims=()):
    """Reconcile before target classification: even /new cannot undo an accepted FIFO input.

    An unknown request with no receipt stays unknown. No timeout, empty lookup, retry
    budget or in-memory dedup marker authorizes repeating its side effects.
    """
    if event.get('type') == 'completion' and event.get('_process_result_home'):
        from hermes_constants import get_hermes_home
        copy_home = validated_process_result_home(runner, event)
        owner_home = get_hermes_home().resolve()
        if copy_home is not None and copy_home.resolve() != owner_home:
            return _reconcile_or_park_cross_home_copy(
                runner, event, copy_home=copy_home.resolve(), owner_home=owner_home,
            )
    state = notification_state(event)
    if state is None:
        return await runner._deliver_completion_notification_scoped(text, event, sibling_claims=sibling_claims)
    if state['status'] in {'admitted', 'terminal'}:
        return None
    from tools.process_registry_delivery import parked_cross_home_notification, uncertain_legacy_notification
    if uncertain_legacy_notification(state) or parked_cross_home_notification(state):
        return None  # No FIFO was attempted or cross-home mismatch is visibly parked.
    from gateway.session_local_recovery import restore_completion_route
    restore_completion_route(runner, str(event.get('session_key') or ''))
    from gateway.session_detached import follow_detached_pin
    event = await follow_detached_pin(runner, event)
    if reconcile_process_admission(runner, event) is not None:
        return True
    if state['status'] == 'unknown':
        return False
    from terminal_backends.process_registry import process_registry
    from agent.completion_notices.rendering import should_surface_notification
    if (not should_surface_notification(event)
            or process_registry.is_completion_consumed(event['session_id'])):
        settle_notification(event, 'terminal', reason='suppressed_or_consumed')
        return None
    parent = str(event.get('parent_session_id') or '')
    if parent:
        verdict = await runner._classify_completion_target(parent, str(event.get('session_key') or ''))
        if verdict == 'terminal':
            settle_notification(event, 'terminal', reason='target_gone')
            return None
        if verdict == 'retry':
            return False
    # A legacy adapter has no queryable FIFO receipt. Keep the obligation pending,
    # rather than declare a volatile callback a durable acceptance.
    from gateway.session_authorities import active_authority
    if active_authority(runner) is None:
        return False
    return await runner._deliver_completion_notification_scoped(text, event, sibling_claims=sibling_claims)


async def drain_recovered_process_completions(runner, target_queue):
    """Recovered processes no longer have polling watchers. The existing idle drain owns them."""
    events, keep = [], []
    while not target_queue.empty():
        event = target_queue.get_nowait()
        (events if event.get('_process_completion_recovery') else keep).append(event)
    for event in keep:
        target_queue.put(event)
    from agent.completion_notices.rendering import format_process_notification
    retry = []
    for index, event in enumerate(events):
        if event.get('_process_next_retry_at', 0) > time.monotonic():
            retry.append(event)
            continue
        try:
            result = await runner._deliver_completion_notification(format_process_notification(event), event)
        except asyncio.CancelledError:
            for waiting in [*retry, *events[index:]]:
                target_queue.put(waiting)
            raise
        except Exception:
            logger.warning('Recovered process notification failed for %s', event.get('session_id'), exc_info=True)
            result = False
        if result is False:
            step = min(int(event.get('_process_retry_step') or 0) + 1, 8)
            event['_process_retry_step'] = step
            event['_process_next_retry_at'] = time.monotonic() + min(2 ** step, 300)
            retry.append(event)
    return retry


def validated_process_result_home(runner, evt: dict) -> Optional[Path]:
    """Return *evt*'s ``_process_result_home`` when it matches a served profile home on this gateway.

    Foreign or parked/unserved homes return ``None`` so unserved receipts keep retry isolation and
    never misclassify or get dropped under the wrong profile."""
    raw_home = evt.get("_process_result_home")
    if not isinstance(raw_home, str) or not raw_home.strip():
        return None
    from hermes_constants import hermes_home_key
    try:
        target_key = hermes_home_key(raw_home)
    except OSError:
        return None
    registry = getattr(runner, "session_authorities", None)
    if registry is not None:
        authority = registry.for_home(target_key)
        return Path(authority.profile_id) if authority is not None else None
    authority = getattr(runner, "session_authority", None)
    if authority is not None and hermes_home_key(authority.profile_id) == target_key:
        return Path(authority.profile_id)
    config = getattr(runner, "config", None)
    if getattr(config, "multiplex_profiles", False):
        from gateway.run import _multiplex_profile_homes
        for _name, home in _multiplex_profile_homes(config):
            if hermes_home_key(home) == target_key:
                return Path(home)
    return None


def completion_event_scope(runner, evt: dict, raw_sid_fn):
    """Profile runtime scope of the session a completion event targets (a no-op context when the
    event is the default profile's or the scope is already installed)."""
    from gateway.run import _async_profile_runtime_scope
    from hermes_constants import get_hermes_home_override, hermes_home_key
    source = runner._build_process_event_source(evt)
    if source is None or not getattr(source, "profile", None):
        result_home = validated_process_result_home(runner, evt)
        if result_home is not None:
            override = get_hermes_home_override()
            if override is not None and hermes_home_key(override) == hermes_home_key(result_home):
                return contextlib.nullcontext()
            return _async_profile_runtime_scope(result_home)
        raw_sid = raw_sid_fn(evt)
        if raw_sid and getattr(getattr(runner, "config", None), "multiplex_profiles", False):
            return runner._served_api_server_event_scope(evt, raw_sid)
        # No routed profile: the launch profile's own completion. Bind ITS scope once the
        # process multiplexes — unscoped, a fail-closed ledger read raises on a legitimate
        # launch-profile event (no-op while single-profile).
        from tui_gateway.launch_profile_policy import async_launch_profile_scope_if_multiplexed
        return async_launch_profile_scope_if_multiplexed()
    profile_home = runner._resolve_profile_home_for_source(source)
    if get_hermes_home_override() == str(profile_home):
        return contextlib.nullcontext()  # already inside this profile's scope
    return _async_profile_runtime_scope(profile_home)
