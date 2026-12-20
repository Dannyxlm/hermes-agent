"""Owner-only Files read RPCs; WebSocket dispatch already runs in a worker thread."""
import atexit
import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import contextvars
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time

from fastapi import HTTPException
from pydantic import ValidationError

from hermes_cli.config_backend import config_exists, config_version_or_none
from hermes_cli.sqlite_safe_read import connect_tracked, sqlite_data_version_token
from hermes_constants import named_profile_is_live
from sqlite_support import read_only_db_uri
from plugins.cloudseed_mobile.dashboard.plugin_api import deliverable_store, owner_config
from plugins.cloudseed_mobile.links_index import query_index
from .contracts.files import FilesIndexParams, IndexParams
from gateway.session_identity import is_authenticated_identity as _is_authenticated_identity

_PROFILE_NAME_RE = re.compile(r'^[A-Za-z0-9_-]+$')
_ALL_PROFILES_CACHE_MAX = 64
_ALL_PROFILES_CACHE_LOCK = threading.Lock()
_ALL_PROFILES_CACHE: OrderedDict = OrderedDict()
_INDEX_META_CACHE: dict[str, tuple[object, object]] = {}
_REFRESH_GUARD = threading.Lock()
_REFRESH_INFLIGHT: set[str] = set()
# Several profiles can become dirty on the same read. Never let the resulting
# scans queue in front of a user's next foreground call on the RPC pool.
_REFRESH_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="files-refresh")
atexit.register(lambda: _REFRESH_POOL.shutdown(wait=False, cancel_futures=True))
_ALL_PROFILES_QUERY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="files-query")
atexit.register(lambda: _ALL_PROFILES_QUERY_POOL.shutdown(wait=False, cancel_futures=True))


def _database_token(path):
    if not path.exists():
        return None
    if path.is_symlink():
        return object()
    return sqlite_data_version_token(path) or object()


def _cached_read(path, token, read):
    """Trust a read only for the same SQLite file and observed commit."""
    key = str(path)
    with _ALL_PROFILES_CACHE_LOCK:
        previous = _INDEX_META_CACHE.get(key)
        if previous is not None and previous[0] == token:
            return previous[1]
    value = read()
    with _ALL_PROFILES_CACHE_LOCK:
        if len(_INDEX_META_CACHE) >= 128:
            _INDEX_META_CACHE.pop(next(iter(_INDEX_META_CACHE)))
        _INDEX_META_CACHE[key] = (token, value)
    return value


def _withdrawn_ids(index, state_path, state_token):
    """Hash only withdrawn indexed sessions that carry entries or partial flags.

    A missing or legacy cache returns ``None`` so the profile stays in ``sources``
    and enters the cold/pending query path instead of disappearing.
    """
    if not index.path.is_file() or index.path.is_symlink():
        return None
    index_token = _database_token(index.path)
    cache_key = f'{index.path}|withdrawn|{state_path}'

    def read():
        conn = connect_tracked(read_only_db_uri(index.path), tracking_path=index.path, timeout=0.25, uri=True)
        try:
            conn.execute('BEGIN')
            deadline = time.monotonic() + 2.5
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 250_000)
            conn.execute('ATTACH DATABASE ? AS source', (read_only_db_uri(state_path),))
            return index.visible_sessions(conn, attached=True)[1]
        finally:
            conn.close()

    try:
        return _cached_read(cache_key, (index_token, state_token), read)
    except FileNotFoundError:
        return None
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if 'no such table' in msg or 'file is not a database' in msg or 'not a database' in msg:
            return None
        raise


def _publication(index):
    # Check all three inputs to snapshot(). Cache only the publication
    # coordinates, never an in-progress session or its scan metadata.
    token = (_database_token(index.path), index.snapshot_inputs())

    def read():
        meta = index.snapshot()
        fields = ('generation', 'index_revision', 'source_signature', 'scan_version', 'refresh_pending', 'updated_at')
        return {key: meta.get(key) for key in fields}
    return _cached_read(index.path, token, read)


def _all_profiles_fingerprint(server, profile_names):
    """Profile config and current project registrations."""
    rows = []
    for name in profile_names:
        try:
            home = Path(server._profile_home(name) or server._hermes_home)
        except server.ProfileUnavailableError:
            rows.append((name, None))
            continue
        cfg_version = config_version_or_none(home / 'config.yaml')
        rows.append((name, str(home), cfg_version, _database_token(home / 'projects.db')))
    return tuple(rows)


