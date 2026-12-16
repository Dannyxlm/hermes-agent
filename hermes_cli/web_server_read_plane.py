"""Dedicated strictly read-only HTTP read plane (:9121).

Offloads high-frequency read traffic (sidebar, project tree, session lists, full transcript pages,
git status/branches/worktrees, skills, toolsets) onto a separate single-worker
process with its own Python GIL while keeping all writes, WebSockets, PTYs, hosted rooms, cron
reads/scheduling, and mobile-push outbox draining on the primary gateway (:9120) or dedicated daemons.

Security invariants:
- Default-deny route allowlist: ONLY the 11 allowlisted GET routes + ``GET /api/health`` are mounted
  (OpenAPI / Swagger docs disabled). Every other unserved path returns 503 so reverse-proxy
  failover/rollback during deploy skew delegates cleanly to :9120.
- Strict HTTP method gate: any method outside ``GET``, ``HEAD``, ``OPTIONS`` returns 405 with
  ``Allow: GET, HEAD, OPTIONS`` before reaching any handler.
- Host-header validation (``_is_accepted_host``) and trusted local-origin CORS matching :9120.
- Full auth parity with :9120 (OAuth/password/session-token gate when public/gated, loopback
  session token + provisioned ``HERMES_DASHBOARD_SESSION_TOKEN`` + stat-guarded disk
  ``webapp/session-token`` and ``webapp/native-sign-in-tokens.json``).
- Zero disk writes: never creates DBs, directories, ``webapp/session-token``, or runs DDL.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from hermes_cli.dashboard_auth.public_paths import PUBLIC_API_PATHS
from hermes_cli.read_plane_mode import is_read_plane_wal_readonly_error
from hermes_cli.route_metrics import RouteMetrics, RouteMetricsMiddleware
from hermes_cli.web_routers.sessions import _ToolPreviewChars
from hermes_cli.web_server_boundary import (
    DashboardAuthRefusal,
    _dashboard_public_hosts,
    _dashboard_public_origins,
    _is_accepted_host,
    is_trusted_local_origin,
    listener_auth_required,
    matches_loopback_session_token,
    public_url_hosts,
    public_url_origins,
    should_require_auth,
    public_hosts_engage_gate,
)
from hermes_constants import get_hermes_home

_log = logging.getLogger("hermes_cli.web_server_read_plane")

READ_PLANE_ALLOWED_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
READ_PLANE_UNSERVED_STATUS: int = 503
READ_PLANE_MESSAGES_UNSUPPORTED_QUERY_PARAMS: tuple[str, ...] = (
    "after_row_id",
    "have_cursor",
    "return_cursor",
)
_SESSION_HEADER_NAME = "x-hermes-session-token"


class _ReadPlaneCORSMiddleware(CORSMiddleware):
    """Loopback-only CORS middleware bound to one read-plane app's boundary state."""

    def __init__(self, app, *, state, **kwargs):
        super().__init__(app, **kwargs)
        self._state = state

    def is_allowed_origin(self, origin: str) -> bool:
        return is_trusted_local_origin(origin, self._state)


def _active_loopback_session_token(request: Request) -> str:
    """Resolve the active loopback session token read-only for *request*."""
    state = request.app.state
    if getattr(state, "ui_surface", None) == "webapp":
        from hermes_cli.webapp_sign_in import read_disk_browser_credential

        home = getattr(state, "webapp_home", None)
        return read_disk_browser_credential(Path(home) if home is not None else None) or ""
    return getattr(state, "session_token", "") or ""


def _has_valid_read_plane_session_token(request: Request) -> bool:
    """True when *request* carries a valid loopback or provisioned session token."""
    state = request.app.state
    session_token = _active_loopback_session_token(request)
    session_header = request.headers.get(_SESSION_HEADER_NAME, "")
    if session_header and matches_loopback_session_token(session_header, session_token, state):
        return True
    auth = request.headers.get("authorization", "")
    return auth.startswith("Bearer ") and matches_loopback_session_token(auth[7:], session_token, state)


