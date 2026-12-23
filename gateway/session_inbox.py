"""The Inbox (``cron/inbox.py``) on the canonical gateway: list, mark-read, and continuing an item.

``inbox.list`` / ``inbox.read`` read and write the owning profile's store only, like every session
method; read state is the session's own ``last_read_at`` watermark, so a second client (the mobile app)
sees the same unread items.

Continuing: a message typed into a FINISHED inbox run is no longer refused ``cron_session_read_only``.
On that first continuation the run's frozen cron policy is re-resolved ONCE as a fresh interactive
session of the continuing client's own surface (``build_policy`` with that source: its toolsets via
``_resolve_toolsets`` / ``platform_toolsets``, its platform and so its platform hint), committed as the
session's next policy generation, and the stored system prompt and ``tools[]`` pin are cleared so the
next turn builds them for that surface. That is the one deliberate prompt-cache break; afterwards the
session is an ordinary chat of that surface and stays byte-stable. A run still executing stays read-only.

Which surfaces may continue an item is ``CONTINUE_SOURCES``, keyed by creation label. The surface itself
is derived only from facts the gateway established (``continuing_surface``, from #154913's
``branch_surface`` by @Doueen), never from request parameters, so a new client (mobile) gets its own
toolset and hint by adding its label here and in ``gateway.session_policy.SURFACES``.
"""
import asyncio
import hashlib
import json
import threading
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path

from persistence.core.errors import AuthorityRefusal
from persistence_assembly import store_location

from cron.inbox import INBOX_MARKER
from gateway.session_inbox_chats import (
    LiveInboxSnapshot,
    authorize_chat_inbox_access,
    can_access_chat_inbox,
    is_eligible_chat_session,
    project_chat_inbox_items,
    snapshot_live_inbox_state,
    sort_unified_inbox_items,
)
from gateway.session_persistence import authority_persistence
from hermes_cli.dashboard_auth.ws_tickets import INTERNAL_PROVIDER
from hermes_cli.sqlite_safe_read import sqlite_data_version_token

# Creation labels whose clients may continue an inbox item (``SURFACES`` key -> continues).
CONTINUE_SOURCES = frozenset({'gui'})
LIST_LIMIT, LIST_MAX = 50, 200
VALID_SCOPES = frozenset({'scheduled', 'chats', 'all'})
# Stamped once an item was continued: its open row is then a chat, not a run still executing.
CONTINUED = 'cron_inbox_continued'


def handlers(connection):
    return {
        'inbox.list': partial(list_items, connection),
        'inbox.read': partial(mark_read, connection),
        'inbox.read_all': partial(read_all_items, connection),
        'inbox.settle': partial(settle_items, connection),
        'inbox.unsettle': partial(unsettle_items, connection),
    }


def continuing_surface(actor, transport):
    """The creation label of the client continuing an item, from what the gateway verified: the Desktop's
    own declaration on a native ticket (``transport.desktop_local``), else the operator capability of a
    dashboard-listener socket (the Web app and a remote Desktop run the Desktop renderer). A native
    ticket without the Desktop's declaration is the CLI or TUI: it holds the operator capability too,
    so that capability alone never makes it ``gui``. The one native ticket that is a renderer's is the
    one the dashboard minted to relay a signed-in client's chat (``relayed_login``, from the ticket's
    grant): that client reached the dashboard's listener, as above."""
    if getattr(transport, 'desktop_local', False):
        return 'gui'
    identity = getattr(transport, 'auth_identity', None) or {}
    # A native ticket is the CLI/TUI here (the Desktop said ``desktop_local``); the server-internal
    # credential is the dashboard's embedded TUI child. Both hold the operator capability.
    native = identity.get('native_bootstrap') is True and identity.get('relayed_login') is not True
    terminal = native or identity.get('provider') == INTERNAL_PROVIDER
    return 'gui' if not terminal and 'session:operator' in getattr(actor, 'capabilities', ()) else 'cli'


