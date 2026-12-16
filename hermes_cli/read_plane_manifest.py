"""Deterministic route + middleware manifest exporter for :9120 and :9121 parity gating.

Exports a machine-readable JSON manifest covering:
- All HTTP routes mounted on the primary gateway (:9120), including GET/HEAD and write methods.
- Middleware-intercepted paths in ``_token_auth_seam`` (notably ``/api/mobile/widgets/snapshot``,
  which terminates the middleware chain and is otherwise invisible to ``app.routes``).
- WebSocket routes and static mounts on :9120.
- All allowlisted routes mounted on the dedicated read plane (:9121) and their unsupported query params.

Usage:
    python -m hermes_cli.read_plane_manifest [--output <path>] [--compact]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional, Sequence

from fastapi import FastAPI
from starlette.routing import Mount, Route, WebSocketRoute

from hermes_cli.dashboard_auth.peer_pass import PEER_PREFIX
from hermes_cli.web_server_read_plane import (
    READ_PLANE_ALLOWED_METHODS,
    READ_PLANE_MESSAGES_UNSUPPORTED_QUERY_PARAMS,
    READ_PLANE_UNSERVED_STATUS,
    _mount_allowlisted_routes,
)
from tui_gateway.mobile_widget_http import SNAPSHOT_PATH

MANIFEST_SCHEMA_VERSION = 1
_READ_ONLY_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_ALL_HTTP_METHODS: tuple[str, ...] = ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT")
_MESSAGES_ROUTE_PATH = "/api/sessions/{session_id}/messages"


def _classify_methods(methods: set[str] | Sequence[str]) -> tuple[list[str], list[str], list[str]]:
    normalized = sorted({m.upper() for m in methods if m})
    read_methods = [m for m in normalized if m in _READ_ONLY_METHODS]
    write_methods = [m for m in normalized if m not in _READ_ONLY_METHODS]
    return normalized, read_methods, write_methods


def middleware_intercepted_routes() -> list[dict[str, Any]]:
    """Return deterministic records for paths intercepted by ``_token_auth_seam`` on :9120."""
    entries = [
        {
            "handler": "tui_gateway.mobile_widget_http.widget_snapshot_response",
            "match": "exact",
            "methods": ["GET"],
            "middleware": "_token_auth_seam",
            "path": SNAPSHOT_PATH,
            "regex": f"^{re.escape(SNAPSHOT_PATH)}$",
            "terminates_chain": True,
        },
        {
            "handler": "hermes_cli.pool_claim.pool_claim_auth_middleware",
            "match": "exact",
            "methods": ["POST"],
            "middleware": "_token_auth_seam",
            "path": "/api/pool/claim",
            "regex": f"^{re.escape('/api/pool/claim')}$",
            "terminates_chain": False,
        },
        {
            "handler": "hermes_cli.dashboard_auth.peer_pass.peer_pass_middleware",
            "match": "prefix",
            "methods": list(_ALL_HTTP_METHODS),
            "middleware": "_token_auth_seam",
            "path": PEER_PREFIX,
            "regex": f"^{re.escape(PEER_PREFIX)}.*$",
            "terminates_chain": False,
        },
    ]
    return sorted(entries, key=lambda item: (item["path"], item["middleware"], item["handler"]))


def extract_http_routes(app: FastAPI, *, source: str = "app_route") -> list[dict[str, Any]]:
    """Extract all HTTP ``Route`` / ``APIRoute`` entries from *app*, merged deterministically by path."""
    by_path: dict[str, dict[str, Any]] = {}
    for route in app.routes:
        if not isinstance(route, Route):
            continue
        path = route.path
        route_methods = set(route.methods or ())
        existing = by_path.get(path)
        if existing is None:
            by_path[path] = {
                "path": path,
                "methods_set": route_methods,
                "regex": route.path_regex.pattern,
                "source": source,
            }
        else:
            existing["methods_set"].update(route_methods)

    result: list[dict[str, Any]] = []
    for path in sorted(by_path):
        entry = by_path[path]
        methods, read_methods, write_methods = _classify_methods(entry["methods_set"])
        result.append(
            {
                "is_templated": "{" in path,
                "methods": methods,
                "path": path,
                "read_methods": read_methods,
                "regex": entry["regex"],
                "source": entry["source"],
                "write_methods": write_methods,
            }
        )
    return result


def extract_websocket_routes(app: FastAPI) -> list[dict[str, Any]]:
    """Extract all WebSocket routes from *app*, sorted deterministically by path."""
    seen: dict[str, dict[str, Any]] = {}
    for route in app.routes:
        if not isinstance(route, WebSocketRoute):
            continue
        path = route.path
        if path not in seen:
            seen[path] = {
                "is_templated": "{" in path,
                "path": path,
                "regex": route.path_regex.pattern,
            }
    return [seen[p] for p in sorted(seen)]


def extract_mounts(app: FastAPI) -> list[dict[str, Any]]:
    """Extract all Starlette ``Mount`` entries from *app*, sorted deterministically by path."""
    seen: dict[str, dict[str, Any]] = {}
    for route in app.routes:
        if not isinstance(route, Mount):
            continue
        path = route.path
        if path not in seen:
            seen[path] = {
                "path": path,
                "regex": route.path_regex.pattern,
            }
    return [seen[p] for p in sorted(seen)]


def _build_introspection_read_plane_app() -> FastAPI:
    """Create a pure in-memory FastAPI app with the exact allowlisted :9121 routes mounted."""
    rp_app = FastAPI(title="Hermes Read Plane", docs_url=None, redoc_url=None, openapi_url=None)
    _mount_allowlisted_routes(rp_app)
    return rp_app


def build_read_plane_manifest(
    *,
    gateway_app: Optional[FastAPI] = None,
    read_plane_app: Optional[FastAPI] = None,
) -> dict[str, Any]:
    """Build the complete, deterministic :9120 + :9121 route and middleware manifest."""
    if gateway_app is None:
        from hermes_cli.web_server import app as default_gateway_app

        gateway_app = default_gateway_app
    if read_plane_app is None:
        read_plane_app = _build_introspection_read_plane_app()

    mw_routes = middleware_intercepted_routes()
    gateway_routes = extract_http_routes(gateway_app, source="app_route")
    gateway_paths = {item["path"] for item in gateway_routes}

    # Include chain-terminating middleware routes (e.g. /api/mobile/widgets/snapshot) in
    # gateway_routes too so consumers iterating gateway_routes never miss invisible handlers.
    for mw in mw_routes:
        if not mw["terminates_chain"] or mw["path"] in gateway_paths:
            continue
        methods, read_methods, write_methods = _classify_methods(mw["methods"])
        gateway_routes.append(
            {
                "is_templated": "{" in mw["path"],
                "methods": methods,
                "path": mw["path"],
                "read_methods": read_methods,
                "regex": mw["regex"],
                "source": mw["middleware"],
                "write_methods": write_methods,
            }
        )
        gateway_paths.add(mw["path"])

    gateway_routes.sort(key=lambda item: (item["path"], item["source"]))

    rp_routes = extract_http_routes(read_plane_app, source="read_plane")
    for route in rp_routes:
        if route["path"] == _MESSAGES_ROUTE_PATH:
            route["unsupported_query_params"] = sorted(READ_PLANE_MESSAGES_UNSUPPORTED_QUERY_PARAMS)
        else:
            route["unsupported_query_params"] = []

    return {
        "gateway_mounts": extract_mounts(gateway_app),
        "gateway_routes": gateway_routes,
        "gateway_websocket_routes": extract_websocket_routes(gateway_app),
        "middleware_routes": mw_routes,
        "read_plane_allowed_methods": sorted(READ_PLANE_ALLOWED_METHODS),
        "read_plane_routes": rp_routes,
        "read_plane_unserved_status": READ_PLANE_UNSERVED_STATUS,
        "schema_version": MANIFEST_SCHEMA_VERSION,
    }


def format_manifest_json(manifest: dict[str, Any], *, compact: bool = False) -> str:
    """Serialize *manifest* to deterministic JSON with a trailing newline."""
    if compact:
        return json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_cli.read_plane_manifest",
        description="Export the deterministic :9120/:9121 route and middleware parity manifest as JSON.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write manifest JSON to this path instead of stdout.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    payload = format_manifest_json(build_read_plane_manifest(), compact=args.compact)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