def _configure_read_plane_auth(app: FastAPI, *, bound_host: str, webapp_home: Path) -> None:
    """Configure read-only auth boundary state matching the primary gateway (:9120)."""
    from gateway.webapp_listener import WebappMount, use_own_sign_in, webapp_settings
    from hermes_cli.web_server_session_token import resolve_session_token

    app.state.read_plane_only = True
    app.state.bound_host = bound_host
    app.state.withhold_session_token = True
    app.state.loopback_companion = None
    app.state._undo_own_sign_in = None

    if os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN", "").strip():  # health: allow HX002 -- shared deployment token env read alongside gateway :9120
        app.state.provisioned_session_token = resolve_session_token()
    else:
        app.state.provisioned_session_token = None

    settings = webapp_settings(webapp_home)
    if settings.enabled:
        app.state.ui_surface = "webapp"
        app.state.webapp_home = webapp_home
        app.state.listener_public_url = settings.public_url
        app.state.session_token = ""
        mount = WebappMount(dist=webapp_home, home=webapp_home, public_url=settings.public_url)
        app.state._undo_own_sign_in = use_own_sign_in(mount)
        app.state.trusted_public_hosts = public_url_hosts(settings.public_url)
        app.state.trusted_public_origins = public_url_origins(settings.public_url)
        app.state.auth_required = (
            listener_auth_required(bound_host, app.state.trusted_public_hosts)
            or listener_auth_required(settings.host, app.state.trusted_public_hosts)
        )
    else:
        app.state.session_token = app.state.provisioned_session_token or resolve_session_token()
        app.state.trusted_public_hosts = _dashboard_public_hosts()
        app.state.trusted_public_origins = _dashboard_public_origins()
        app.state.auth_required = should_require_auth(bound_host) or public_hosts_engage_gate(
            app.state.trusted_public_hosts
        )

    if app.state.auth_required:
        from hermes_cli.dashboard_auth import list_providers

        if not list_providers():
            undo = app.state._undo_own_sign_in
            app.state._undo_own_sign_in = None
            if undo is not None:
                undo()
            raise DashboardAuthRefusal(
                f"Read plane on {bound_host} requires dashboard authentication, "
                "but no auth provider is registered. Configure a dashboard auth provider "
                "(e.g., password, OAuth, or HERMES_DASHBOARD_SESSION_TOKEN) and restart."
            )
        _log.info(
            "Read plane binding to %s with auth gate enabled. Providers: %s",
            bound_host,
            ", ".join(p.name for p in list_providers()),
        )


@asynccontextmanager
async def _read_plane_lifespan(app: FastAPI):
    """Minimal read-only lifespan: zero background services; RouteMetricsMiddleware owns its reporter."""
    try:
        yield
    finally:
        undo = getattr(app.state, "_undo_own_sign_in", None)
        app.state._undo_own_sign_in = None
        if undo is not None:
            undo()


