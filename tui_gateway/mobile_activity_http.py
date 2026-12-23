"""Authenticated HTTPS Live Activity update-token return/registration endpoint.

Allows iOS background URLSession / beginBackgroundTask wakes (e.g. immediately after an
APNs push-to-start wakes the app) to register or rotate a per-activity APNs update token
with a single HTTPS POST using the device's existing authenticated credential, without
opening a full WebSocket RPC handshake. Supports both Ava's Home chat (``native``) and
ordinary chats (``native_session``), while cleanly rejecting ``pushToStartToken`` misuse.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

ACTIVITY_TOKEN_PATH = "/api/mobile/activity/token"
_MAX_BODY_BYTES = 16 * 1024
_ALLOWED_KEYS = frozenset({
    "installation_id",
    "connection_id",
    "environment",
    "profile",
    "stored_session_id",
    "canonical_root_id",
    "surface",
    "activity_id",
    "run_id",
    "activity_token",
    "token_kind",
})

logger = logging.getLogger(__name__)
router = APIRouter()


def _authenticated_identity(request: Request) -> dict | None:
    """Derive the exact server-minted ``{user_id, provider, issuer?}`` identity from ``request.state.session``."""
    from gateway.session_identity import is_authenticated_identity

    session = getattr(request.state, "session", None)
    if session is None:
        return None
    identity = {
        "user_id": getattr(session, "user_id", None),
        "provider": getattr(session, "provider", None),
    }
    issuer = getattr(session, "issuer", None)
    if issuer:
        identity["issuer"] = issuer
    return identity if is_authenticated_identity(identity) else None


def _require_string(body: dict, key: str, *, max_len: int = 256) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > max_len:
        raise ValueError(f"invalid {key}")
    if any(ord(c) < 32 for c in value):
        raise ValueError(f"invalid {key}")
    return value


def _resolve_activity_scope(body: dict):
    """Resolve BOTH Ava Home (``native``) and ordinary chats (``native_session``) without a live WS."""
    from hermes_cli.profiles import get_profile_dir, profile_exists, validate_profile_name
    from tui_gateway.mobile_push_payloads import Scope
    from tui_gateway.mobile_session_scope import resolve_destination
    from tui_gateway import server

    profile = _require_string(body, "profile", max_len=64)
    validate_profile_name(profile)
    home = Path(get_profile_dir(profile))
    if not profile_exists(profile) or not home.is_dir():
        raise FileNotFoundError("profile unavailable")

    requested_surface = body.get("surface")
    if requested_surface is not None and requested_surface not in {"native", "native_session"}:
        raise ValueError("invalid surface")

    canonical_root_id = body.get("canonical_root_id")
    stored_session_id = body.get("stored_session_id")
    if canonical_root_id is not None and stored_session_id is not None:
        raise ValueError("specify canonical_root_id or stored_session_id, not both")

    if canonical_root_id is not None:
        root_id = _require_string(body, "canonical_root_id")
        if requested_surface == "native_session":
            raise ValueError("surface mismatch")
        with server._mobile_read_db(home) as db:
            root, tip, _chain = server._mobile_canonical_identity(db, root_id)
        return Scope("native", profile, root["id"]), tip["id"]

    if stored_session_id is not None:
        stored = _require_string(body, "stored_session_id")
        destination, tip, _title = resolve_destination(profile, home, stored, allow_canonical=True)
        if requested_surface is not None and destination.surface != requested_surface:
            raise ValueError("surface mismatch")
        return destination, tip

    raise ValueError("stored_session_id or canonical_root_id required")


def _register_activity_token_sync(body: dict, identity: dict, *, service=None):
    from gateway.session_identity import authenticated_principal_digest
    from tui_gateway import server
    from tui_gateway.mobile_push_adoption import adopt_mobile_identity

    if not isinstance(body, dict) or set(body) - _ALLOWED_KEYS:
        raise ValueError("invalid activity token request")
    token_kind = body.get("token_kind")
    if token_kind is not None and token_kind != "activity_update":
        raise ValueError("activity update token required")

    target_service = service if service is not None else server._mobile_push_service()
    if target_service is None:
        return None

    principal = authenticated_principal_digest(identity)
    installation_id = _require_string(body, "installation_id", max_len=128)
    connection_id = _require_string(body, "connection_id", max_len=128)
    activity_id = _require_string(body, "activity_id", max_len=128)
    run_id = _require_string(body, "run_id", max_len=256)
    activity_token = _require_string(body, "activity_token", max_len=512)
    environment = _require_string(body, "environment", max_len=32)

    adopt_mobile_identity(server._hermes_home, target_service, identity, principal, installation_id)
    destination, tip = _resolve_activity_scope(body)

    receipt = target_service.register(
        principal,
        destination,
        installation_id=installation_id,
        connection_id=connection_id,
        token=activity_token,
        environment=environment,
        kind="activity",
        activity_id=activity_id,
        run_id=run_id,
    )
    return {
        **receipt,
        "destination": {
            "surface": destination.surface,
            "profile": destination.profile,
            "session_id": destination.session_id,
        },
        "resolved_session_id": tip,
        "notification_run": server._mobile_push_run_snapshot(target_service, destination),
        "token_kind": "activity_update",
    }


async def activity_token_response(request: Request, *, service=None):
    """Handle ``POST /api/mobile/activity/token`` with strict auth, bounded body, and zero secret logging."""
    headers = {"Cache-Control": "no-store"}
    identity = _authenticated_identity(request)
    if identity is None:
        return JSONResponse({"detail": "Authenticated mobile identity required"}, status_code=401, headers=headers)
    # Cookie-authenticated writes must retain same-origin boundary (Bearer tokens bypass CSRF).
    if not request.headers.get("authorization", "").lower().startswith("bearer "):
        origin = request.headers.get("origin")
        if origin is not None and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Same-origin request required"}, status_code=403, headers=headers)

    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > _MAX_BODY_BYTES:
            return JSONResponse({"detail": "Activity token request too large"}, status_code=413, headers=headers)
    try:
        body = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        return JSONResponse({"detail": "Invalid JSON body"}, status_code=400, headers=headers)
    if not isinstance(body, dict):
        return JSONResponse({"detail": "Invalid JSON body"}, status_code=400, headers=headers)

    try:
        result = await run_in_threadpool(_register_activity_token_sync, body, identity, service=service)
    except (ValueError, FileNotFoundError, TypeError) as exc:
        logger.warning("mobile_activity_token_http_refused reason=%s", type(exc).__name__)
        return JSONResponse({"detail": "Invalid activity token registration"}, status_code=400, headers=headers)
    except (sqlite3.Error, RuntimeError, OSError) as exc:
        logger.warning("mobile_activity_token_http_unavailable reason=%s", type(exc).__name__)
        return JSONResponse({"detail": "Mobile notifications temporarily unavailable"}, status_code=503, headers=headers)

    if result is None:
        return JSONResponse({"detail": "Mobile notifications are not configured"}, status_code=503, headers=headers)
    return JSONResponse(result, status_code=200, headers=headers)


@router.post(ACTIVITY_TOKEN_PATH)
async def register_activity_token_http(request: Request):
    return await activity_token_response(request)