def _all_profiles_sources(server, fingerprint):
    """Recheck live grants and visibility before considering a merged cache hit."""
    sources = {}
    scope = []
    complete = True
    for name, home_path, *_ in fingerprint:
        if home_path is None:
            complete = False
            continue
        try:
            home = Path(home_path)
            path = home / 'state.db'
            if not path.is_file() and name != 'default':
                continue
            if path.is_symlink() or not path.is_file():
                complete = False
                continue
            with server._session_profile_runtime_scope({'profile_home': str(home)}, hydrate_secrets=False):
                index = deliverable_store(name, files_index=True)
                token = _database_token(path)
                visible = _withdrawn_ids(index, path, token)
                # snapshot() withdraws the generation on any grant mismatch.
                meta = _publication(index)
                known = bool(meta.get('source_signature') and meta.get('scan_version') == index.scan_version)
                scope.append((name, visible, meta.get('generation'), meta.get('index_revision'), known))
                sources[name] = (home, index, meta, token)
        except (PermissionError, server.ProfileUnavailableError, HTTPException, OSError, sqlite3.Error, ValueError):
            complete = False
    return tuple(scope), sources, complete


def _principal(server):
    identity = getattr(server.current_transport(), 'auth_identity', None)
    if identity is None or not _is_authenticated_identity(identity):
        raise PermissionError('Owner login required')
    config = owner_config()
    if not config.get('owner_provider') or not config.get('owner_user_id'):
        raise PermissionError('Owner not configured')
    if (identity['provider'], identity['user_id']) != (config['owner_provider'], config['owner_user_id']):
        raise PermissionError('Configured owner required')
    return hashlib.sha256(json.dumps(['cloudseed-mobile-owner-v1', identity['provider'], identity['user_id']], separators=(',', ':')).encode()).hexdigest()


def _profile_refresh_key(home) -> str:
    return str(Path(home).resolve())


def _refresh(server, key, profile):
    try:
        # A sibling may have been moved, removed or had a workspace revoked
        # while another profile was using the refresh worker.
        home = Path(server._profile_home(profile) or server._hermes_home)
        state = home / 'state.db'
        if _profile_refresh_key(home) != key or state.is_symlink() or not state.is_file():
            return
        with server._session_profile_runtime_scope({'profile_home': str(home)}, hydrate_secrets=False):
            deliverable_store(profile, files_index=True).refresh()
    except server.ProfileUnavailableError:
        return
    finally:
        with _REFRESH_GUARD:
            _REFRESH_INFLIGHT.discard(key)


def _schedule_refresh(server, home, index):
    key = _profile_refresh_key(home)
    with _REFRESH_GUARD:
        if key in _REFRESH_INFLIGHT:
            return False
        _REFRESH_INFLIGHT.add(key)
    try:
        _REFRESH_POOL.submit(_refresh, server, key, index.profile)
        return True
    except Exception:
        with _REFRESH_GUARD:
            _REFRESH_INFLIGHT.discard(key)
        raise


def _all_profile_names(server, base_profile):
    names = []
    seen = set()
    for candidate in ('default', base_profile):
        if candidate and candidate not in seen:
            names.append(candidate)
            seen.add(candidate)
    profiles_dir = Path(server._hermes_home) / 'profiles'
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir(), key=lambda p: p.name):
            name = entry.name
            if name in seen or name.startswith('.') or not _PROFILE_NAME_RE.fullmatch(name):
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            # A remote configuration exists even for an empty directory left by a worker.
            if (entry / 'state.db').is_file() or (
                config_exists(entry / 'config.yaml') and named_profile_is_live(entry)
            ):
                names.append(name)
                seen.add(name)
    return names


