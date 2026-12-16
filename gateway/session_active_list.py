"""``session.active_list`` on the session authority: the live state of the turns it owns.

Desktop's silent-turn check (``session-states.ts`` ``onEventSilence``) and its sidebar poll read
this verb. Unregistered here, the WS fell back to the legacy sidecar's handler, which lists only
the sidecar's own ``_sessions`` and never an authority-owned session: a foreground tool quiet for
45 s read as a reaped turn, and Desktop painted "Hermes ended this turn without a reply" over a
turn that was still running. Rows keep ``server._session_live_item``'s shape; ``id`` and
``session_key`` are both the session id, as ``session.resume`` reports them.
"""
from __future__ import annotations

import asyncio

from persistence.core.errors import AuthorityRefusal


def _status(live, handle, pending) -> str:
    if handle.execution_state == 'running':
        from gateway.session_server_requests import open_requests
        sid = handle.ref.session_id
        # A question holds the turn: a shared control (approval) or a viewer request (clarify batch,
        # sudo, secret, vault) still open on the stream. Read-only: a poll must not prune (``snapshot``
        # with this listing's generation would settle a successor turn's prompts, and it is the viewer's).
        asked = live.controls.waiting_kinds() or open_requests(live.event_stream, sid)
        return 'waiting' if asked else 'working'
    # Admitted, not yet claimed by the drain: the turn exists, its agent has not started.
    return 'starting' if any(row['status'] == 'queued' for row in pending) else 'idle'


def _statuses(entries) -> list[str]:
    """Worker thread: a running turn's status takes its stream lock and the approval and viewer-request
    locks, which the turn's own thread holds while it asks."""
    return [_status(entry.live, entry.handle, entry.pending) for entry in entries]


async def active_list(connection, ref, params):
    if set(params) - {'profile', 'current_session_id'}:
        raise AuthorityRefusal('invalid_params')
    if 'session:read' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    from gateway.session_history_mount import LISTED_BINDINGS
    from gateway.session_live_listing import live_entries, _mounts, _readable
    from persistence.conversation.sessions import INTERNAL_LISTING_SOURCES
    authority = connection.authority
    current = str(params.get('current_session_id') or '')
    # The same population as the live ``session.list`` feed, hidden chats included: a hidden chat open
    # in a pane still needs its turn's liveness.
    entries = [entry for entry in await live_entries(authority, connection.actor)
               if entry.row.get('source') not in INTERNAL_LISTING_SOURCES and not entry.closed]
    if not entries:
        return {'sessions': []}
    # Neither the repository lock nor a status lock belongs on the event loop.
    def read_details():
        from tui_gateway.profile_roster_cache import cached_projection, store_signature
        store = authority.persistence
        ids = tuple(entry.session_id for entry in entries)
        home = store.scope.profile_dir
        signature = store_signature(home)

        def parents():
            return store.lineage.thread_parents(list(ids), include_continuations=True)

        # Never cache statuses, membership or the authorization below.
        key = ('session.active_list', home, authority.epoch, ids, signature)
        lineage = cached_projection(key, parents) if signature else parents()
        return lineage, _statuses(entries)

    def read_bindings(mounts):
        return authority.persistence.bindings.history_bindings(mounts)

    parents, statuses = await asyncio.to_thread(read_details)
    # Reauthorize against fresh bindings AFTER the status read. A view of imported history
    # otherwise runs one synchronous SQLite query per mounted chat on the event loop.
    ids = [entry.session_id for entry in entries]
    bindings = {}
    while not (authority.retiring or authority.retired) and (mounts := _mounts(authority, ids, bindings)):
        bindings |= await asyncio.to_thread(read_bindings, mounts)
    if authority.retiring or authority.retired:
        return {'sessions': []}
    token = LISTED_BINDINGS.set(bindings)
    try:
        visible = [(entry, status) for entry, status in zip(entries, statuses)
                   if authority.sessions.get(entry.session_id) is entry.live
                   and _readable(authority, connection.actor, entry.session_id)]
    finally:
        LISTED_BINDINGS.reset(token)
    rows = []
    for entry, status in visible:
        row = entry.row
        sid, started = entry.session_id, float(row.get('started_at') or 0)
        rows.append({'current': sid == current, 'id': sid, 'session_key': sid,
                     'last_active': float(row.get('ended_at') or started), 'started_at': started,
                     'message_count': int(row.get('message_count') or 0),
                     'model': str(row.get('model') or ''), 'preview': '', 'title': row.get('title') or '',
                     'source': row.get('source'), 'thread_parent_id': parents.get(sid),
                     'status': status})
    return {'sessions': rows}


def _overview_profiles(connections, since):
    """Reuse only the principal-filtered graph. Grants and live controls are per call."""
    from gateway.session_family import _read_profiles
    from tui_gateway.profile_roster_cache import cached_projection, store_signature

    def read():
        return _read_profiles(connections, since=since)

    versions = []
    for name, peer in connections.items():
        home = peer.authority.persistence.scope.profile_dir
        version = store_signature(home)
        if version is None:
            return read()
        versions.append((name, home, peer.authority.epoch, peer.actor.subject,
                         frozenset(peer.actor.capabilities), version))
    return cached_projection(('authority.family.overview', tuple(versions), since), read)


async def family_overview(connection, ref, params):
    import time
    from pydantic import ValidationError
    from gateway.session_authorities import require_serving
    from gateway.session_family import _connections, _resident_sessions, _live_signals
    from hermes_family import Family
    from tui_gateway.contracts.family import FamilyOverviewParams
    try:
        options = FamilyOverviewParams.model_validate(params, strict=True)
    except ValidationError as exc:
        raise AuthorityRefusal('invalid_params') from exc
    connections, unavailable = await asyncio.to_thread(_connections, connection)
    since = options.since if options.since is not None else (int(time.time() - 43200) // 60) * 60
    profiles, failed = await asyncio.to_thread(_overview_profiles, connections, since)
    residents = _resident_sessions(connections)

    def project():
        signals = _live_signals(connections, profiles, residents)
        family = Family(profiles, live=signals, unavailable_profiles=unavailable + failed)
        return family.overview(since=options.since, coming_up_within=options.coming_up_within)

    result = await asyncio.to_thread(project)
    for peer in connections.values():
        require_serving(peer.authority)
    return result
