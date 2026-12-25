"""Native dashboard API. Global auth verifies sessions; this plugin requires its owner.

Photo sync has a bounded worker pool. Other domain IO uses FastAPI's threadpool.
Only the bounded JSON dependency reads asynchronously. No WebUI imports/runtime.
"""
import asyncio
import base64
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect
from hermes_cli.config import load_config
from hermes_cli.web_server_profiles import _config_profile_scope
from plugins.cloudseed_mobile.scope import profile_id, state_dir
from plugins.cloudseed_mobile.photo_catalog import PhotoBusy, PhotoCatalog, PhotoError, PhotoResetRequired, PhotoStorageFull
from plugins.cloudseed_mobile.iphone_reminders import ReminderOutbox, ReminderError
from plugins.cloudseed_mobile import provider_accounts as accounts
from plugins.cloudseed_mobile.memory_files import MAX_MEMORY, read_memory, write_memory
from plugins.cloudseed_mobile.session_activity import session_activity, session_activity_batch
from plugins.cloudseed_mobile import workspace_files as files
from plugins.cloudseed_mobile import flight_recorder as recorder
from plugins.cloudseed_mobile import human_input_adapter as human_input
from plugins.cloudseed_mobile.deliverables_warmer import DeliverablesWarmer
from plugins.cloudseed_mobile import unified_inbox
from plugins.cloudseed_mobile import dannyos_bridge

MAX_BODY = 1024 * 1024
CLIENT_CLOSED_REQUEST = 499


def owner_config():
    # owner_* is read only from the installation root config; per-profile owner
    # settings are ignored so content profiles cannot redefine owner authority.
    # A home-only override expands root ${VAR} refs with the content profile's secrets.
    with _config_profile_scope('default'):
        return load_config().get('cloudseed_mobile', {})


def owner(request: Request):
    session = getattr(request.state, 'session', None)
    if session is None:
        # Explicitly reject local no-auth dashboard and service token exemptions.
        raise HTTPException(401, 'Owner login required')
    cfg = owner_config()
    if (not cfg.get('owner_user_id') or not cfg.get('owner_provider') or
            session.user_id != cfg['owner_user_id'] or session.provider != cfg['owner_provider']):
        raise HTTPException(403, 'Configured owner required')
    # Cookie clients must retain a same-origin write boundary, independently of
    # bearer clients. Never trust forwarded host headers here.
    origin = request.headers.get('origin')
    if request.method not in ('GET', 'HEAD') and not request.headers.get('authorization', '').lower().startswith('bearer '):
        if origin != str(request.base_url).rstrip('/'):
            raise HTTPException(403, 'Same-origin request required')
    return hashlib.sha256(json.dumps(['cloudseed-mobile-owner-v1', session.provider, session.user_id], separators=(',', ':')).encode()).hexdigest()


async def payload(request: Request):
    data = bytearray()
    try:
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_BODY:
                raise HTTPException(413, 'Mobile request too large')
    except ClientDisconnect:
        # The phone hung up mid-body (backgrounded, network change): nothing is
        # listening, so end quietly with nginx's client-closed status, not a 5xx.
        raise HTTPException(CLIENT_CLOSED_REQUEST, 'Client closed request') from None
    try:
        body = json.loads(data, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, RecursionError):
        raise HTTPException(400, 'JSON object required') from None
    if not isinstance(body, dict):
        raise HTTPException(400, 'JSON object required')
    return body


def warm_targets():
    """Return ``(profile_name, profile_home, index)`` targets with ``default`` first."""
    from pathlib import Path
    from hermes_constants import get_default_hermes_root, get_hermes_home
    from tui_gateway.launch_profile_policy import profile_config_scope
    try:
        active_profile = profile_id()
        active_home = get_hermes_home().resolve()
        targets = [
            (active_profile, active_home, deliverable_store(active_profile, files_index=True)),
            (active_profile, active_home, deliverable_store(active_profile, files_index=False)),
        ]
    except ValueError:  # an unverified custom home has no Files index to warm
        return []
    try:
        root = get_default_hermes_root().resolve()
        if active_home != root:
            return targets
        profiles_dir = root / 'profiles'
        if not profiles_dir.is_dir():
            return targets
        for entry in sorted(profiles_dir.iterdir(), key=lambda x: x.name):
            name = entry.name
            if name.startswith('.') or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                continue
            if entry.is_symlink() or not entry.is_dir() or not (entry / 'state.db').is_file():
                continue
            try:
                with profile_config_scope(entry):
                    targets.append((name, Path(entry).resolve(), deliverable_store(name, files_index=True)))
            except (OSError, sqlite3.Error, ValueError, HTTPException):
                continue
    except OSError:
        return targets
    targets.sort(key=lambda item: (0 if item[0] == 'default' else 1, 0 if getattr(item[2], 'files_index', False) else 1))
    return targets