def _item(store, session_id):
    record = store.sessions.get(session_id)
    if record is None or not isinstance(marker := (record.model_config or {}).get(INBOX_MARKER), dict):
        return None
    summary = store.sessions.summary(session_id, compact_rows=True)
    # Unread means a result not yet seen. A continued item is the user's own chat now: its turns move
    # the watermark's activity past the read time, which must not re-badge the Inbox; only an explicit
    # mark-unread (``set_read(False)`` writes the 0 watermark) does.
    continued = bool((record.model_config or {}).get(CONTINUED))
    unread = record.last_read_at == 0 if continued else bool(summary is not None and summary.unread)
    return {'session_id': str(session_id), 'job_id': str(marker.get('job_id') or ''),
            'job_name': str(marker.get('job_name') or marker.get('job_id') or ''),
            'delivered_at': float(marker.get('delivered_at') or 0), 'preview': str(marker.get('preview') or ''),
            'unread': unread, 'running': record.ended_at is None and not continued}


_DEFAULT_ITEM = _item

_INBOX_CACHE_LOCK = threading.Lock()
_INBOX_CACHE_MAX = 64
# (resolved db_path, window_limit) -> (dv_token, global_epoch, path_epoch, items_tuple, unread_count)
_INBOX_CACHE: dict[tuple[str, int], tuple[tuple, int, int, tuple[dict, ...], int]] = {}
# (resolved db_path, actor_auth_key, window_limit) -> (dv_token, global_epoch, path_epoch, live_digest, items_tuple)
_CHAT_INBOX_CACHE: dict[tuple, tuple[tuple, int, int, str, tuple[dict, ...]]] = {}
_INBOX_MUTATION_EPOCHS: dict[str, int] = {}
_INBOX_GLOBAL_EPOCH = 0


def _store_db_path(store) -> Path | None:
    scope = getattr(store, 'scope', None)
    if scope is None:
        return None
    try:
        path = store_location(scope)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if path is None:
        return None
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


def invalidate_inbox_cache(db_path: Path | str | None = None) -> None:
    """Invalidate cached Inbox projections (all profiles when *db_path* is None)."""
    global _INBOX_GLOBAL_EPOCH
    with _INBOX_CACHE_LOCK:
        if db_path is None:
            _INBOX_GLOBAL_EPOCH += 1
            _INBOX_CACHE.clear()
            _CHAT_INBOX_CACHE.clear()
            return
        try:
            key = str(Path(db_path).resolve())
        except OSError:
            key = str(db_path)
        _INBOX_MUTATION_EPOCHS[key] = _INBOX_MUTATION_EPOCHS.get(key, 0) + 1
        for cache_key in [k for k in _INBOX_CACHE if k[0] == key]:
            _INBOX_CACHE.pop(cache_key, None)
        for cache_key in [k for k in _CHAT_INBOX_CACHE if k[0] == key]:
            _CHAT_INBOX_CACHE.pop(cache_key, None)


def _bump_inbox_mutation_epoch(store) -> None:
    db_path = _store_db_path(store)
    invalidate_inbox_cache(db_path)


def _project_row(row) -> dict | None:
    cfg = row.model_config or {}
    marker = cfg.get(INBOX_MARKER)
    if not isinstance(marker, dict):
        return None
    continued = bool(cfg.get(CONTINUED))
    unread = row.last_read_at == 0 if continued else bool(row.unread)
    return {
        'session_id': str(row.session_id),
        'job_id': str(marker.get('job_id') or ''),
        'job_name': str(marker.get('job_name') or marker.get('job_id') or ''),
        'delivered_at': float(marker.get('delivered_at') or 0),
        'preview': str(marker.get('preview') or ''),
        'unread': unread,
        'running': row.ended_at is None and not continued,
    }