def _encode_all_profiles_cursor(snapshot_id, query_digest, last):
    observed = last.get('observed_at')
    anchor = [int(observed is None), -(observed or 0), last['profile'], last['id']]
    payload = json.dumps({'v': 2, 's': snapshot_id, 'q': query_digest, 'a': anchor}, separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(payload).decode('ascii')


def _decode_all_profiles_cursor(raw):
    try:
        padded = raw + '=' * (-len(raw) % 4)
        obj = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
        if (not isinstance(obj, dict) or obj.get('v') != 2
                or not isinstance(obj.get('s'), str) or not isinstance(obj.get('q'), str)
                or not isinstance(obj.get('a'), list) or len(obj['a']) != 4):
            raise ValueError('bad cursor')
        missing, timestamp, profile, rid = obj['a']
        if (type(missing) is not int or missing not in (0, 1)
                or type(timestamp) not in (float, int) or not math.isfinite(timestamp)
                or (type(timestamp) is int and not -(1 << 63) <= timestamp < (1 << 63))
                or (missing and timestamp != 0)
                or not isinstance(profile, str) or not isinstance(rid, str)):
            raise ValueError('bad cursor anchor')
        return obj
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise HTTPException(409, 'Stale or invalid cross-profile cursor') from exc


def _sum_total(current, incoming):
    if current is None or incoming is None:
        return None
    return current + incoming


def _check_snapshot(params, cursor_obj, snapshot_id):
    if params.get('snapshot_id') is not None and params['snapshot_id'] != snapshot_id:
        raise HTTPException(409, 'Snapshot stale')
    if cursor_obj and cursor_obj['s'] != snapshot_id:
        raise HTTPException(409, 'Cursor snapshot stale')


def _merged_hit(server, key, sources, params, cursor_obj):
    with _ALL_PROFILES_CACHE_LOCK:
        payload = _ALL_PROFILES_CACHE.get(key)
        if payload is None:
            return None
        _ALL_PROFILES_CACHE.move_to_end(key)
    result = json.loads(payload)
    _check_snapshot(params, cursor_obj, result['snapshot_id'])
    pending = False
    updated = []
    for name, (home, index, meta, _) in sources.items():
        index.check_page_files(row for row in result['items'] if row['profile'] == name)
        if meta.get('refresh_pending'):
            pending = True
            _schedule_refresh(server, home, index)
        if isinstance(meta.get('updated_at'), (int, float)):
            updated.append(meta['updated_at'])
    result['coverage'].update(refresh_pending=pending, updated_at=max(updated, default=None))
    return result


def _rpc_all_profiles(server, links, principal, params):
    if (params.get('session_id') is not None or params.get('workspace_id') is not None
            or params.get('include_workspace') or params.get('directory_path') is not None):
        raise ValueError('Cross-profile query does not accept session or workspace filters')
    limit = params['limit']
    query_digest = hashlib.sha256(json.dumps(
        ['all-profiles-q-v1', 'links' if links else 'files',
         params.get('q', ''), params.get('author', 'all'), params.get('category', 'all')],
        separators=(',', ':')).encode()).hexdigest()
    cursor_obj = _decode_all_profiles_cursor(params['cursor']) if params.get('cursor') else None
    after = tuple(cursor_obj['a']) if cursor_obj else None
    if cursor_obj and cursor_obj['q'] != query_digest:
        raise HTTPException(409, 'Cursor query mismatch')

    profile_names = _all_profile_names(server, params['profile'])
    fp = _all_profiles_fingerprint(server, profile_names)
    access, sources, complete = _all_profiles_sources(server, fp)
    ap_cache_key = (
        principal,
        bool(links),
        params['profile'],
        query_digest,
        after,
        limit,
        fp,
        access,
    )
    if complete:
        cached = _merged_hit(server, ap_cache_key, sources, params, cursor_obj)
        if cached is not None:
            return cached

    revisions = []
    snapshots = []
    merged_items = []
    totals = {'media': 0, 'files': 0, 'links': 0, 'messages': 0}
    refresh_pending = False
    latest_updated_at = None
    any_more_upstream = False

    def _query_one(p_name, home, index, meta, token):
        sub_params = {
            **params,
            'profile': p_name,
            'cursor': None,
            'snapshot_id': None,
            '_merged_after': after,
        }
        try:
            with server._session_profile_runtime_scope({'profile_home': str(home)}, hydrate_secrets=False):
                res = query_index(index, principal, sub_params, links=links)
                # A writer can commit between the cache probe and the actual query.
                changed_during_read = (
                    not meta.get('generation')
                    or res['index_revision'] != meta.get('index_revision')
                    or token != _database_token(home / 'state.db')
                )
            return res, changed_during_read, None
        except (PermissionError, server.ProfileUnavailableError, HTTPException, OSError, sqlite3.Error, ValueError) as exc:
            return None, True, exc

    items = list(sources.items())
    if len(items) > 1:
        # Preserve deterministic sources order while fanning out across bounded readers.
        futures = [
            _ALL_PROFILES_QUERY_POOL.submit(contextvars.copy_context().run, _query_one, p_name, home, index, meta, token)
            for p_name, (home, index, meta, token) in items
        ]
        outcomes = [fut.result() for fut in futures]
    else:
        outcomes = [_query_one(p_name, home, index, meta, token) for p_name, (home, index, meta, token) in items]

    cacheable = True
    for (p_name, (home, index, meta, _token)), (res, changed_during_read, exc) in zip(items, outcomes):
        if exc is not None or res is None:
            complete = False
            continue
        if res['coverage']['refresh_pending']:
            _schedule_refresh(server, home, index)
        if changed_during_read:
            cacheable = False
        revisions.append([p_name, res['index_revision']])
        snapshots.append([p_name, res['snapshot_id']])
        merged_items.extend(res['items'])
        for key, total in totals.items():
            totals[key] = _sum_total(total, res['totals'].get(key))
        cov = res['coverage']
        complete = complete and bool(cov.get('complete'))
        refresh_pending = refresh_pending or bool(cov.get('refresh_pending'))
        upd = cov.get('updated_at')
        if isinstance(upd, (int, float)) and (latest_updated_at is None or upd > latest_updated_at):
            latest_updated_at = upd
        if res.get('next_cursor') is not None:
            any_more_upstream = True

    index_revision = hashlib.sha256(json.dumps(['all-profiles-rev-v1', revisions], separators=(',', ':')).encode()).hexdigest()
    # Recent and search read Files, then Links under the same snapshot.
    # The cursor remains bound to the method and all its own query filters.
    snapshot_id = hashlib.sha256(json.dumps(
        ['all-profiles-snap-v2', principal, params['profile'], snapshots,
         params.get('q', ''), params.get('author', 'all')], separators=(',', ':')).encode()).hexdigest()
    _check_snapshot(params, cursor_obj, snapshot_id)

    merged_items.sort(
        key=lambda item: (
            item.get('observed_at') is not None,
            item.get('observed_at') if isinstance(item.get('observed_at'), (int, float)) else 0.0,
            item.get('profile') or '',
            item.get('id') or '',
        ),
        reverse=True,
    )
    page_items = merged_items[:limit]
    has_more = len(merged_items) > limit or any_more_upstream
    next_cursor = _encode_all_profiles_cursor(snapshot_id, query_digest, page_items[-1]) if (has_more and page_items) else None
    result = {
        'schema_version': 1,
        'profile': params['profile'],
        'snapshot_id': snapshot_id,
        'index_revision': index_revision,
        'next_cursor': next_cursor,
        'totals': totals,
        'coverage': {
            'complete': complete,
            'refresh_pending': refresh_pending,
            'updated_at': latest_updated_at,
        },
        'items': page_items,
    }
    if complete and cacheable:
        frozen = json.dumps(result, separators=(',', ':')).encode()
        if len(frozen) > 1024 * 1024:
            return result
        with _ALL_PROFILES_CACHE_LOCK:
            _ALL_PROFILES_CACHE[ap_cache_key] = frozen
            _ALL_PROFILES_CACHE.move_to_end(ap_cache_key)
            while len(_ALL_PROFILES_CACHE) > _ALL_PROFILES_CACHE_MAX:
                _ALL_PROFILES_CACHE.popitem(last=False)
    return result


def _files_page(index, principal, params):
    # Cursors and workspace walks require a fresh directory revision. A published
    # first page still checks grants, state commits and live files on every hit.
    if any(params.get(k) for k in ('cursor', 'snapshot_id', 'directory_path', 'include_workspace')):
        return query_index(index, principal, params)
    from tui_gateway.profile_roster_cache import cached_projection
    meta = _publication(index)
    if not meta.get('generation') or meta.get('refresh_pending'):
        return query_index(index, principal, params)
    key = ('files.index', index.home, index.profile, principal, _database_token(index.home / 'state.db'),
           config_version_or_none(index.home / 'config.yaml'), _database_token(index.home / 'projects.db'),
           meta['generation'], meta['index_revision'], meta['updated_at'], index.snapshot_inputs(),
           json.dumps(params, sort_keys=True))
    result = cached_projection(key, lambda: query_index(index, principal, params))
    index.check_page_files(result['items'])
    return result


def _rpc(server, links, rid, body):
    try:
        principal = _principal(server)
        params = (IndexParams if links else FilesIndexParams).model_validate(body).model_dump()
        profile = params['profile']
        if profile in {'all', 'current'} or not _PROFILE_NAME_RE.fullmatch(profile):
            raise ValueError('Concrete profile required')
        if params.get('all_profiles'):
            return server._ok(rid, _rpc_all_profiles(server, links, principal, params))
        home = server._profile_home(profile) or server._hermes_home
        with server._session_profile_runtime_scope({'profile_home': str(home)}, hydrate_secrets=False):
            index = deliverable_store(profile, files_index=True)
            result = query_index(index, principal, params, links=True) if links else _files_page(index, principal, params)
            if result['coverage']['refresh_pending']:
                _schedule_refresh(server, home, index)
        return server._ok(rid, result)
    except (PermissionError, server.ProfileUnavailableError):
        return server._err(rid, 4403, 'Files owner scope denied')
    except HTTPException as exc:
        code = {400: 4400, 403: 4403, 404: 4400, 409: 4091}.get(exc.status_code, 4401)
        return server._err(rid, code, 'Files index request denied' if code == 4403 else 'Invalid or stale Files index request' if code in {400, 4091} else 'Files index unavailable')
    except (ValidationError, ValueError, TypeError, FileNotFoundError):
        return server._err(rid, 4400, 'Invalid Files index request')
    except (OSError, sqlite3.Error):
        return server._err(rid, 4401, 'Files index unavailable')


def register(server, register_fn):
    server._LONG_HANDLERS = server._LONG_HANDLERS | {'files.index', 'links.index'}
    for name, links in [('files.index', False), ('links.index', True)]:
        register_fn(name, lambda rid, params, links=links: _rpc(server, links, rid, params))
