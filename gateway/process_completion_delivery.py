"""Ordinary-process obligations use the existing session automation FIFO and receipts."""
import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Optional

from terminal_backends.process_registry_finish import being_filed
from terminal_backends.process_registry_results import RESULT_RETENTION_SECONDS
from tools.process_launches import end_wait
from tools.process_registry_delivery import UNSETTLED, admission_process_events, notification_state, result_path, settle_notification

logger = logging.getLogger(__name__)


async def filed_process(registry, process_id):
    """``registry.get``, but one that just ended is returned only once its receipt is written: that receipt decides,
    and records, how the notice is delivered."""
    while being_filed(session := registry.get(process_id)):
        await asyncio.sleep(0.05)
    return session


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


async def recover_claimed_receipt(runner, event) -> str:
    """What became of a receipt claimed for an admission nobody finished: a crash fell between the claim and the
    commit. The brief's wait settles it. ``admitted``: the FIFO has the turn after all. ``retry``: the wait is still
    open, so no turn was taken and the receipt is offered again. ``released``: the wait ended, and nothing may run.
    ``unknown``: nothing proves that no turn was taken: no brief ever waited, or an admission is on its way right now."""
    from gateway.session_authorities import active_authority
    from gateway.session_automation import _heartbeat_lock
    from gateway.session_persistence import authority_persistence
    admitting = _heartbeat_lock(runner)
    if admitting.locked():
        return 'unknown'  # asked again later: waiting here would hold up every other result
    async with admitting:  # released before a retry, whose admission takes it again
        if reconcile_process_admission(runner, event) is not None:
            return 'admitted'
        authority = active_authority(runner)
        if authority is None:
            return 'unknown'
        wait = await asyncio.to_thread(authority_persistence(authority).sessions.get_wait,
                                       'process:' + str(event.get('session_id') or ''))
        if wait is None or not (wait.awaited or wait.continuation_admission_id is None):
            return 'unknown'
        status, reason, fate = (('pending', 'wait_still_open', 'retry') if wait.awaited
                                else ('terminal', 'wait_released', 'released'))
        return fate if settle_notification(event, status, reason=reason, expected_status='unknown') else 'unknown'


def give_up_waits(event, reason='undeliverable') -> None:
    """No turn will ever carry these results: end the waits on them, so the thread's lead is told instead."""
    from hermes_constants import get_hermes_home
    if not event.get('awaited'):
        return
    identities = [json.loads(raw) for raw in event.get('_automation_identities') or ()]
    processes = {event.get('session_id'), *(i[1] for i in identities if i[0] == 'completion')}
    for process_id in sorted(filter(None, processes)):
        end_wait(event.get('_process_result_home') or get_hermes_home(), 'process:' + process_id, reason)


def drop_refused_completion(event, reason) -> None:
    """A permanent refusal never succeeds on retry: settle every receipt the batch carries, each on its own."""
    session_id = str(event.get('session_id') or event.get('parent_session_id') or '?')
    logger.warning('Dropping completion notification for session %s: permanent refusal (%s)', session_id, reason)
    try:
        members = admission_process_events(event) or [event]
    except ValueError:
        members = [event]
    for member in members:
        try:
            settle_notification(member, 'terminal', reason=reason)
        except ValueError:
            logger.warning('Could not settle process notification receipt for %s after permanent refusal (%s)',
                           member.get('session_id') or session_id, reason, exc_info=True)
    if reason != 'wait_released':  # that one has already ended
        give_up_waits(event)


_PROVEN_ADMITTED_REASONS = frozenset({'fifo_accepted', 'fifo_receipt'})


def _owning_profile_duplicate_admission_id(runner, event) -> Optional[str]:
    """Return the owning profile's durable FIFO admission id ONLY when producer identity, route,
    and an admitted owning FIFO receipt (``admitted`` + ``fifo_accepted``/``fifo_receipt``) prove
    an exact duplicate of *event*. Runs inside the owning profile's scope."""
    from tools.process_registry_delivery import _matches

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


async def _reconcile_or_park_cross_home_copy(runner, event, *, copy_home: Path, owner_home: Path) -> None:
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
    await asyncio.to_thread(give_up_parked_wait, event, owner_home)


def give_up_parked_wait(event, owner_home) -> None:
    """The result was filed with another profile and stays parked there. Its thread will not get it, unless the
    owner has a copy of its own that is still on its way. Runs in the owner's scope, with no admission found there."""
    try:
        record = json.loads(result_path(str(event.get('session_id') or '')).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, ValueError):
        record = {}
    if (record.get('notification') or {}).get('status') not in UNSETTLED:
        end_wait(owner_home, 'process:' + str(event['session_id']), 'undeliverable')