def warm_indexes():
    return [index for _name, _home, index in warm_targets()]


def warm_profile_media_and_totals(index, *, profile_home=None, thumb_budget=20, thumb_width=480, cancel=None):
    """Pre-warm full totals cache and newest media thumbnails inside profile scope, outside writer locks."""
    if not getattr(index, 'files_index', False):
        return {'totals': False, 'thumbs_warmed': 0, 'thumbs_skipped': 0}
    if index.lock.locked():
        return {'totals': False, 'thumbs_warmed': 0, 'thumbs_skipped': 0}
    from pathlib import Path
    from tui_gateway.launch_profile_policy import profile_config_scope
    from plugins.cloudseed_mobile.links_index import recent_previewable_media, warm_totals
    target_home = Path(profile_home if profile_home is not None else index.home)
    warmed = 0
    skipped = 0
    with profile_config_scope(target_home):
        totals_ok = warm_totals(index)
        items = recent_previewable_media(index, limit=thumb_budget)
        for item in items:
            if cancel is not None and cancel.is_set():
                break
            if warmed >= thumb_budget:
                break
            res = files.warm_thumbnail(
                index.profile,
                item['workspace_id'],
                item['relative_path'],
                width=thumb_width,
                generation=True,
            )
            if res == 'warmed':
                warmed += 1
            elif res == 'cached':
                skipped += 1
    return {'totals': totals_ok, 'thumbs_warmed': warmed, 'thumbs_skipped': skipped}


@contextlib.asynccontextmanager
async def lifespan(_app):
    # The Files index converges in the background, bounded and bound to the dashboard.
    warmer = DeliverablesWarmer(warm_indexes, targets=warm_targets, post_warm=warm_profile_media_and_totals)
    warmer.start()
    try:
        yield
    finally:
        await asyncio.to_thread(_photos.close)
        warmer.stop()
        unified_inbox.close_cached_stores()


router = APIRouter(dependencies=[Depends(owner)], lifespan=lifespan)


class _PhotoWorkers:
    def __init__(self):
        self._guard = threading.Lock()
        self._admission = threading.Lock()
        self._closing = False
        self._stores = {}
        self._pool = None
        self._slots = threading.BoundedSemaphore(4)  # two running and one queued wave

    def store(self):
        path = (state_dir() / 'photo-catalog/catalog.sqlite3').resolve()
        with self._guard:
            store = self._stores.get(path)
            if store is None or not store.current():
                if store is not None:
                    store.close()
                store = self._stores[path] = PhotoCatalog(path, pooled=True)
            return store

    async def run(self, fn):
        if not self._slots.acquire(blocking=False):
            raise HTTPException(503, 'Photo catalog busy', headers={'Retry-After': '1'})
        try:
            with self._admission:
                if self._closing:
                    raise HTTPException(503, 'Photo catalog stopping', headers={'Retry-After': '1'})
                if self._pool is None:
                    self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='photo-catalog')
                future = self._pool.submit(contextvars.copy_context().run, guarded, fn)
        except BaseException:
            self._slots.release()
            raise
        # Only physical completion returns capacity, even if the client disconnects.
        future.add_done_callback(lambda _: self._slots.release())
        pending = asyncio.wrap_future(future)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            pending.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            raise

    def close(self):
        with self._admission:
            self._closing = True
            pool, self._pool = self._pool, None
        try:
            if pool is not None:
                pool.shutdown(wait=True)
            with self._guard:
                for store in self._stores.values():
                    store.close()
                self._stores.clear()
        finally:
            with self._admission:
                self._closing = False