def _mount_allowlisted_routes(app: FastAPI) -> None:
    """Mount ONLY the exact allowlisted read-only GET routes + /api/health."""
    from hermes_cli.web_routers import (
        git as git_routes,
        profiles as profiles_routes,
        sessions as sessions_routes,
        skills as skills_routes,
        tools as tools_routes,
    )

    @app.api_route("/api/health", methods=["GET", "HEAD"])
    async def read_plane_health():
        return {"status": "ok", "role": "read_plane", "read_only": True}

    @app.api_route("/api/sessions/{session_id}/messages", methods=["GET", "HEAD"])
    async def read_plane_get_session_messages(
        session_id: str,
        profile: Optional[str] = None,
        limit: Optional[int] = Query(None, ge=0),
        offset: int = Query(0, ge=0),
        order: Optional[str] = Query(None),
        include_compacted: bool = Query(False),
        inline_images: Optional[bool] = Query(None),
        display_only: bool = Query(False),
        source: Optional[str] = Query(None),
        tool_preview_chars: _ToolPreviewChars = None,
        before_cursor: Optional[str] = None,
        after_row_id: Optional[int] = None,
        have_cursor: Optional[str] = None,
        return_cursor: bool = False,
        *,
        request: Request = None,
    ):
        # Delta/cursor queries require the primary gateway's live in-process event_replay ledger.
        # Return 503 (never 400) so nginx proxy_next_upstream failover/rollback delegates cleanly to :9120.
        if after_row_id is not None or have_cursor is not None or return_cursor:
            raise HTTPException(
                status_code=READ_PLANE_UNSERVED_STATUS,
                detail="History delta/cursor queries must target the primary gateway",
            )
        return await sessions_routes.get_session_messages(
            session_id=session_id,
            profile=profile,
            limit=limit,
            offset=offset,
            order=order,
            include_compacted=include_compacted,
            inline_images=inline_images,
            display_only=display_only,
            source=source,
            tool_preview_chars=tool_preview_chars,
            before_cursor=before_cursor,
            after_row_id=None,
            have_cursor=None,
            return_cursor=False,
            request=request,
        )

    app.add_api_route("/api/profiles/projects/tree", profiles_routes.get_profiles_projects_tree, methods=["GET", "HEAD"])
    app.add_api_route(
        "/api/profiles/sessions/sidebar", profiles_routes.get_profiles_sessions_sidebar, methods=["GET", "HEAD"]
    )
    app.add_api_route("/api/profiles/sessions", profiles_routes.get_profiles_sessions, methods=["GET", "HEAD"])
    app.add_api_route("/api/git/status", git_routes.git_status_route, methods=["GET", "HEAD"])
    app.add_api_route("/api/git/worktrees", git_routes.git_worktrees_route, methods=["GET", "HEAD"])
    app.add_api_route("/api/git/branches", git_routes.git_branches_route, methods=["GET", "HEAD"])
    app.add_api_route("/api/git/base-branches", git_routes.git_base_branches_route, methods=["GET", "HEAD"])
    app.add_api_route("/api/skills", skills_routes.get_skills, methods=["GET", "HEAD"])
    app.add_api_route("/api/skills/content", skills_routes.get_skill_content, methods=["GET", "HEAD"])
    app.add_api_route("/api/tools/toolsets", tools_routes.get_toolsets, methods=["GET", "HEAD"])


