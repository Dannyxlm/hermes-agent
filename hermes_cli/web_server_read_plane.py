"""Dedicated strictly read-only HTTP read plane (:9121).

Offloads high-frequency read traffic (sidebar, project tree, session lists, transcripts and deltas,
git status/branches/worktrees, skills, toolsets) onto a separate single-worker
process with its own Python GIL while keeping all writes, WebSockets, PTYs, hosted rooms, cron
scheduling, and mobile-push outbox draining on the primary gateway (:9120) or dedicated daemons.

Security invariants:
- Default-deny route allowlist: ONLY explicit read routes + ``GET /api/health`` are mounted
  (OpenAPI / Swagger docs disabled). Every other unserved path returns 503 so reverse-proxy
  failover/rollback during deploy skew delegates cleanly to :9120.
- Strict HTTP method gate: any method outside ``GET``, ``HEAD``, ``OPTIONS`` returns 405 with
  ``Allow: GET, HEAD, OPTIONS`` before reaching any handler.
- Host-header validation (``_is_accepted_host``) and trusted local-origin CORS matching :9120.
- Full auth parity with :9120 (OAuth/password/session-token gate when public/gated, loopback
  session token + provisioned ``HERMES_DASHBOARD_SESSION_TOKEN`` + stat-guarded disk
  ``webapp/session-token`` and ``webapp/native-sign-in-tokens.json``).
- Never creates DBs, directories, ``webapp/session-token``, or runs DDL. The one file it writes is its own
  content-free metrics log, and only where that is possible (``_metrics_log_path``).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
import logging
from logging.handlers import RotatingFileHandler
import os
import sqlite3
import sys
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.routing import Route

from gateway.gc_tuning import pause_boot_gc, tune_child_gc
from hermes_cli.dashboard_auth.public_paths import PUBLIC_API_PATHS
from hermes_cli.read_plane_mode import is_read_plane_only, is_read_plane_wal_readonly_error
from hermes_cli.route_metrics import (
    EVENT_LOOP_LAG_WATCHDOG_INTERVAL_S,
    EVENT_LOOP_LAG_WATCHDOG_WARN_S,
    GC_PAUSES,
    METRICS,
    RouteMetrics,
    RouteMetricsMiddleware,
    install_event_loop_lag_monitor,
)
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
from hermes_cli.web_server_surface import route_on
from hermes_constants import get_default_hermes_root, get_hermes_home
from tui_gateway.mobile_widget_http import SNAPSHOT_PATH, widget_snapshot_response

_log = logging.getLogger("hermes_cli.web_server_read_plane")

READ_PLANE_ALLOWED_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
READ_PLANE_UNSERVED_STATUS: int = 503
READ_PLANE_MESSAGES_UNSUPPORTED_QUERY_PARAMS: tuple[str, ...] = ()
_GATEWAY_SESSION_LITERALS = frozenset({
    "/api/sessions/search", "/api/sessions/stats",
})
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


def _use_existing_home(home: Path) -> None:
    """The gateway owns home creation and permissions, including on cold config loads."""
    from hermes_cli.config import _HERMES_HOME_ENSURED

    if is_read_plane_only():
        if not home.is_dir():
            _delegate()
        _HERMES_HOME_ENSURED.update((str(home), str(home.resolve())))


def _prepare_profile_read(profile: str | None = None) -> None:
    from hermes_cli.web_server_profiles import _is_current_profile, _resolve_profile_dir

    home = get_hermes_home() if _is_current_profile(profile) else _resolve_profile_dir((profile or "").strip())
    _use_existing_home(home)


def _configure_read_plane_auth(app: FastAPI, *, bound_host: str, webapp_home: Path) -> None:
    """Configure read-only auth boundary state matching the primary gateway (:9120)."""
    from gateway.webapp_listener import WebappMount, use_own_sign_in, webapp_settings
    from hermes_cli.web_server_session_token import resolve_session_token

    app.state.read_plane_only = True
    app.state.attention_home = webapp_home
    app.state.bound_host = bound_host
    app.state.withhold_session_token = True
    app.state.loopback_companion = None
    app.state._undo_own_sign_in = None

    if os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN", "").strip():  # health: allow HX002 -- shared deployment token env read alongside gateway :9120
        app.state.provisioned_session_token = resolve_session_token()
    else:
        app.state.provisioned_session_token = None

    _use_existing_home(webapp_home)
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
    """Minimal read-only lifespan: installs the 250 ms event-loop lag watchdog and GC pause timing."""
    metrics = getattr(app.state, "route_metrics", None) or METRICS
    remove_gc_monitor = None
    cancel_lag_monitor = None
    try:
        remove_gc_monitor = GC_PAUSES.install()
        cancel_lag_monitor = install_event_loop_lag_monitor(
            asyncio.get_running_loop(),
            interval_s=EVENT_LOOP_LAG_WATCHDOG_INTERVAL_S,
            warn_threshold_s=EVENT_LOOP_LAG_WATCHDOG_WARN_S,
            logger=_log,
            metrics=metrics,
            capture_stack=True,
            role="read_plane",
        )
        yield
    finally:
        if remove_gc_monitor is not None:
            remove_gc_monitor()
        if cancel_lag_monitor is not None:
            cancel_lag_monitor()
        undo = getattr(app.state, "_undo_own_sign_in", None)
        app.state._undo_own_sign_in = None
        if undo is not None:
            undo()


class _MetricsLogHandler(RotatingFileHandler):
    """Owner-only rotating copy of lines that also go to stderr, so losing one here is never an error."""

    def _open(self):
        # Also what a rollover calls: every new file is private from its first byte.
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    opener=lambda path, flags: os.open(path, flags, 0o600))

    def handleError(self, record: logging.LogRecord) -> None:
        """The default prints a traceback to stderr for every line, which a full disk would turn into a flood."""


def _metrics_log_path() -> Path:
    """``HERMES_READ_PLANE_METRICS_LOG``, else ``cache/read-plane-metrics.log`` under the Hermes root, the one
    directory there that the systemd unit (``ProtectHome=read-only``) leaves writable."""
    override = os.environ.get("HERMES_READ_PLANE_METRICS_LOG", "").strip()  # health: allow HX002 -- per-unit path: :9121 shares config.yaml with gateway :9120, which must not write it
    return Path(override) if override else get_default_hermes_root() / "cache" / "read-plane-metrics.log"


def _attach_metrics_log(logs: tuple[logging.Logger, ...], formatter: logging.Formatter) -> None:
    """Copy ``logs`` to the metrics log for readers without journal access. Fails open to stderr alone; a missing
    directory counts as "not writable" because the gateway owns creating them."""
    for log in logs:
        for handler in [h for h in log.handlers if isinstance(h, _MetricsLogHandler)]:
            log.removeHandler(handler)
            handler.close()
    try:
        handler = _MetricsLogHandler(_metrics_log_path(), maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8")
    except OSError as exc:
        _log.info("read plane metrics log is off: %s", exc.strerror)
        return
    handler.setFormatter(formatter)
    for log in logs:
        log.addHandler(handler)


def _configure_read_plane_logging(stream=None) -> tuple[logging.Logger, logging.Logger]:
    """Emit ``route_metrics`` INFO and read-plane watchdog WARNINGs to stderr/journald, and to the metrics log where
    that can be written."""
    target_stream = sys.stderr if stream is None else stream
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def _attach(name: str, level: int) -> logging.Logger:
        log = logging.getLogger(name)
        log.setLevel(level)
        existing = [h for h in log.handlers if getattr(h, "_hermes_read_plane_journal", False)]
        if existing:
            for handler in existing:
                if hasattr(handler, "setStream"):
                    handler.setStream(target_stream)
        else:
            handler = logging.StreamHandler(target_stream)
            handler.setLevel(level)
            handler.setFormatter(formatter)
            handler._hermes_read_plane_journal = True  # type: ignore[attr-defined]
            log.addHandler(handler)
        log.propagate = False
        return log

    metrics_log = _attach("hermes_cli.web_server.route_metrics", logging.INFO)
    rp_log = _attach("hermes_cli.web_server_read_plane", logging.INFO)
    _attach_metrics_log((metrics_log, rp_log), formatter)
    return metrics_log, rp_log


def _delegate() -> None:
    raise HTTPException(status_code=READ_PLANE_UNSERVED_STATUS, detail="Read requires primary gateway")


def _check_plugin_root() -> None:
    from hermes_cli.desktop_plugin_install import DESKTOP_PLUGINS_DIR

    if not (get_default_hermes_root() / DESKTOP_PLUGINS_DIR).is_dir():
        _delegate()


def _check_stat_backend(profile: str | None = None, session_id: str | None = None) -> None:
    from hermes_cli.web_routers.files import _configured_terminal_backend

    _prepare_profile_read(profile)
    backend = _configured_terminal_backend(profile)
    # A running Docker session's mount override lives in the gateway.
    if backend == "ssh" or (session_id is not None and backend == "docker"):
        _delegate()


def _mount_allowlisted_routes(app: FastAPI) -> None:
    """Mount only explicit reads. Keep the gateway's query validation and surface policies."""
    from hermes_cli.dashboard_auth.routes import api_auth_me
    from hermes_cli.web_routers import (
        config_env,
        cron,
        desktop_plugins,
        files,
        gateway_connections,
        git as git_routes,
        profiles as profiles_routes,
        sessions,
        skills as skills_routes,
        tools as tools_routes,
        ui_preferences,
    )

    @app.api_route("/api/health", methods=["GET", "HEAD"])
    async def read_plane_health():
        from hermes_cli.read_plane_manifest import MANIFEST_SCHEMA_VERSION

        route_count = len({r.path for r in app.routes if isinstance(r, Route)})
        return {
            "status": "ok",
            "role": "read_plane",
            "read_only": True,
            "unserved_status": READ_PLANE_UNSERVED_STATUS,
            "read_plane_manifest_schema_version": MANIFEST_SCHEMA_VERSION,
            "read_plane_route_count": route_count,
        }

    @app.api_route(SNAPSHOT_PATH, methods=["GET", "HEAD"])
    async def widget_snapshot(request: Request):
        # The capability is GET-only, including on the primary middleware.
        if request.method != "GET":
            _delegate()
        return await widget_snapshot_response(request, read_plane=True)

    def mount(path, endpoint, *checks):
        app.add_api_route(
            path, endpoint, methods=["GET", "HEAD"], dependencies=[Depends(check) for check in checks],
        )

    # This one handler only: the auth router also holds the login, callback and refresh routes.
    mount("/api/auth/me", api_auth_me)
    # Batch and list-membership must precede the parameterized detail route. REST cursor
    # witnesses come from the same durable SQLite snapshot as the returned rows.
    mount("/api/sessions", sessions.get_sessions, _prepare_profile_read)
    mount("/api/sessions/batch", sessions.get_sessions_batch)
    mount("/api/sessions/list-membership", sessions.get_session_list_membership)
    mount("/api/sessions/{session_id}", sessions.get_session_detail)
    mount("/api/sessions/{session_id}/latest-descendant", sessions.get_session_latest_descendant)
    mount("/api/sessions/{session_id}/messages", sessions.get_session_messages)
    mount("/api/sessions/{session_id}/messages/{message_id}", sessions.get_session_message)
    mount("/api/sessions/{session_id}/timeline", sessions.get_session_timeline)
    mount("/api/profiles", profiles_routes.list_profiles_endpoint)
    mount("/api/config", config_env.get_config, _prepare_profile_read)
    mount("/api/gateway-connections", gateway_connections.list_connections, route_on("gateway_connections"))
    mount("/api/ui-preferences", ui_preferences.get_ui_preferences, route_on("ui_preferences"))
    mount("/api/fs/stat", files.fs_stat, _check_stat_backend)
    mount("/api/cron/jobs", cron.list_cron_jobs)
    plugin_checks = (route_on("desktop_plugins"), _check_plugin_root)
    mount("/api/desktop-plugins/list", desktop_plugins.list_desktop_plugins, *plugin_checks)
    mount("/api/desktop-plugins/read", desktop_plugins.read_desktop_plugin_file, *plugin_checks)
    mount("/api/profiles/projects/tree", profiles_routes.get_profiles_projects_tree)
    mount("/api/profiles/sessions/sidebar", profiles_routes.get_profiles_sessions_sidebar)
    mount("/api/profiles/sessions", profiles_routes.get_profiles_sessions)
    mount("/api/git/status", git_routes.git_status_route)
    mount("/api/git/worktrees", git_routes.git_worktrees_route)
    mount("/api/git/branches", git_routes.git_branches_route)
    mount("/api/git/base-branches", git_routes.git_base_branches_route)
    mount("/api/skills", skills_routes.get_skills)
    mount("/api/skills/content", skills_routes.get_skill_content)
    mount("/api/tools/toolsets", tools_routes.get_toolsets)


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
    #   (the exact widget path uses its own capability instead of general auth)
    #   -> Gated OAuth/Cookie auth -> Loopback session-token auth -> Unserved route 503 gate -> Route handler.

    @app.middleware("http")
    async def _unserved_route_to_503(request: Request, call_next):
        path = request.url.path
        if path in _GATEWAY_SESSION_LITERALS or (
            path.startswith("/api/sessions/")
            and path.endswith("/messages/around")
            and path.count("/") == 5
        ):
            return JSONResponse(status_code=503, content={"detail": "Route requires primary gateway"})
        response = await call_next(request)
        if response.status_code == 404 and request.scope.get("route") is None:
            return JSONResponse(
                status_code=READ_PLANE_UNSERVED_STATUS,
                content={"detail": "Route not served by read plane; delegating to primary gateway"},
            )
        return response

    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if (
            not getattr(request.state, "token_authenticated", False)
            and not getattr(request.state, "native_http_principal", None)
            and not getattr(request.app.state, "auth_required", False)
            and path.startswith("/api/")
            and path not in PUBLIC_API_PATHS
        ):
            if not _has_valid_read_plane_session_token(request):
                return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            request.state.loopback_token_verified = True  # read by dashboard_auth.routes.api_auth_me
        return await call_next(request)

    @app.middleware("http")
    async def _token_auth_seam(request: Request, call_next):
        from hermes_cli.dashboard_auth.middleware import gated_auth_middleware
        from hermes_cli.dashboard_auth.native_http import authenticate_native_http, native_profile_scope
        from hermes_cli.dashboard_auth.token_auth import token_auth_middleware

        # Never hand a widget capability to a general-purpose auth provider.
        if request.url.path == SNAPSHOT_PATH and request.method in {"GET", "HEAD"}:
            return await call_next(request)

        rejection = await authenticate_native_http(request)
        if rejection is not None:
            return rejection
        with native_profile_scope(request):
            session_gate = partial(auth_middleware, call_next=call_next)
            dashboard_gate = partial(gated_auth_middleware, call_next=session_gate)
            return await token_auth_middleware(request, dashboard_gate)

    @app.middleware("http")
    async def read_only_method_gate(request: Request, call_next):
        if request.method.upper() not in READ_PLANE_ALLOWED_METHODS:
            return JSONResponse(
                status_code=405,
                content={"detail": "Method Not Allowed"},
                headers={"Allow": "GET, HEAD, OPTIONS"},
            )
        if request.headers.get("x-hermes-gateway-ticket"):
            return JSONResponse(status_code=503, content={"detail": "Ticket requires primary gateway"})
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
    resume_gc = pause_boot_gc()  # until ``tune_child_gc``, or here for a start that never got that far
    try:
        _serve_read_plane(host, port)
    finally:
        resume_gc()


def _serve_read_plane(host: str, port: int) -> None:
    os.environ["HERMES_READ_PLANE_ONLY"] = "1"  # health: allow HX002 -- per-unit systemd flag (:9121 shares config.yaml with gateway :9120)
    os.environ["HERMES_DASHBOARD_NO_BACKGROUND_SERVICES"] = "1"  # health: allow HX002 -- per-unit systemd flag (:9121 shares config.yaml with gateway :9120)

    from hermes_cli.resource_limits import apply_nofile_soft_limit

    _use_existing_home(get_hermes_home())
    apply_nofile_soft_limit()

    try:
        from hermes_cli.plugins import discover_plugins

        discover_plugins()
    except Exception as exc:  # health: allow BLE001 -- mirror dashboard startup; fail-closed gate enforces missing providers
        _log.warning("Plugin discovery failed during read-plane startup: %s", exc)

    _configure_read_plane_logging()
    app = create_read_plane_app(bound_host=host, bound_port=port)

    import uvicorn

    undo_gc_tuning = tune_child_gc(_log)
    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            workers=1,
            timeout_keep_alive=65,
            proxy_headers=bool(getattr(app.state, "auth_required", False)),
            log_level="warning",
        )
    finally:
        undo_gc_tuning()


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