_photos = _PhotoWorkers()


def photo_store():
    return _photos.store()


def reminder_store():
    return ReminderOutbox(state_dir() / 'iphone-reminders/outbox.sqlite3')


def device_args(principal, body):
    profile = profile_id()
    if body.get('profile') != profile:
        raise HTTPException(403, 'Profile not found')
    return principal, profile, body.get('device_id'), body.get('secret')


def guarded(fn):
    try:
        return fn()
    except PhotoBusy:
        return JSONResponse({'error': 'Photo catalog busy'}, status_code=503, headers={'Retry-After': '1'})
    except PhotoResetRequired:
        return JSONResponse({'error': 'reset_required'}, status_code=409)
    except PhotoStorageFull:
        return JSONResponse({'error': 'Photo sync paused: server storage is low', 'code': 'storage_low'}, status_code=507)
    except accounts.AccountControlError as exc:
        return JSONResponse({'error': str(exc)}, status_code=exc.status)
    except OverflowError:
        return JSONResponse({'error': 'Memory file too large'}, status_code=413)
    except (PhotoError, ReminderError, ValueError, TypeError, RecursionError):
        return JSONResponse({'error': 'Invalid or unavailable mobile request'}, status_code=400)
    except OSError as exc:
        status = 400 if exc.errno in (errno.ELOOP, errno.ENOTDIR) else 503
        return JSONResponse({'error': 'Mobile storage unavailable'}, status_code=status)
    except sqlite3.Error:
        return JSONResponse({'error': 'Mobile storage unavailable'}, status_code=503)


PHOTO_OPS = ('capabilities', 'register', 'begin', 'manifest', 'delta', 'put', 'finish', 'disconnect', 'status', 'search', 'preview')
REMINDER_OPS = ('register', 'poll', 'ack', 'disconnect', 'status')


def photo_call(op, principal, body):
    args = device_args(principal, body)
    if op == 'capabilities':
        return {'ok': True, 'protocol_version': 1, 'feature_versions': {'photo_delta': 1}}
    store = photo_store()
    if op == 'register':
        if 'rebind' in body and type(body['rebind']) is not bool:
            raise PhotoError('Invalid rebind')
        return store.rebind(*args) if body.get('rebind') else store.register(*args)
    if op == 'begin':
        return store.begin(*args, body.get('count'))
    if op == 'manifest':
        return store.manifest(*args, body.get('epoch'), body.get('items'))
    if op == 'delta':
        return store.delta(*args, body.get('epoch'), body.get('upserts'), body.get('deletes'))
    if op == 'put':
        return store.put(*args, body.get('epoch'), body.get('item'))
    if op == 'finish':
        return store.finish(*args, body.get('epoch'))
    if op == 'disconnect':
        return store.disconnect(*args)
    if op == 'status':
        return store.status(args[1], args[2], principal)
    if op == 'search':
        return store.search(args[1], args[2], body.get('query', {}), principal)
    return {'ok': True, 'protocol_version': 1, 'preview': base64.b64encode(store.preview(args[1], args[2], body.get('asset_id'), principal)).decode()}


def reminder_call(op, principal, body):
    args = device_args(principal, body)
    # This is the phone's pre-pair capability probe. Supplied IDs are never
    # silently accepted; only an absent device ID is capability-only.
    if op == 'status' and 'device_id' not in body and 'secret' not in body:
        return {'ok': True, 'protocol_version': 1}
    store = reminder_store()
    # `_device` also serves owner-local CLI callers that do not have a secret;
    # HTTP device operations must never take that optional-secret branch.
    store._digest(args[3])
    if op == 'register':
        if 'rebind' in body and type(body['rebind']) is not bool:
            raise ReminderError('Invalid rebind')
        return store.rebind(*args) if body.get('rebind') else store.register(*args)
    if op == 'poll':
        return store.poll(*args)
    if op == 'ack':
        return store.acknowledge(*args, body.get('request_id'), body.get('state'), body.get('result'))
    if op == 'disconnect':
        return store.disconnect(*args)
    # Keep old capability shape, but reject unregistered/foreign device IDs.
    with store.connection() as db:
        store._device(db, args[2], principal, args[1], args[3])
    return {'ok': True, 'protocol_version': 1}