def _stored_local_chat(authority, sid):
    """``(owner id, route, leased)`` of the local chat whose stored segment *sid* is; None for an API, messaging or
    unknown session. The route is empty without a receipt this gateway can mount. ``leased``: a backend has the chat
    open (an unreadable registry proves nothing, so it counts as leased)."""
    from gateway.session_local_recovery import owned_receipt
    from gateway.session_persistence import authority_persistence
    from hermes_cli.active_sessions import ActiveSessionRegistryError, active_session_registry_snapshot
    from persistence.authority.vocabulary import LEGACY_LOCAL_SOURCES
    store = authority_persistence(authority)
    row = store.sessions.get(sid)
    if row is None or row.source not in LEGACY_LOCAL_SOURCES | {'local'}:
        return None
    lineage = store.lineage.lineage(sid) or (sid,)
    segments = store.bindings.conversation_ids(lineage[0])
    try:
        route = owned_receipt(authority, segments[0])[2]
    except (KeyError, TypeError, ValueError, AttributeError):  # the refusals ``prepare_local_session`` names
        route = ''
    try:
        leases = active_session_registry_snapshot(store.scope.profile_dir)
    except (ActiveSessionRegistryError, OSError):
        return segments[0], route, True
    return segments[0], route, not {sid, *lineage, *segments}.isdisjoint(lease['session_id'] for lease in leases)


async def follow_local_chat(runner, event):
    """``(event, ready)``: a process event under a bare session id, on the route of the local chat that id names.

    A dashboard/Desktop backend keys its chat's processes by the bare session id, exactly as the API server does, so
    the stored session decides which it is, never the shape of the key. ``ready`` is False while only that backend
    can deliver: it has the chat open and its own poller hands the result over once the running turn ends, or the
    chat was never adopted here. The event then stays pending, and the receipt's claim keeps the two from both
    delivering it. None: never adopted here, and no backend has it open either. Runs in the owning profile's scope,
    so another profile's id names no chat here."""
    from gateway.run_notifications import _raw_process_event_session_id
    from gateway.session_authorities import active_authority
    from gateway.session_local_recovery import restore_completion_route
    sid, authority = _raw_process_event_session_id(event), active_authority(runner)
    if not sid or authority is None or event.get('type') == 'async_delegation':  # those have their own ledger
        return event, True
    chat = await asyncio.to_thread(_stored_local_chat, authority, sid)
    if chat is None:
        return event, True
    owner, route, leased = chat
    if not route:
        return event, False if leased else None
    if not leased:
        restore_completion_route(runner, route)
    return {**event, 'session_key': route}, not leased and owner in authority.sessions


def _give_up_ownerless(event) -> bool:
    """Nobody can deliver this result now. Past the retention time nobody is expected to: pending receipts are never
    pruned, so it would be offered forever, and start a stale turn if its chat were adopted much later."""
    if result_path(event['session_id']).stat().st_mtime >= time.time() - RESULT_RETENTION_SECONDS:
        return False
    if not settle_notification(event, 'terminal', reason='owner_gone', expected_status='pending'):
        return False
    give_up_waits(event)
    return True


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
            return await _reconcile_or_park_cross_home_copy(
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
    event, ready = await follow_local_chat(runner, event)
    if reconcile_process_admission(runner, event) is not None:
        return True
    if state['status'] == 'unknown':
        fate = await recover_claimed_receipt(runner, event)
        if fate != 'retry':
            return {'admitted': True, 'released': None}.get(fate, False)
    from terminal_backends.process_registry import process_registry
    from agent.completion_notices.rendering import should_surface_notification
    consumed = process_registry.is_completion_consumed(event['session_id'])
    if consumed or not should_surface_notification(event):
        settle_notification(event, 'terminal', reason='suppressed_or_consumed')
        if not consumed:
            await asyncio.to_thread(give_up_waits, event)
        return None
    if ready is None and await asyncio.to_thread(_give_up_ownerless, event):
        return None
    if not ready:
        return False
    parent = str(event.get('parent_session_id') or '')
    if parent:
        verdict = await runner._classify_completion_target(parent, str(event.get('session_key') or ''))
        if verdict == 'terminal':
            settle_notification(event, 'terminal', reason='target_gone')
            await asyncio.to_thread(give_up_waits, event)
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


async def drain_awaited_completions(runner):
    """Deliver the results threads wait on that no watcher will: receipts restored after a restart, and exits whose
    watcher was refused too often."""
    from terminal_backends.process_registry import process_registry
    queue = process_registry.awaited_completion_queue
    for event in await drain_recovered_process_completions(runner, queue):
        queue.put(event)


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
