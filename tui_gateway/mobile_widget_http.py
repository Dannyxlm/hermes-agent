"""An exact GET capability handler, not an authentication bypass or token provider."""
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

SNAPSHOT_PATH = "/api/mobile/widgets/snapshot"

_RO_STORES: OrderedDict[str, object] = OrderedDict()
_RO_STORES_LOCK = threading.Lock()
_MAX_RO_STORES = 8


def _is_read_plane(request, read_plane):
    if read_plane is not None:
        return bool(read_plane)
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    if getattr(state, "read_plane_only", False):
        return True
    from hermes_cli.read_plane_mode import is_read_plane_only
    return is_read_plane_only()


def _resolve_read_plane_home(request, hermes_home):
    if hermes_home is not None:
        return Path(hermes_home).resolve()
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    configured = getattr(state, "webapp_home", None)
    if configured is not None:
        return Path(configured).resolve()
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def _read_only_store(hermes_home: Path):
    from .mobile_push_widgets import ReadOnlyWidgetStore

    outbox_path = (hermes_home / "mobile-push" / "outbox.sqlite3").resolve()
    key = str(outbox_path)
    with _RO_STORES_LOCK:
        store = _RO_STORES.get(key)
        if store is None:
            store = ReadOnlyWidgetStore(outbox_path)
            _RO_STORES[key] = store
            while len(_RO_STORES) > _MAX_RO_STORES:
                _, evicted = _RO_STORES.popitem(last=False)
                evicted.close()
        else:
            _RO_STORES.move_to_end(key)
        return store


def _snapshot_etag(token: str, snapshot: dict) -> str:
    from hermes_cli.web_swr_cache import format_etag

    stable = {k: v for k, v in snapshot.items() if k != "generated_at"}
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    payload = json.dumps(
        {"t": token_digest, "s": stable},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return format_etag(hashlib.sha256(payload).hexdigest()[:32])


def _v1_read_plane_snapshot(store, token: str, hermes_home: Path):
    from .inbox_summaries import read_widget_attention_sidecar

    snapshot = store.widget_snapshot(token)
    # Require a fresh runtime sidecar on :9121 so stale/missing state fails over to :9120.
    read_widget_attention_sidecar(hermes_home)
    return snapshot


async def widget_snapshot_response(request, *, service=None, read_plane=None, hermes_home=None):
    if request.method != "GET" or request.url.path != SNAPSHOT_PATH:
        return None
    authorization = request.headers.get("authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    is_rp = _is_read_plane(request, read_plane)
    rp_home = _resolve_read_plane_home(request, hermes_home) if is_rp else None
    headers = {"Cache-Control": "no-store"}
    # Never forward this credential to a general-purpose authentication provider.
    if service is not None:
        store = service.store
    elif is_rp:
        store = _read_only_store(rp_home)
    else:
        from tui_gateway import server
        service = server._mobile_push_service()
        if service is None:
            return JSONResponse({"detail": "Unavailable"}, status_code=503, headers=headers)
        store = service.store
    if not is_rp:
        from .inbox_summaries import ensure_widget_attention_publisher
        ensure_widget_attention_publisher(hermes_home)
    try:
        from .inbox_summaries import WidgetAttentionSidecarUnavailable
        from .mobile_widget_inbox import inbox_snapshot, WidgetInboxChanged

        query = request.query_params
        if query:
            if set(query) - {"inbox", "cursor"} or query.getlist("inbox") != ["1"] or len(query.getlist("cursor")) > 1:
                raise ValueError("invalid query")
            if is_rp:
                snapshot = await run_in_threadpool(
                    inbox_snapshot, store, token, query.get("cursor"),
                    read_plane=True, hermes_home=rp_home,
                )
            else:
                snapshot = await run_in_threadpool(inbox_snapshot, store, token, query.get("cursor"))
        else:
            if is_rp:
                snapshot = await run_in_threadpool(_v1_read_plane_snapshot, store, token, rp_home)
            else:
                snapshot = await run_in_threadpool(store.widget_snapshot, token)
    except PermissionError:
        return JSONResponse({"detail": "Unauthorized"}, status_code=401, headers=headers)
    except WidgetInboxChanged:
        return JSONResponse({"detail": "Inbox changed; retry from the first page"}, status_code=409, headers=headers)
    except ValueError:
        return JSONResponse({"detail": "Invalid widget query"}, status_code=400, headers=headers)
    except (WidgetAttentionSidecarUnavailable, OSError, RuntimeError, sqlite3.Error):
        return JSONResponse({"detail": "Unavailable"}, status_code=503, headers=headers)
    from hermes_cli.web_swr_cache import etag_matches_if_none_match

    etag = _snapshot_etag(token, snapshot)
    response_headers = {**headers, "ETag": etag}
    if etag_matches_if_none_match(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers=response_headers)
    return JSONResponse(snapshot, headers=response_headers)