# Explicit route enumeration: no arbitrary path/operation dispatch.
def photo_endpoint(op):
    async def endpoint(body: dict = Depends(payload), principal: str = Depends(owner)):
        return await _photos.run(lambda: photo_call(op, principal, body))
    return endpoint


def reminder_endpoint(op):
    def endpoint(body: dict = Depends(payload), principal: str = Depends(owner)):
        return guarded(lambda: reminder_call(op, principal, body))
    return endpoint


for operation in PHOTO_OPS:
    router.add_api_route('/photo-catalog/'+operation, photo_endpoint(operation), methods=['POST'], name='photo_'+operation)
for operation in REMINDER_OPS:
    router.add_api_route('/iphone-reminders/'+operation, reminder_endpoint(operation), methods=['POST'], name='reminder_'+operation)


def human_input_endpoint(operation):
    def endpoint(body: dict = Depends(payload), principal: str = Depends(owner)):
        # Body profile is an assertion about the mounted scope, not a selector.
        # Do this before native dispatch, including unavailable/hosted processes.
        try:
            mounted_profile = profile_id()
        except ValueError:
            raise HTTPException(403, 'Profile not found') from None
        if body.get('profile') != mounted_profile:
            raise HTTPException(403, 'Profile not found')
        headers = {'Cache-Control': 'no-store'}
        try:
            result = human_input.call(operation, body, principal=principal)
            return JSONResponse(result, headers=headers)
        except PermissionError:
            return JSONResponse({'error': 'Human input scope forbidden'}, status_code=403, headers=headers)
        except (ValueError, TypeError, RecursionError):
            # Includes Pydantic validation errors: never serialize errors()/inputs.
            return JSONResponse({'error': 'Invalid human input request'}, status_code=400, headers=headers)
        except Exception:  # health: allow BLE001 -- secure endpoint must not echo callback exceptions or credentials
            # The secure boundary must not emit an exception containing a value,
            # including unexpected callback errors. No logging or automatic retry.
            return JSONResponse({'error': 'Human input unavailable'}, status_code=503, headers=headers)
    return endpoint


for operation in human_input.OPERATIONS:
    router.add_api_route('/human-input/'+operation, human_input_endpoint(operation), methods=['POST'], name='human_input_'+operation)


def deliverable_store(profile, *, files_index=False):
    from hermes_constants import get_hermes_home
    from plugins.cloudseed_mobile.deliverables_index import DeliverablesIndex
    files.check_profile(profile)
    return DeliverablesIndex(get_hermes_home(), profile, files.workspaces(profile, include_generation=True)['items'], files_index=files_index)


@router.get('/deliverables')
def deliverable_list(background_tasks: BackgroundTasks, profile: str, workspace_id: str | None = None, session_id: str | None = None, kind: str | None = None, q: str = '', cursor: str | None = None, limit: int = 50, reveal: bool = False, media_type: str | None = None):
    def run():
        index = deliverable_store(profile)
        result = index.query(workspace_id, session_id, kind, q, cursor, limit, reveal, media_type=media_type)
        background_tasks.add_task(index.refresh)
        return result
    return guarded(run)


@router.get('/deliverables/content')
def deliverable_content(profile: str, id: str, reveal: bool = False):
    return guarded(lambda: indexed_read(profile, 'content', id, reveal))


@router.get('/deliverables/versions')
def deliverable_versions(profile: str, artifact_key: str):
    return guarded(lambda: indexed_read(profile, 'versions', artifact_key))


def indexed_read(profile, operation, *args):
    try:
        result = getattr(deliverable_store(profile, files_index=True), operation)(*args)
        if operation != 'versions' or result['version_count']:
            return result
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return getattr(deliverable_store(profile), operation)(*args)
    legacy = getattr(deliverable_store(profile), operation)(*args)
    return legacy if legacy['version_count'] else result


@router.get('/workspaces')
def file_workspaces(profile: str):
    def run():
        from plugins.cloudseed_mobile.links_index import workspace_counts
        result = files.workspaces(profile)
        index = deliverable_store(profile, files_index=True)
        try:
            counts = workspace_counts(index)
        except (OSError, sqlite3.Error, HTTPException):
            counts = {}
        for workspace in result['items']:
            workspace['indexed_item_count'] = counts.get(workspace['id'])
        return result
    return guarded(run)