def _inbox_revision(
    items: list[dict] | tuple[dict, ...],
    unread_count: int,
    *,
    counts: dict[str, int] | None = None,
    scope: str | None = None,
) -> str:
    body: dict = {'items': items, 'unread_count': unread_count}
    if counts is not None:
        body['counts'] = counts
    if scope is not None:
        body['scope'] = scope
    payload = json.dumps(body, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def _parse_scope(params: dict) -> tuple[str, bool]:
    explicit = 'scope' in params and params['scope'] is not None
    scope = params.get('scope') if explicit else 'scheduled'
    if not isinstance(scope, str) or scope not in VALID_SCOPES:
        raise AuthorityRefusal('invalid_params', field='scope', detail="must be 'scheduled', 'chats', or 'all'")
    return scope, explicit


def _parse_id_list(raw, field: str, *, required: bool) -> list[str] | None:
    if raw is None:
        if required:
            raise AuthorityRefusal('invalid_params', field=field, detail=f'must be 1..{LIST_MAX} session ids')
        return None
    if (
        not isinstance(raw, list)
        or (required and not raw)
        or len(raw) > LIST_MAX
        or any(not isinstance(sid, str) or not sid.strip() for sid in raw)
    ):
        raise AuthorityRefusal('invalid_params', field=field, detail=f'must be 1..{LIST_MAX} session ids')
    return [sid.strip() for sid in raw]


def _list_uncached(store) -> tuple[list[dict], int]:
    # One bounded 2-stage query returns the newest LIST_MAX live marked rows (the partial index
    # ``idx_sessions_model_config_key_live`` walks only marked rows ordered by ``started_at DESC, id DESC``,
    # excluding ``end_reason='compression'``), with zero ``flush_for_read()`` / ``flush_token_counts()``.
    if _item is not _DEFAULT_ITEM or not hasattr(store.sessions, 'recent_inbox_rows'):
        ids = store.sessions.recent_model_config_key_ids(INBOX_MARKER, LIST_MAX)
        items = [
            item for sid in ids
            if not getattr(store.sessions.get(sid), 'settled', False)
            and (item := _item(store, sid)) is not None
        ]
    else:
        rows = store.sessions.recent_inbox_rows(INBOX_MARKER, LIST_MAX)
        items = [item for row in rows if (item := _project_row(row)) is not None]
    items.sort(key=lambda item: item['delivered_at'], reverse=True)
    return items, sum(item['unread'] for item in items)


def _list_scheduled_cached(store) -> tuple[tuple[dict, ...], int]:
    db_path = _store_db_path(store)
    can_cache = _item is _DEFAULT_ITEM and db_path is not None
    dv_token = sqlite_data_version_token(db_path) if can_cache else None
    cache_key = (str(db_path), LIST_MAX) if (can_cache and dv_token is not None) else None
    if cache_key is not None:
        with _INBOX_CACHE_LOCK:
            global_epoch = _INBOX_GLOBAL_EPOCH
            path_epoch = _INBOX_MUTATION_EPOCHS.get(cache_key[0], 0)
            cached = _INBOX_CACHE.get(cache_key)
            if (cached is not None and cached[0] == dv_token
                    and cached[1] == global_epoch and cached[2] == path_epoch):
                return cached[3], cached[4]
    else:
        global_epoch = path_epoch = 0

    items_list, unread_count = _list_uncached(store)
    items_seq = tuple(items_list)
    if cache_key is not None:
        with _INBOX_CACHE_LOCK:
            if (_INBOX_GLOBAL_EPOCH == global_epoch
                    and _INBOX_MUTATION_EPOCHS.get(cache_key[0], 0) == path_epoch):
                _INBOX_CACHE.pop(cache_key, None)
                _INBOX_CACHE[cache_key] = (dv_token, global_epoch, path_epoch, items_seq, unread_count)
                while len(_INBOX_CACHE) > _INBOX_CACHE_MAX:
                    _INBOX_CACHE.pop(next(iter(_INBOX_CACHE)), None)
    return items_seq, unread_count


def _list(store, limit, known_revision: str | None = None):
    items_seq, unread_count = _list_scheduled_cached(store)
    page = [dict(item) for item in items_seq[:limit]]
    revision = _inbox_revision(page, unread_count)
    if known_revision is not None and known_revision == revision:
        return {'items': [], 'unread_count': unread_count, 'revision': revision, 'unchanged': True}
    return {'items': page, 'unread_count': unread_count, 'revision': revision}


def _live_inbox_digest(live_snap: LiveInboxSnapshot, home: Path | None) -> str:
    """Digest of live session running/attention/auth state + external attention + attention generation."""
    import sys
    from tui_gateway import mobile_push_attention, server_requests
    from tui_gateway.inbox_summaries import summary_scope
    from persistence_assembly import store_owner_name

    profile_name = (store_owner_name(home) if home is not None else None) or "default"
    try:
        scope_meta = summary_scope(profile_name)
    except Exception:  # health: allow BLE001 -- fallback to empty scope if summary_scope unavailable
        scope_meta = {}
    server = sys.modules.get("tui_gateway.server")
    external: dict = {}
    if server is not None:
        sessions = getattr(server, "_sessions", None)
        if isinstance(sessions, dict):
            sids = [
                sid for sid, s in list(sessions.items())
                if not (isinstance(s, dict) and s.get("_finalized"))
            ]
            if sids:
                external = mobile_push_attention.external_attention(sids)
    body = {
        "live_ids": sorted(live_snap.live_ids),
        "live_running": sorted(live_snap.live_running),
        "live_readable": sorted(live_snap.live_readable),
        "live_attention": sorted(live_snap.live_attention.items()),
        "external_attention": sorted((sid, sorted(map(list, e))) for sid, e in external.items()),
        "attention_gen": server_requests.attention_generation(),
        "pending_epoch": scope_meta.get("pending_epoch"),
        "pending_complete": scope_meta.get("pending_complete"),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()[:16]


def _list_chats_cached(store, actor, live_snap: LiveInboxSnapshot) -> tuple[dict, ...]:
    """Cache projected chat inbox items keyed stably per actor + profile, validating DB/live/mutation
    tokens inside the cache entry (preserving live authorization, cross-scope counts, and mutation epochs)."""
    db_path = _store_db_path(store)
    dv_token = sqlite_data_version_token(db_path) if db_path is not None else None
    can_cache = (
        db_path is not None
        and dv_token is not None
        and project_chat_inbox_items is _DEFAULT_PROJECT_CHATS
    )
    if can_cache:
        actor_key = (
            str(getattr(actor, 'profile_id', '')),
            str(getattr(actor, 'subject', '')),
            tuple(sorted(getattr(actor, 'capabilities', ()))),
            bool(live_snap.native_transport),
            bool(live_snap.wake_transport),
        )
        cache_key = (str(db_path), actor_key, LIST_MAX)
        live_digest = _live_inbox_digest(live_snap, db_path.parent)
        with _INBOX_CACHE_LOCK:
            global_epoch = _INBOX_GLOBAL_EPOCH
            path_epoch = _INBOX_MUTATION_EPOCHS.get(cache_key[0], 0)
            cached = _CHAT_INBOX_CACHE.get(cache_key)
            if (
                cached is not None
                and cached[0] == dv_token
                and cached[1] == global_epoch
                and cached[2] == path_epoch
                and cached[3] == live_digest
            ):
                return cached[4]
    else:
        cache_key = None
        live_digest = ""
        global_epoch = path_epoch = 0

    chat_items = tuple(project_chat_inbox_items(store, actor, live_snap, limit=LIST_MAX))
    if cache_key is not None and not live_snap.live_open_asks and not any(item.get('attention') for item in chat_items):
        # Attention items can derive from live in-process approval/clarify queues; only cache
        # when no live sidecar/in-process attention items are present, or rely on live_digest.
        with _INBOX_CACHE_LOCK:
            if (
                _INBOX_GLOBAL_EPOCH == global_epoch
                and _INBOX_MUTATION_EPOCHS.get(cache_key[0], 0) == path_epoch
            ):
                _CHAT_INBOX_CACHE.pop(cache_key, None)
                _CHAT_INBOX_CACHE[cache_key] = (dv_token, global_epoch, path_epoch, live_digest, chat_items)
                while len(_CHAT_INBOX_CACHE) > _INBOX_CACHE_MAX:
                    _CHAT_INBOX_CACHE.pop(next(iter(_CHAT_INBOX_CACHE)), None)
    return chat_items


_DEFAULT_PROJECT_CHATS = project_chat_inbox_items


def _list_scoped(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    *,
    limit: int,
    known_revision: str | None,
    scope: str,
    scope_explicit: bool,
) -> dict:
    if not scope_explicit:
        return _list(store, limit, known_revision)
    sched_seq, _ = _list_scheduled_cached(store)
    scheduled_items = [{**item, 'kind': 'scheduled'} for item in sched_seq]
    chat_items = [dict(item) for item in _list_chats_cached(store, actor, live_snap)]
    all_items = sort_unified_inbox_items([*chat_items, *scheduled_items])
    counts = {'all': len(all_items), 'chats': len(chat_items), 'scheduled': len(scheduled_items)}
    scoped = {'scheduled': scheduled_items, 'chats': chat_items, 'all': all_items}[scope]
    unread_count = sum(1 for item in scoped if item['unread'])
    page = [dict(item) for item in scoped[:limit]]
    revision = _inbox_revision(page, unread_count, counts=counts, scope=scope)
    if known_revision is not None and known_revision == revision:
        return {'items': [], 'unread_count': unread_count, 'revision': revision, 'unchanged': True, 'counts': counts}
    return {'items': page, 'unread_count': unread_count, 'revision': revision, 'counts': counts}


def _scoped_unread_count(store, actor, live_snap: LiveInboxSnapshot, scope: str, scope_explicit: bool) -> int:
    if not scope_explicit and scope == 'scheduled':
        return _list(store, LIST_MAX)['unread_count']
    return _list_scoped(
        store, actor, live_snap, limit=LIST_MAX, known_revision=None, scope=scope, scope_explicit=True,
    )['unread_count']


async def list_items(connection, ref, params):
    if 'session:read' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    limit = params.get('limit', LIST_LIMIT)
    if type(limit) is not int or not 1 <= limit <= LIST_MAX:
        raise AuthorityRefusal('invalid_params', field='limit', detail=f'must be an integer 1..{LIST_MAX}')
    known_revision = params.get('known_revision')
    if known_revision is not None and not isinstance(known_revision, str):
        raise AuthorityRefusal('invalid_params', field='known_revision', detail='must be a string')
    scope, scope_explicit = _parse_scope(params)
    live_snap = snapshot_live_inbox_state(connection.authority, connection.actor)
    return await asyncio.to_thread(
        _list_scoped,
        authority_persistence(connection.authority),
        connection.actor,
        live_snap,
        limit=limit,
        known_revision=known_revision,
        scope=scope,
        scope_explicit=scope_explicit,
    )


def _mark(store, session_id, read):
    if _item(store, session_id) is None:
        raise AuthorityRefusal('not_found')
    store.sessions.set_read(session_id, read)
    _bump_inbox_mutation_epoch(store)
    return {'session_id': session_id, 'unread': not read}


def _mark_scoped(store, actor, live_snap: LiveInboxSnapshot, session_id: str, read: bool, scope: str) -> dict:
    if scope == 'scheduled' or (scope == 'all' and _item(store, session_id) is not None):
        return _mark(store, session_id, read)
    if not is_eligible_chat_session(store, session_id):
        raise AuthorityRefusal('not_found')
    authorize_chat_inbox_access(store, actor, live_snap, session_id, capability='control')
    updated = store.runtime.inbox_mark_chats_read([session_id], read=read)
    if not updated:
        raise AuthorityRefusal('not_found')
    _bump_inbox_mutation_epoch(store)
    return {'session_id': session_id, 'unread': not read}


async def mark_read(connection, ref, params):
    if 'session:control' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    read = params.get('read', True)
    if not isinstance(params.get('session_id'), str) or type(read) is not bool:
        raise AuthorityRefusal('invalid_params')
    scope, _ = _parse_scope(params)
    live_snap = snapshot_live_inbox_state(connection.authority, connection.actor)
    return await asyncio.to_thread(
        _mark_scoped,
        authority_persistence(connection.authority),
        connection.actor,
        live_snap,
        params['session_id'],
        read,
        scope,
    )


def _has_open_inbox_ask(live_snap: LiveInboxSnapshot, session_ids: list[str]) -> bool:
    """True when any session in ``session_ids`` has an open human ask in gateway snapshot or sidecar registries."""
    if any(sid in live_snap.live_open_asks for sid in session_ids):
        return True
    try:
        from tui_gateway import server_requests as sidecar_requests
        if sidecar_requests.has_pending_human_for_stored(session_ids):
            return True
    except (ImportError, AttributeError, RuntimeError):
        return False
    return False


def _read_all(store, actor, live_snap: LiveInboxSnapshot, *, scope: str, scope_explicit: bool) -> dict:
    updated_ids: list[str] = []
    if scope in ('scheduled', 'all'):
        updated_ids.extend(store.runtime.inbox_read_all(INBOX_MARKER, limit=LIST_MAX))
    if scope in ('chats', 'all'):
        chat_items = project_chat_inbox_items(store, actor, live_snap, limit=LIST_MAX)
        unread_chat_ids = [
            item['session_id']
            for item in chat_items
            if item['unread'] and can_access_chat_inbox(store, actor, live_snap, item['session_id'], capability='control')
        ]
        if unread_chat_ids:
            updated_ids.extend(store.runtime.inbox_mark_chats_read(unread_chat_ids, read=True))
    _bump_inbox_mutation_epoch(store)
    unread_count = _scoped_unread_count(store, actor, live_snap, scope, scope_explicit)
    return {'updated_ids': updated_ids, 'unread_count': unread_count}


async def read_all_items(connection, ref, params):
    if 'session:control' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    scope, scope_explicit = _parse_scope(params)
    live_snap = snapshot_live_inbox_state(connection.authority, connection.actor)
    return await asyncio.to_thread(
        _read_all,
        authority_persistence(connection.authority),
        connection.actor,
        live_snap,
        scope=scope,
        scope_explicit=scope_explicit,
    )


def _settle_single(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    session_id: str,
    *,
    scope: str,
    scope_explicit: bool,
    live_busy,
) -> dict:
    prev_pinned_ids: list[str] = []
    if scope == 'scheduled' or (scope == 'all' and _item(store, session_id) is not None):
        settled_ids, prev_unread_ids, skipped_ids = store.runtime.inbox_settle(
            INBOX_MARKER, session_id=session_id, limit=LIST_MAX, live_busy_check=live_busy,
        )
    else:
        if not is_eligible_chat_session(store, session_id, allow_settled=True):
            raise AuthorityRefusal('not_found')
        authorize_chat_inbox_access(store, actor, live_snap, session_id, capability='control')
        settled_ids, skipped_ids, prev_unread_ids, prev_pinned_ids = store.runtime.inbox_settle_chats(
            [session_id], single=True, live_busy_check=live_busy,
        )
    _bump_inbox_mutation_epoch(store)
    unread_count = _scoped_unread_count(store, actor, live_snap, scope, scope_explicit)
    result = {
        'settled_ids': settled_ids,
        'previous_unread_ids': prev_unread_ids,
        'unread_count': unread_count,
    }
    if scope_explicit:
        result['skipped_ids'] = skipped_ids
        result['previous_pinned_ids'] = prev_pinned_ids
    return result


def _settle_read_batch(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    *,
    scope: str,
    scope_explicit: bool,
    requested_ids: list[str] | None,
    live_busy,
) -> dict:
    requested_set = set(requested_ids) if requested_ids is not None else None
    settled_ids: list[str] = []
    skipped_ids: list[str] = []
    prev_unread_ids: list[str] = []
    prev_pinned_ids: list[str] = []
    scheduled_handled: set[str] = set()
    if scope in ('scheduled', 'all'):
        s_settled, s_prev, s_skipped = store.runtime.inbox_settle(
            INBOX_MARKER, mode='read', limit=LIST_MAX, live_busy_check=live_busy, session_ids=requested_set,
        )
        settled_ids.extend(s_settled)
        prev_unread_ids.extend(s_prev)
        skipped_ids.extend(s_skipped)
        scheduled_handled.update(s_settled)
        scheduled_handled.update(s_skipped)
    if scope in ('chats', 'all') and requested_ids is not None:
        raw_chat_ids = [
            sid for sid in requested_ids if sid not in scheduled_handled and is_eligible_chat_session(store, sid)
        ]
        auth_chat_ids = [
            sid for sid in raw_chat_ids if can_access_chat_inbox(store, actor, live_snap, sid, capability='control')
        ]
        c_settled, c_skipped, c_prev, c_pinned = store.runtime.inbox_settle_chats(
            auth_chat_ids, require_read=True, skip_pinned=True, single=False, live_busy_check=live_busy,
        )
        settled_ids.extend(c_settled)
        skipped_ids.extend(c_skipped)
        prev_unread_ids.extend(c_prev)
        prev_pinned_ids.extend(c_pinned)
    _bump_inbox_mutation_epoch(store)
    unread_count = _scoped_unread_count(store, actor, live_snap, scope, scope_explicit)
    result = {
        'settled_ids': settled_ids,
        'previous_unread_ids': prev_unread_ids,
        'unread_count': unread_count,
    }
    if scope_explicit:
        result['skipped_ids'] = skipped_ids
        result['previous_pinned_ids'] = prev_pinned_ids
    return result


def _settle(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    *,
    session_id: str | None = None,
    mode: str | None = None,
    scope: str = 'scheduled',
    scope_explicit: bool = False,
    requested_ids: list[str] | None = None,
) -> dict:
    live_busy = lambda ids: _has_open_inbox_ask(live_snap, ids)
    if session_id is not None:
        return _settle_single(
            store, actor, live_snap, session_id, scope=scope, scope_explicit=scope_explicit, live_busy=live_busy,
        )
    return _settle_read_batch(
        store, actor, live_snap, scope=scope, scope_explicit=scope_explicit,
        requested_ids=requested_ids, live_busy=live_busy,
    )


async def settle_items(connection, ref, params):
    if 'session:control' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    session_id = params.get('session_id')
    mode = params.get('mode')
    has_sid = session_id is not None
    has_mode = mode is not None
    if has_sid == has_mode:
        raise AuthorityRefusal('invalid_params', detail="specify either session_id or mode='read'")
    if has_sid and (not isinstance(session_id, str) or not session_id.strip()):
        raise AuthorityRefusal('invalid_params', field='session_id', detail='must be a non-empty string')
    if has_mode and mode != 'read':
        raise AuthorityRefusal('invalid_params', field='mode', detail="must be 'read'")
    requested_ids = _parse_id_list(params.get('session_ids'), 'session_ids', required=False)
    if requested_ids is not None and not has_mode:
        raise AuthorityRefusal('invalid_params', field='session_ids', detail="only allowed with mode='read'")
    scope, scope_explicit = _parse_scope(params)
    if has_mode and scope == 'chats' and requested_ids is None:
        raise AuthorityRefusal(
            'invalid_params', field='session_ids', detail="required with mode='read' and scope='chats'",
        )
    live_snap = snapshot_live_inbox_state(connection.authority, connection.actor)
    return await asyncio.to_thread(
        _settle,
        authority_persistence(connection.authority),
        connection.actor,
        live_snap,
        session_id=session_id.strip() if isinstance(session_id, str) else None,
        mode=mode,
        scope=scope,
        scope_explicit=scope_explicit,
        requested_ids=requested_ids,
    )


def _unsettle(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    session_ids: list[str],
    restore_unread_ids: list[str] | None = None,
    restore_pinned_ids: list[str] | None = None,
    *,
    scope: str = 'scheduled',
    scope_explicit: bool = False,
) -> dict:
    restore_unread_set = set(restore_unread_ids or ())
    restore_pinned_set = set(restore_pinned_ids or ())
    if scope == 'scheduled':
        unsettled_ids = store.runtime.inbox_unsettle(INBOX_MARKER, session_ids, restore_unread_ids=restore_unread_set)
    else:
        scheduled_ids: list[str] = []
        chat_ids: list[str] = []
        for sid in session_ids:
            if scope == 'all' and _item(store, sid) is not None:
                scheduled_ids.append(sid)
            else:
                if not is_eligible_chat_session(store, sid, allow_settled=True):
                    raise AuthorityRefusal('not_found')
                authorize_chat_inbox_access(store, actor, live_snap, sid, capability='control')
                chat_ids.append(sid)
        unsettled_ids = []
        if scheduled_ids:
            unsettled_ids.extend(
                store.runtime.inbox_unsettle(INBOX_MARKER, scheduled_ids, restore_unread_ids=restore_unread_set)
            )
        if chat_ids:
            unsettled_ids.extend(
                store.runtime.inbox_unsettle_chats(
                    chat_ids, restore_unread_ids=restore_unread_set, restore_pinned_ids=restore_pinned_set,
                )
            )
    _bump_inbox_mutation_epoch(store)
    unread_count = _scoped_unread_count(store, actor, live_snap, scope, scope_explicit)
    return {'unsettled_ids': unsettled_ids, 'unread_count': unread_count}


async def unsettle_items(connection, ref, params):
    if 'session:control' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    clean_ids = _parse_id_list(params.get('session_ids'), 'session_ids', required=True)
    if clean_ids is None:
        raise AuthorityRefusal('invalid_params', field='session_ids', detail=f'must be 1..{LIST_MAX} session ids')
    clean_restore = _parse_id_list(params.get('restore_unread_ids'), 'restore_unread_ids', required=False)
    clean_restore_pinned = _parse_id_list(params.get('restore_pinned_ids'), 'restore_pinned_ids', required=False)
    scope, scope_explicit = _parse_scope(params)
    live_snap = snapshot_live_inbox_state(connection.authority, connection.actor)
    return await asyncio.to_thread(
        _unsettle,
        authority_persistence(connection.authority),
        connection.actor,
        live_snap,
        clean_ids,
        clean_restore,
        clean_restore_pinned,
        scope=scope,
        scope_explicit=scope_explicit,
    )


def _continuable(store, session_id):
    """``(owner, stored policy, generation)`` of a finished inbox run still on its cron policy, else None.
    Compression splits the run: the policy receipt stays on the lineage root (the admission identity),
    while the marker and the finished state are the live tip's, so a reply through either id reads both."""
    lineage = store.lineage.lineage(session_id)
    owner = lineage[0] if lineage else session_id
    record = store.sessions.get(store.lineage.tip(owner) or owner)
    if record is None or record.ended_at is None or not isinstance((record.model_config or {}).get(INBOX_MARKER), dict):
        return None
    stored = store.bindings.receipt(owner).policy
    if stored.get('source') != 'cron':
        return None
    return owner, stored, store.sessions.get(owner).runtime_generation


def _interactive_policy(authority, session_id, stored, surface, desktop_local):
    """A fresh chat's launch policy for *surface*, in the run's folder (``stage_local_session``'s rules)."""
    from gateway.run import _resolve_gateway_model
    from gateway.session_local import load_profile_config, profile_env_scope
    from gateway.session_policy import LOCAL_DESKTOP_CHAT, bind_launch_key, build_policy
    home = authority_persistence(authority).scope.profile_dir
    with profile_env_scope(home):
        config = load_profile_config(home)
    private = {}
    policy = build_policy({'source': surface, 'cwd': stored['cwd']}, config, private_secrets=private)
    if policy.model is None:
        policy = replace(policy, model=_resolve_gateway_model(policy.config()) or None)
    if desktop_local and surface == 'gui':
        policy = replace(policy, config_json=json.dumps({**json.loads(policy.config_json), LOCAL_DESKTOP_CHAT: True}))
    return bind_launch_key(authority, session_id, policy, None, config_secrets=private)


def _clear_prompt_snapshot(store, session_id):
    """The cron surface's stored prompt and tools[] pin (the next turn builds both for the new surface)
    and the continued mark. Idempotent, and written BEFORE the policy commit: a stop between the two
    leaves the policy ``cron``, so the next reply finds the item continuable and finishes the job."""
    target = store.bindings.receipt(session_id).current_target
    store.sessions.update_system_prompt(target, None)
    store.sessions.update_tool_pin(target, None)
    store.sessions.patch_model_config_at_tip(session_id, {CONTINUED: True})  # beside the marker
    _bump_inbox_mutation_epoch(store)


async def continue_if_inbox(connection, ref):
    """Before a submit: re-resolve a finished inbox run as the continuing client's chat, once."""
    authority = connection.authority
    store = authority_persistence(authority)
    found = await asyncio.to_thread(_continuable, store, ref.session_id)
    if found is None:
        return
    surface = continuing_surface(connection.actor, connection.transport)
    if surface not in CONTINUE_SOURCES:
        return  # the run keeps its read-only refusal on a surface that may not continue it
    owner, stored, generation = found
    from gateway.session_authorities import owner_scope
    from gateway.session_policy_refresh import _publish
    from gateway.session_runtime_workers import tracked_write
    with owner_scope(authority):
        policy = await asyncio.to_thread(_interactive_policy, authority, owner, stored, surface,
                                         getattr(connection.transport, 'desktop_local', False))
    await asyncio.to_thread(_clear_prompt_snapshot, store, owner)
    try:
        await tracked_write(authority, partial(store.runtime.commit_refreshed_policy, authority.epoch,
                                               session_id=owner, old=stored, new=asdict(policy),
                                               generation=generation),
                            then=lambda _generation: _publish(authority, ref))
    except AuthorityRefusal as refusal:
        # Two first replies at once: the other one converted it, and this message is admitted after it.
        if refusal.reason != 'revision_conflict' or await asyncio.to_thread(_continuable, store, ref.session_id):
            raise
