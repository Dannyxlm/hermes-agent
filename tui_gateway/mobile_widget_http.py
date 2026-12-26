"""An exact GET capability handler, not an authentication bypass or token provider."""
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

SNAPSHOT_PATH = "/api/mobile/widgets/snapshot"
_PAGE_SIZE_RE = re.compile(r"^[1-9][0-9]*$")
_ALLOWED_INBOX_QUERY_KEYS = frozenset({"inbox", "cursor", "page_size", "if_revision", "if_epoch"})

_RO_STORES: OrderedDict[str, object] = OrderedDict()
_RO_STORES_LOCK = threading.Lock()
_MAX_RO_STORES = 8


def _request_app(request):
    try:
        return getattr(request, "app", None)
    except KeyError:
        return None


def _is_read_plane(request, read_plane):
    if read_plane is not None:
        return bool(read_plane)
    app = _request_app(request)
    state = getattr(app, "state", None)
    if getattr(state, "read_plane_only", False):
        return True
    from hermes_cli.read_plane_mode import is_read_plane_only
    return is_read_plane_only()


def _resolve_read_plane_home(request, hermes_home):
    if hermes_home is not None:
        return Path(hermes_home).resolve()
    app = _request_app(request)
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


def _snapshot_etag(token: str, snapshot: dict, *, page_size: int | None = None) -> str:
    from hermes_cli.web_swr_cache import format_etag
    from .mobile_widget_inbox import DEFAULT_PAGE_SIZE

    stable = {k: v for k, v in snapshot.items() if k != "generated_at"}
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    etag_input: dict[str, object] = {"t": token_digest, "s": stable}
    if page_size is not None and page_size != DEFAULT_PAGE_SIZE:
        etag_input["p"] = page_size
    payload = json.dumps(
        etag_input,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return format_etag(hashlib.sha256(payload).hexdigest()[:32])


def _parse_inbox_query(query) -> tuple[str | None, int | None, str | None, str | None]:
    """Validate and extract ``(cursor, page_size, if_revision, if_epoch)`` for ``?inbox=1``."""
    from .mobile_widget_inbox import MAX_PAGE_SIZE

    if set(query) - _ALLOWED_INBOX_QUERY_KEYS or query.getlist("inbox") != ["1"]:
        raise ValueError("invalid query")
    for key in ("cursor", "page_size", "if_revision", "if_epoch"):
        if len(query.getlist(key)) > 1:
            raise ValueError("invalid query")
    cursor = query.get("cursor")
    page_size: int | None = None
    raw_page_size = query.get("page_size")
    if raw_page_size is not None:
        if not _PAGE_SIZE_RE.fullmatch(raw_page_size):
            raise ValueError("invalid page_size")
        page_size = int(raw_page_size)
        if not (1 <= page_size <= MAX_PAGE_SIZE):
            raise ValueError("invalid page_size")
    if_revision = query.get("if_revision")
    if_epoch = query.get("if_epoch")
    if if_epoch is not None and if_revision is None:
        raise ValueError("if_epoch requires if_revision")
    if if_revision is not None:
        if cursor is not None or not (1 <= len(if_revision) <= 128):
            raise ValueError("invalid if_revision")
    if if_epoch is not None and not (1 <= len(if_epoch) <= 128):
        raise ValueError("invalid if_epoch")
    return cursor, page_size, if_revision, if_epoch


def _inbox_coverage_valid(snapshot: dict) -> bool:
    """True when an inbox snapshot has complete coverage and a live process/sidecar epoch."""
    scope = snapshot.get("inbox_summary_scope")
    if not isinstance(scope, dict):
        return True  # v1 widget snapshots carry no inbox_summary_scope
    return (
        scope.get("pending_complete") is True
        and scope.get("replies_complete") is True
        and scope.get("pending_epoch") not in (None, "")
    )


def _revision_query_matches(
    snapshot: dict,
    *,
    if_revision: str | None,
    if_epoch: str | None,
    page_size: int | None = None,
) -> bool:
    """Short-circuit ``if_revision`` only at the default page size when revision, epoch, AND full coverage all match."""
    from .mobile_widget_inbox import DEFAULT_PAGE_SIZE

    if page_size is not None and page_size != DEFAULT_PAGE_SIZE:
        return False
    if if_revision is None or if_epoch is None:
        return False
    if snapshot.get("revision") != if_revision:
        return False
    scope = snapshot.get("inbox_summary_scope")
    if not isinstance(scope, dict):
        return False
    return (
        scope.get("pending_complete") is True
        and scope.get("replies_complete") is True
        and scope.get("pending_epoch") is not None
        and str(scope.get("pending_epoch")) == if_epoch
    )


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
        page_size: int | None = None
        if_revision: str | None = None
        if_epoch: str | None = None
        if query:
            cursor, page_size, if_revision, if_epoch = _parse_inbox_query(query)
            extra_kwargs = {"page_size": page_size} if page_size is not None else {}
            if is_rp:
                snapshot = await run_in_threadpool(
                    inbox_snapshot, store, token, cursor,
                    read_plane=True, hermes_home=rp_home, **extra_kwargs,
                )
            elif extra_kwargs:
                snapshot = await run_in_threadpool(inbox_snapshot, store, token, cursor, **extra_kwargs)
            else:
                snapshot = await run_in_threadpool(inbox_snapshot, store, token, cursor)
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

    etag = _snapshot_etag(token, snapshot, page_size=page_size)
    response_headers = {**headers, "ETag": etag}
    if _inbox_coverage_valid(snapshot) and (
        etag_matches_if_none_match(etag, request.headers.get("if-none-match", ""), weak_comparison=True)
        or _revision_query_matches(snapshot, if_revision=if_revision, if_epoch=if_epoch, page_size=page_size)
    ):
        return Response(status_code=304, headers=response_headers)
    return JSONResponse(snapshot, headers=response_headers)