@router.get('/workspace-files')
def workspace_listing(profile: str, workspace_id: str, path: str = '', q: str = '', cursor: str | None = None, limit: int = 50, reveal: bool = False):
    return guarded(lambda: files.listing(profile, workspace_id, path, q, cursor, limit, reveal))


def workspace_target(profile, workspace_id, path, id, reveal):
    files.check_profile(profile)
    if id:
        if workspace_id is not None or path is not None:
            raise HTTPException(400, 'Choose deliverable id or workspace and path')
        return indexed_read(profile, 'file_target', id, reveal)
    if workspace_id is None or path is None:
        raise HTTPException(400, 'Workspace and relative path required')
    return workspace_id, path


@router.get('/workspace-files/read')
def workspace_read(profile: str, workspace_id: str | None = None, path: str | None = None, id: str | None = None, reveal: bool = False):
    def run():
        wid, rel = workspace_target(profile, workspace_id, path, id, reveal)
        return files.read_file(profile, wid, rel, reveal, bool(id))
    return guarded(run)


@router.api_route('/workspace-files/download', methods=['GET', 'HEAD'])
def workspace_download(request: Request, profile: str, workspace_id: str | None = None, path: str | None = None, id: str | None = None, reveal: bool = False, media_path: str | None = None):
    def run():
        if_none_match = request.headers.get('if-none-match')
        if media_path is not None:
            if any(value is not None for value in (workspace_id,path,id)): raise HTTPException(400,'Choose media path or workspace file')
            return files.transport(profile,None,media_path,media=True,range_header=request.headers.get('range'),head=request.method=='HEAD',if_none_match=if_none_match)
        wid, rel = workspace_target(profile, workspace_id, path, id, reveal)
        return files.transport(profile, wid, rel, reveal, range_header=request.headers.get('range'),head=request.method=='HEAD',generation=bool(id),if_none_match=if_none_match)
    return guarded(run)


@router.api_route('/workspace-files/thumbnail', methods=['GET', 'HEAD'])
def workspace_thumbnail(request: Request, profile: str, workspace_id: str | None = None, path: str | None = None, id: str | None = None, reveal: bool = False, media_path: str | None = None, w: int = 480):
    def run():
        if media_path is not None:
            if any(value is not None for value in (workspace_id, path, id)): raise HTTPException(400, 'Choose media path or workspace file')
            return files.thumbnail_transport(profile, None, media_path, width=w, head=request.method == 'HEAD', media=True, if_none_match=request.headers.get('if-none-match'))
        wid, rel = workspace_target(profile, workspace_id, path, id, reveal)
        return files.thumbnail_transport(profile, wid, rel, reveal=reveal, width=w, head=request.method == 'HEAD', generation=bool(id), if_none_match=request.headers.get('if-none-match'))
    return guarded(run)


@router.api_route('/workspace-files/stream', methods=['GET', 'HEAD'])
def workspace_stream(request: Request, profile: str, workspace_id: str | None = None, path: str | None = None, id: str | None = None, reveal: bool = False, media_path: str | None = None):
    def run():
        if media_path is not None:
            if any(value is not None for value in (workspace_id,path,id)): raise HTTPException(400,'Choose media path or workspace file')
            return files.transport(profile,None,media_path,range_header=request.headers.get('range'),head=request.method=='HEAD',stream=True,media=True)
        wid, rel = workspace_target(profile, workspace_id, path, id, reveal)
        return files.transport(profile, wid, rel, reveal, request.headers.get('range'), request.method == 'HEAD', True, bool(id))
    return guarded(run)


@router.get('/session-activity')
def activity(profile: str, stored_session_id: str):
    return guarded(lambda: session_activity(profile, stored_session_id))


@router.get('/session-activity/batch')
def activity_batch(profile: str, stored_session_id: list[str] = Query(...)):
    return guarded(lambda: session_activity_batch(profile, stored_session_id))