def create_read_plane_app(
    *,
    bound_host: str = "127.0.0.1",
    bound_port: int = 9121,
    webapp_home: Path | None = None,
) -> FastAPI:
    """Build the strictly read-only FastAPI application for the dedicated read plane (:9121)."""
    home = Path(webapp_home) if webapp_home is not None else get_hermes_home()
    app = FastAPI(
        title="Hermes Read Plane",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_read_plane_lifespan,
    )
    app.state.bound_port = bound_port
    _configure_read_plane_auth(app, bound_host=bound_host, webapp_home=home)
    _mount_allowlisted_routes(app)

    @app.exception_handler(sqlite3.OperationalError)
    async def _read_plane_sqlite_readonly_handler(_request: Request, exc: sqlite3.OperationalError):
        if is_read_plane_wal_readonly_error(exc):
            return JSONResponse(
                status_code=503,
                content={"detail": "Read plane cannot read closed WAL database; delegating to primary gateway"},
            )
        raise exc

    # Middleware registration order (Starlette onion: last added runs first).
    # Execution order on incoming request:
    #   CORS -> RouteMetrics -> Host check -> Method gate (405) -> Token/Native auth
    #   -> Gated OAuth/Cookie auth -> Loopback session-token auth -> Unserved route 503 gate -> Route handler.

    @app.middleware("http")
    async def _unserved_route_to_503(request: Request, call_next):
        response = await call_next(request)
        if response.status_code == 404 and request.scope.get("route") is None:
            return JSONResponse(
                status_code=READ_PLANE_UNSERVED_STATUS,
                content={"detail": "Route not served by read plane; delegating to primary gateway"},
            )
        return response

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if (
            not getattr(request.state, "token_authenticated", False)
            and not getattr(request.state, "native_http_principal", None)
            and not getattr(request.app.state, "auth_required", False)
            and path.startswith("/api/")
            and path not in PUBLIC_API_PATHS
            and not _has_valid_read_plane_session_token(request)
        ):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        return await call_next(request)

    @app.middleware("http")
    async def _dashboard_auth_gate(request: Request, call_next):
        from hermes_cli.dashboard_auth.middleware import gated_auth_middleware

        return await gated_auth_middleware(request, call_next)

    @app.middleware("http")
    async def _token_auth_seam(request: Request, call_next):
        from hermes_cli.dashboard_auth.native_http import authenticate_native_http, native_profile_scope
        from hermes_cli.dashboard_auth.token_auth import token_auth_middleware

        rejection = await authenticate_native_http(request)
        if rejection is not None:
            return rejection
        with native_profile_scope(request):
            return await token_auth_middleware(request, call_next)

    @app.middleware("http")
    async def read_only_method_gate(request: Request, call_next):
        if request.method.upper() not in READ_PLANE_ALLOWED_METHODS:
            return JSONResponse(
                status_code=405,
                content={"detail": "Method Not Allowed"},
                headers={"Allow": "GET, HEAD, OPTIONS"},
            )
        return await call_next(request)

    @app.middleware("http")
    async def host_header_middleware(request: Request, call_next):
        bound = getattr(app.state, "bound_host", None)
        if bound and not _is_accepted_host(
            request.headers.get("host", ""),
            bound,
            getattr(app.state, "trusted_public_hosts", frozenset()),
            False,
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "detail": (
                        "Invalid Host header. Dashboard requests must use the "
                        "bound hostname or the configured public hostname."
                    ),
                },
            )
        return await call_next(request)

    metrics = RouteMetrics(role="read_plane")
    app.state.route_metrics = metrics
    app.add_middleware(RouteMetricsMiddleware, metrics=metrics)
    app.add_middleware(
        _ReadPlaneCORSMiddleware,
        state=app.state,
        allow_methods=["GET", "HEAD", "OPTIONS"],
        allow_headers=["*"],
    )
    return app


def run_read_plane(host: str = "127.0.0.1", port: int = 9121) -> None:
    """Start the dedicated strictly read-only read-plane HTTP listener (single worker)."""
    os.environ["HERMES_READ_PLANE_ONLY"] = "1"  # health: allow HX002 -- per-unit systemd flag (:9121 shares config.yaml with gateway :9120)
    os.environ["HERMES_DASHBOARD_NO_BACKGROUND_SERVICES"] = "1"  # health: allow HX002 -- per-unit systemd flag (:9121 shares config.yaml with gateway :9120)

    from hermes_cli.resource_limits import apply_nofile_soft_limit

    apply_nofile_soft_limit()

    try:
        from hermes_cli.plugins import discover_plugins

        discover_plugins()
    except Exception as exc:  # health: allow BLE001 -- mirror dashboard startup; fail-closed gate enforces missing providers
        _log.warning("Plugin discovery failed during read-plane startup: %s", exc)

    app = create_read_plane_app(bound_host=host, bound_port=port)

    import uvicorn

    uvicorn.run(
        app,
        host=host,
        port=port,
        workers=1,
        timeout_keep_alive=30,
        proxy_headers=bool(getattr(app.state, "auth_required", False)),
        log_level="warning",
    )


def cmd_read_plane(args) -> int:
    """CLI handler for ``hermes read-plane``."""
    host = getattr(args, "host", "127.0.0.1") or "127.0.0.1"
    port = int(getattr(args, "port", 9121))
    try:
        run_read_plane(host=host, port=port)
    except DashboardAuthRefusal as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_status
    return 0