def fleet_public_fields(value):
    if isinstance(value, dict):
        return {key: fleet_public_fields(item) for key, item in value.items()
                if key not in {'top', 'processes', 'process'}}
    if isinstance(value, list):
        return [fleet_public_fields(item) for item in value]
    return value


def read_fleet_state():
    from pathlib import Path

    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is None:
        raise OSError("Fleet collector requires a POSIX account")
    import pwd

    # HOME is profile-scoped; the shared collector belongs to the OS user.
    path = Path(pwd.getpwuid(uid).pw_dir) / '.local/state/cloudseed/fleet/latest.json'
    limit = 256 * 1024
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('Invalid fleet file')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Fleet file too large')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('Fleet envelope required')
    features = data.get('feature_versions')
    if (type(data.get('protocol_version')) is not int or data['protocol_version'] != 1
            or not isinstance(features, dict)
            or type(features.get('machines')) is not int or features['machines'] != 1):
        raise ValueError('Unsupported fleet version')
    datetime.strptime(data['generated_at'], '%Y-%m-%dT%H:%M:%SZ')
    machines = data['machines']
    if not isinstance(machines, list) or not all(isinstance(machine, dict) for machine in machines):
        raise ValueError('Machine objects required')
    return {'generated_at': data['generated_at'], 'machines': fleet_public_fields(machines)}


@router.get('/machines')
def machines():
    envelope = {'ok': True, 'status': 'unavailable', 'protocol_version': 1,
                'feature_versions': {'machines': 1}, 'generated_at': None, 'machines': []}
    headers = {'Cache-Control': 'private, no-store'}
    try:
        sample = read_fleet_state()
        return JSONResponse({**envelope, **sample, 'status': 'ok'}, headers=headers)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return JSONResponse(envelope, headers=headers)


@router.get('/provider/accounts')
def list_accounts(response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    return guarded(accounts.get_accounts)


@router.get('/provider/accounts/usage')
def account_usage(provider: str, refresh: bool = False, recheck: bool = False):
    return guarded(lambda: accounts.get_account_usage(provider, refresh=refresh, recheck=recheck))


@router.get('/provider/accounts/api-spend')
def account_api_spend(response: Response, refresh: bool = False):
    response.headers['Cache-Control'] = 'private, no-store'
    return guarded(lambda: accounts.get_api_spend(refresh=refresh))


@router.post('/provider/accounts/primary')
def account_primary(body: dict = Depends(payload)):
    return guarded(lambda: accounts.set_primary(body))


@router.get('/memory')
def memory_read():
    return guarded(read_memory)


@router.post('/memory/write')
def memory_write(body: dict = Depends(payload)):
    return guarded(lambda: write_memory(body.get('section'), body.get('content')))


# Hermex flight recorder: content-free app telemetry, owner-private on this box.
def recorder_profile(body):
    profile = profile_id()
    if body.get('profile') != profile:
        raise HTTPException(403, 'Profile not found')
    return profile


def recorded(fn):
    try:
        return fn()
    except recorder.FlightRecorderConflict:
        return JSONResponse({'error': 'Batch sequence reused with different content', 'code': 'seq_conflict'}, status_code=409)
    except recorder.FlightRecorderFull:
        return JSONResponse({'error': 'Flight recorder storage is full for today', 'code': 'storage_full'}, status_code=507)


def flight_recorder_store():
    return recorder.FlightRecorderStore(recorder.default_root())


# Versioned paths are an ingest fence: an older receiver has no matching route.
# Keep all spellings on the same handlers so none can drift on guards or dedupe.
@router.post('/flight-recorder/v2/batch')
@router.post('/flight-recorder/v1/batch')
@router.post('/flight-recorder/batch')
def flight_recorder_batch(body: dict = Depends(payload)):
    def run():
        profile = recorder_profile(body)
        return recorded(lambda: flight_recorder_store().put_batch(profile, recorder.validate_batch(body)))
    return guarded(run)


@router.post('/flight-recorder/v2/flag')
@router.post('/flight-recorder/v1/flag')
@router.post('/flight-recorder/flag')
def flight_recorder_flag(body: dict = Depends(payload)):
    def run():
        profile = recorder_profile(body)
        return recorded(lambda: flight_recorder_store().put_flag(profile, recorder.validate_flag(body)))
    return guarded(run)


# The socket advertises a hint only if both versioned ingest endpoints are mounted.
FLIGHT_RECORDER_EXTENSIONS_VERSION = 2
flight_recorder_batch.flight_recorder_extensions = FLIGHT_RECORDER_EXTENSIONS_VERSION
flight_recorder_flag.flight_recorder_extensions = FLIGHT_RECORDER_EXTENSIONS_VERSION


@router.post('/flight-recorder/delete')
def flight_recorder_delete(body: dict = Depends(payload)):
    def run():
        recorder_profile(body)
        if set(body) - {'profile', 'install_id'}:
            raise recorder.FlightRecorderError('unknown key')
        return flight_recorder_store().delete_install(recorder.canonical_uuid(body.get('install_id')))
    return guarded(run)
# Unified Inbox: typed approvals/watchdogs/cron-inbox projection, owner-private.
def unified_inbox_store():
    return unified_inbox.default_store()


def unified_inbox_profile(requested=None):
    mounted = profile_id()
    if requested is not None and requested != mounted:
        raise HTTPException(403, 'Profile not found')
    return mounted


def unified_guarded(fn):
    headers = {'Cache-Control': 'private, no-store'}

    def run():
        try:
            return JSONResponse(fn(), headers=headers)
        except unified_inbox.UnifiedInboxNotFound as exc:
            return JSONResponse({'error': str(exc), 'code': 'not_found'}, status_code=404, headers=headers)
        except unified_inbox.UnifiedInboxConflict as exc:
            return JSONResponse({'error': str(exc), 'code': 'conflict'}, status_code=409, headers=headers)
        except unified_inbox.UnifiedInboxError as exc:
            return JSONResponse({'error': str(exc), 'code': 'invalid_request'}, status_code=400, headers=headers)

    return guarded(run)


@router.get('/unified-inbox')
def unified_inbox_list(
    profile: str | None = None,
    folder: str | None = None,
    kind: str | None = None,
    include_done: bool = False,
    include_snoozed: bool = False,
    limit: int = unified_inbox.DEFAULT_LIST_LIMIT,
):
    return unified_guarded(
        lambda: unified_inbox_store().list_items(
            unified_inbox_profile(profile),
            folder_key=folder,
            kind=kind,
            include_done=include_done,
            include_snoozed=include_snoozed,
            limit=limit,
        )
    )


@router.post('/unified-inbox/items')
def unified_inbox_upsert_item(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        item = unified_inbox_store().upsert_item(
            profile,
            item_id=body.get('id'),
            kind=body.get('kind'),
            source=body.get('source'),
            title=body.get('title'),
            subtitle=body.get('subtitle', ''),
            folder_key=body.get('folder_key'),
            folder_name=body.get('folder_name'),
            tier=body.get('tier', 'active'),
            unread=body.get('unread', True),
            done=body.get('done', False),
            snoozed_until=body.get('snoozed_until'),
            approval=body.get('approval'),
            watchdog=body.get('watchdog'),
            scheduled=body.get('scheduled'),
        )
        return {'ok': True, 'item': item}

    return unified_guarded(run)


@router.post('/unified-inbox/approve')
def unified_inbox_approve(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().approve_item(
            profile,
            body.get('item_id'),
            hold_seconds=body.get('hold_seconds'),
            edited_draft=body.get('edited_draft'),
            option_label=body.get('option_label'),
        )

    return unified_guarded(run)


@router.post('/unified-inbox/undo')
def unified_inbox_undo(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        action = str(body.get('action') or '').strip().lower()
        undo_token = body.get('undo_token') or body.get('action_id')
        if action == 'approve' or (undo_token and action not in ('done', 'snooze')):
            return unified_inbox_store().undo_approve(
                profile,
                body.get('item_id'),
                undo_token,
            )
        if action == 'snooze':
            item_id = body.get('item_id')
            if not item_id and isinstance(body.get('item_ids'), list) and body['item_ids']:
                item_id = body['item_ids'][0]
            return unified_inbox_store().undo_snooze(profile, item_id)
        if action == 'done' or 'item_ids' in body:
            ids = body.get('item_ids') if 'item_ids' in body else ([body.get('item_id')] if body.get('item_id') else [])
            return unified_inbox_store().undo_done(profile, ids)
        return unified_inbox_store().undo_approve(
            profile,
            body.get('item_id'),
            undo_token,
        )

    return unified_guarded(run)


@router.post('/unified-inbox/done')
def unified_inbox_done(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        if 'item_ids' in body:
            ids = body.get('item_ids')
        elif 'item_id' in body:
            ids = [body.get('item_id')]
        else:
            raise unified_inbox.UnifiedInboxError('item_id or item_ids required')
        return unified_inbox_store().bulk_done(profile, ids)

    return unified_guarded(run)


@router.post('/unified-inbox/dismiss')
def unified_inbox_dismiss(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().dismiss_item(profile, body.get('item_id'), reason=body.get('reason'))

    return unified_guarded(run)


@router.post('/unified-inbox/snooze')
def unified_inbox_snooze(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().snooze_item(
            profile,
            body.get('item_id'),
            snoozed_until=body.get('snoozed_until'),
            snooze_seconds=body.get('snooze_seconds'),
        )

    return unified_guarded(run)


@router.post('/unified-inbox/reply')
def unified_inbox_reply(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().reply_item(
            profile,
            body.get('item_id'),
            body.get('text'),
        )

    return unified_guarded(run)


@router.post('/unified-inbox/fix')
def unified_inbox_fix(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().fix_item(
            profile,
            body.get('item_id'),
            body.get('action'),
        )

    return unified_guarded(run)


@router.post('/unified-inbox/watchdog/report')
def unified_inbox_watchdog_report(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        return unified_inbox_store().report_watchdog_check(
            profile,
            body.get('check_id'),
            body.get('ok'),
            title=body.get('title'),
            subtitle=body.get('subtitle', ''),
            blocking=body.get('blocking'),
            tier=body.get('tier'),
            metric_value=body.get('metric_value'),
            metric_threshold=body.get('metric_threshold'),
            fix_label=body.get('fix_label', 'Inspect'),
            fix_action=body.get('fix_action', ''),
            self_healing_count=body.get('self_healing_count'),
            push_id=body.get('push_id'),
        )

    return unified_guarded(run)


@router.post('/unified-inbox/watchdog/liveness')
def unified_inbox_watchdog_liveness(body: dict = Depends(payload)):
    def run():
        profile = unified_inbox_profile(body.get('profile'))
        max_silence = body.get('max_silence_seconds', unified_inbox.DEFAULT_MAX_SILENCE_SECONDS)
        return unified_inbox_store().check_watchdog_liveness(profile, max_silence_seconds=max_silence)

    return unified_guarded(run)


@router.post('/dannyos/tasks/patch')
def dannyos_tasks_patch(body: dict = Depends(payload)):
    headers = {'Cache-Control': 'private, no-store'}

    def run():
        try:
            kwargs: dict = {}
            if 'status' in body:
                kwargs['status'] = body['status']
            if 'due_date' in body:
                kwargs['due_date'] = body['due_date']
            if 'expected_updated_at' in body:
                kwargs['expected_updated_at'] = body['expected_updated_at']
            result = dannyos_bridge.patch_task(body.get('task_id'), **kwargs)
            return JSONResponse(result, headers=headers)
        except dannyos_bridge.DannyOSBridgeError as exc:
            return JSONResponse(
                {'error': str(exc), 'code': exc.code},
                status_code=exc.status_code,
                headers=headers,
            )

    return guarded(run)


@router.post('/dannyos/location/update')
def dannyos_location_update(body: dict = Depends(payload)):
    headers = {'Cache-Control': 'private, no-store'}

    def run():
        try:
            result = dannyos_bridge.update_location(body)
            return JSONResponse(result, headers=headers)
        except dannyos_bridge.DannyOSBridgeError as exc:
            return JSONResponse(
                {'error': str(exc), 'code': exc.code},
                status_code=exc.status_code,
                headers=headers,
            )

    return guarded(run)


@router.get('/dannyos/location/status')
def dannyos_location_status():
    headers = {'Cache-Control': 'private, no-store'}
    return guarded(lambda: JSONResponse(dannyos_bridge.location_status(), headers=headers))
