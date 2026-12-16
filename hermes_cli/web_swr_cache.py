"""Shared auth-first, bounded-memory Stale-While-Revalidate (SWR) cache for `:9120` HTTP routes.

Design invariants:
- **Auth before cache lookup**: Every cached read verifies the caller's request scope
  (:func:`verify_request_scope`) *before* touching the cache. Unauthenticated callers on
  gated routes never hit or warm the cache.
- **Typed per-route representation keys**: Keys bind principal identity, auth representation
  variant (``verified`` / ``unverified`` / ``signed_out``), surface, workspace/profile home,
  route, operation, canonical sorted arguments, representation variant, and data generation.
- **Lock-free hot reads**: Cache lookups read directly from the backing dict without acquiring
  a threading or asyncio lock; writers serialize on a small lock for atomic LRU/byte eviction.
- **``asyncio.shield`` singleflight coalescing**: Concurrent misses/revalidations for the same
  key share one in-flight task, shielded so one client disconnect does not abort siblings.
- **Bounded memory (<25 MB)**: Deterministic LRU eviction keeps retained bytes strictly below
  25 MiB (default 24 MiB). Oversized single values are returned uncached.
- **Incomplete-result guard**: Exceptions, error responses, and values failing ``is_complete``
  are never cached as fresh.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import re
import threading
import time
from typing import Any, Awaitable, Callable, Literal, Optional

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from hermes_cli.dashboard_auth.cookies import read_cache_scope_cookie
from hermes_constants import get_hermes_home_override

AuthVariant = Literal["verified", "unverified", "signed_out"]

# Strictly below the 25 MB memory cap (24 MiB = 25,165,824 bytes < 25 * 1024 * 1024).
DEFAULT_MAX_BYTES = 24 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 1024


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _estimate_bytes(value: Any) -> int:
    """Fast, deterministic upper-bound byte estimate for cached values."""
    if value is None:
        return 64
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value) + 64
    if isinstance(value, str):
        return len(value.encode("utf-8", "surrogateescape")) + 64
    if isinstance(value, Response):
        body = getattr(value, "body", b"") or b""
        return len(body) + 256
    try:
        return len(json.dumps(value, default=str, separators=(",", ":")).encode("utf-8")) + 64
    except Exception:  # health: allow BLE001 -- fallback size estimate for non-JSON values
        return max(256, len(repr(value)))


def canonical_args(**kwargs: Any) -> tuple[tuple[str, Any], ...]:
    """Normalize keyword arguments into a hashable, deterministic sorted tuple."""
    items: list[tuple[str, Any]] = []
    for key in sorted(kwargs):
        val = kwargs[key]
        if isinstance(val, list):
            val = tuple(val)
        elif isinstance(val, set):
            val = tuple(sorted(val))
        elif isinstance(val, dict):
            val = tuple(sorted((str(k), v) for k, v in val.items()))
        items.append((key, val))
    return tuple(items)


@dataclass(frozen=True)
class VerifiedRequestScope:
    """Authenticated principal and representation scope for cache key isolation."""

    principal_id: str
    auth_variant: AuthVariant
    auth_required: bool
    surface: str
    cache_scope_cookie: str = ""


@dataclass(frozen=True)
class SwrRepresentationKey:
    """Typed per-route cache key isolating principals, workspaces, args, and generations."""

    route: str
    operation: str
    scope: VerifiedRequestScope
    workspace: str
    args: tuple[tuple[str, Any], ...] = ()
    variant: str = ""
    data_generation: Any = None

    def identity_key(self) -> tuple[str, str, VerifiedRequestScope, str, tuple[tuple[str, Any], ...], str]:
        """Principal- and workspace-scoped key excluding ``data_generation`` (for bounded
        stale-generation foreground-budget fallback only)."""
        return (self.route, self.operation, self.scope, self.workspace, self.args, self.variant)


@dataclass(frozen=True)
class CacheResult:
    """Optional wrapper returned by builders to supply metadata or opt out of caching."""

    value: Any
    cacheable: bool = True
    byte_size: Optional[int] = None
    etag: Optional[str] = None


class _SwrEntry:
    __slots__ = (
        "byte_size",
        "etag",
        "fresh_until",
        "key",
        "last_accessed",
        "seq",
        "stale_until",
        "value",
    )

    def __init__(
        self,
        key: SwrRepresentationKey,
        value: Any,
        *,
        byte_size: int,
        fresh_until: float,
        stale_until: float,
        now: float,
        seq: int,
        etag: Optional[str] = None,
    ) -> None:
        self.key = key
        self.value = value
        self.byte_size = byte_size
        self.fresh_until = fresh_until
        self.stale_until = stale_until
        self.last_accessed = now
        self.seq = seq
        self.etag = etag


def _session_principal_id(session: Any, request: Request) -> str:
    """Collision-free principal identifier for a verified Session object."""
    provider = str(getattr(session, "provider", "") or "")
    user_id = str(getattr(session, "user_id", "") or "")
    email = str(getattr(session, "email", "") or "")
    subject = str(getattr(session, "subject", "") or "")
    access_token = str(getattr(session, "access_token", "") or "")
    auth_hdr = request.headers.get("authorization", "")
    sess_hdr = request.headers.get("x-hermes-session-token", "")
    token_part = _digest(access_token or auth_hdr or sess_hdr) if (access_token or auth_hdr or sess_hdr) else ""
    parts = f"session:{provider}:{user_id}:{email}:{subject}:{token_part}"
    return f"principal:{_digest(parts)}"


def _request_app(request: Request) -> Any:
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and "app" in scope:
        return scope["app"]
    try:
        return request.app
    except KeyError:
        return None


def _request_surface(request: Request) -> str:
    app = _request_app(request)
    if app is None:
        return "dashboard"
    try:
        from hermes_cli.web_server_surface import surface
        return str(surface(app.state))
    except Exception:  # health: allow BLE001 -- bare test FastAPI apps have no surface policy
        return "dashboard"


def _credential_digest(request: Request) -> str:
    auth_hdr = request.headers.get("authorization", "")
    sess_hdr = request.headers.get("x-hermes-session-token", "")
    cookie_hdr = request.headers.get("cookie", "")
    raw = f"{auth_hdr}\0{sess_hdr}\0{cookie_hdr}"
    return _digest(raw) if raw != "\0\0" else ""


def _safe_cache_scope_cookie(request: Request) -> str:
    try:
        return read_cache_scope_cookie(request) or ""
    except (KeyError, AttributeError):
        return ""


def verify_request_scope(
    request: Optional[Request],
    *,
    allow_unverified: bool = False,
) -> VerifiedRequestScope:
    """Verify request auth synchronously BEFORE any cache lookup and return its typed scope.

    Raises ``HTTPException(401)`` when the app enforces auth and the caller is unauthenticated
    (unless ``allow_unverified=True``, e.g. for public ``/api/status``).
    """
    if request is None:
        return VerifiedRequestScope(
            principal_id="in_process",
            auth_variant="verified",
            auth_required=False,
            surface="in_process",
            cache_scope_cookie="",
        )

    app = _request_app(request)
    app_state = getattr(app, "state", None)
    has_auth_flag = app_state is not None and hasattr(app_state, "auth_required")
    auth_required = bool(getattr(app_state, "auth_required", False)) if app_state is not None else False
    req_surface = _request_surface(request)
    cache_scope_cookie = _safe_cache_scope_cookie(request)

    # 1. Explicit verified session attached by auth middleware (or test harness)
    session = getattr(request.state, "session", None)
    if session is not None:
        return VerifiedRequestScope(
            principal_id=_session_principal_id(session, request),
            auth_variant="verified",
            auth_required=auth_required,
            surface=req_surface,
            cache_scope_cookie=cache_scope_cookie,
        )

    # 2. Native desktop owner / hosted plugin principal
    native_principal = getattr(request.state, "native_http_principal", None)
    if native_principal:
        return VerifiedRequestScope(
            principal_id=f"native:{_digest(str(native_principal))}",
            auth_variant="verified",
            auth_required=auth_required,
            surface=req_surface,
            cache_scope_cookie=cache_scope_cookie,
        )
    if getattr(request.state, "hosted_http_authenticated", None) is True:
        cred = _credential_digest(request)
        return VerifiedRequestScope(
            principal_id=f"hosted:{cred or 'local'}",
            auth_variant="verified",
            auth_required=auth_required,
            surface=req_surface,
            cache_scope_cookie=cache_scope_cookie,
        )
    if getattr(request.state, "token_authenticated", False) is True:
        tp = getattr(request.state, "token_principal", None)
        provider = str(getattr(tp, "provider", "") or "")
        principal = str(getattr(tp, "principal", "") or "")
        scopes = ",".join(sorted(str(s) for s in (getattr(tp, "scopes", ()) or ())))
        cred = _credential_digest(request)
        if (tp is None or (not provider and not principal)) and not cred:
            raise HTTPException(status_code=401, detail="Unauthorized")
        parts = f"token:{provider}:{principal}:{scopes}:{cred}"
        return VerifiedRequestScope(
            principal_id=f"token:{_digest(parts)}",
            auth_variant="verified",
            auth_required=auth_required,
            surface=req_surface,
            cache_scope_cookie=cache_scope_cookie,
        )

    from hermes_cli.dashboard_auth.plugin_activation import has_plugin_activation_token
    try:
        has_pat = has_plugin_activation_token(request)
    except KeyError:
        has_pat = False
    if has_pat:
        return VerifiedRequestScope(
            principal_id=f"plugin:{_credential_digest(request)}",
            auth_variant="verified",
            auth_required=auth_required,
            surface=req_surface,
            cache_scope_cookie=cache_scope_cookie,
        )

    # 3. Gated mode with no verified session
    if auth_required:
        if not allow_unverified:
            raise HTTPException(status_code=401, detail="Unauthorized")
        variant: AuthVariant = "signed_out" if req_surface == "webapp" else "unverified"
        return VerifiedRequestScope(
            principal_id=variant,
            auth_variant=variant,
            auth_required=True,
            surface=req_surface,
            cache_scope_cookie="",
        )

    # 4. Loopback mode (web_server.app or web_server_read_plane with auth_required=False) vs bare router test app
    if app is not None:
        from hermes_cli.read_plane_mode import is_read_plane_only

        if is_read_plane_only() or getattr(app_state, "read_plane_only", False) is True:
            from hermes_cli.web_server_read_plane import _has_valid_read_plane_session_token
            has_loopback_token = _has_valid_read_plane_session_token(request)
        else:
            from hermes_cli import web_server
            has_loopback_token = web_server._has_valid_session_token(request)
        if has_loopback_token:
            cred = _credential_digest(request)
            return VerifiedRequestScope(
                principal_id=f"loopback:{cred or 'token'}",
                auth_variant="verified",
                auth_required=False,
                surface=req_surface,
                cache_scope_cookie=cache_scope_cookie,
            )

    if has_auth_flag:
        if not allow_unverified:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return VerifiedRequestScope(
            principal_id="unverified",
            auth_variant="unverified",
            auth_required=False,
            surface=req_surface,
            cache_scope_cookie="",
        )

    # Bare FastAPI() router test without web_server auth middleware: still isolate distinct
    # credentials/cookies so two test principals never share cache entries.
    cred = _credential_digest(request)
    return VerifiedRequestScope(
        principal_id=f"test:{cred}" if cred else "test:anon",
        auth_variant="verified",
        auth_required=False,
        surface=req_surface,
        cache_scope_cookie=cache_scope_cookie,
    )


async def verify_request_scope_async(
    request: Optional[Request],
    *,
    allow_unverified: bool = False,
) -> VerifiedRequestScope:
    """Async variant that also runs ``peek_session`` on public gated routes (e.g. ``/api/status``)."""
    if (
        request is not None
        and allow_unverified
        and getattr(request.app.state, "auth_required", False)
        and getattr(request.state, "session", None) is None
    ):
        from hermes_cli.dashboard_auth.middleware import peek_session
        request.state.session = await run_in_threadpool(peek_session, request)
    return verify_request_scope(request, allow_unverified=allow_unverified)


def workspace_scope_id(profile: Optional[str] = None, resolved_home: Optional[str] = None) -> str:
    """Stable workspace identifier incorporating active HERMES_HOME override and profile."""
    override = get_hermes_home_override()
    norm_profile = (profile or "").strip().lower()
    return f"{override or ''}|{norm_profile}|{resolved_home or ''}"


# ── RFC 9110 ETag / If-None-Match helpers ────────────────────────────────────

_ETAG_TOKEN_RE = re.compile(r'\s*(?:(\*)|((?:W/)?"(?:[^"\\]|\\.)*"))\s*(?:,|$)')


def format_etag(digest: str, *, weak: bool = False, encoding: str = "") -> str:
    """Format an RFC 9110 entity-tag, optionally scoped to a Content-Encoding variant."""
    suffix = f"--{encoding}" if encoding else ""
    quoted = f'"{digest}{suffix}"'
    return f"W/{quoted}" if weak else quoted


def _parse_if_none_match(header: str) -> Optional[list[tuple[bool, str]]]:
    """Parse an RFC 9110 ``If-None-Match`` header into ``[(is_weak, opaque_tag)]`` or ``None`` if empty."""
    raw = (header or "").strip()
    if not raw:
        return None
    tags: list[tuple[bool, str]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        match = _ETAG_TOKEN_RE.match(raw, pos)
        if not match:
            # Tolerate trailing/extra commas or malformed tokens by advancing past next comma
            comma = raw.find(",", pos)
            if comma == -1:
                break
            pos = comma + 1
            continue
        star, etag = match.group(1), match.group(2)
        if star:
            tags.append((False, "*"))
        elif etag:
            if etag.startswith("W/"):
                tags.append((True, etag[2:]))
            else:
                tags.append((False, etag))
        pos = match.end()
    return tags or None


def etag_matches_if_none_match(
    current_etag: str,
    if_none_match: str,
    *,
    weak_comparison: bool = True,
) -> bool:
    """RFC 9110 §13.1.2 ``If-None-Match`` evaluation (weak comparison by default for GET/HEAD).

    Handles ``*``, single strong/weak ETags, comma-separated ETag lists (including quoted commas),
    and compression-variant ETags.
    """
    if not current_etag or not if_none_match:
        return False
    parsed = _parse_if_none_match(if_none_match)
    if not parsed:
        return False
    cur = current_etag.strip()
    cur_weak = cur.startswith("W/")
    cur_opaque = cur[2:] if cur_weak else cur
    for tag_weak, tag_opaque in parsed:
        if tag_opaque == "*":
            return True
        if weak_comparison:
            if tag_opaque == cur_opaque:
                return True
        else:
            if not tag_weak and not cur_weak and tag_opaque == cur_opaque:
                return True
    return False


# ── Shared Bounded SWR Cache ─────────────────────────────────────────────────


class WebSwrCache:
    """Lock-free read, ``asyncio.shield`` singleflight, bounded (<25 MB) LRU SWR cache."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        if max_bytes <= 0 or max_bytes >= 25 * 1024 * 1024:
            raise ValueError("max_bytes must be > 0 and strictly < 25 MiB")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._entries: dict[SwrRepresentationKey, _SwrEntry] = {}
        self._latest_by_identity: dict[tuple[Any, ...], _SwrEntry] = {}
        self._write_lock = threading.Lock()
        self._total_bytes = 0
        self._seq = 0

        # Per-event-loop singleflight task map: key -> asyncio.Task
        self._inflight: dict[tuple[int, SwrRepresentationKey], asyncio.Task] = {}

        # Mutation epochs per route (and optional workspace)
        self._epoch_lock = threading.Lock()
        self._route_epochs: dict[str, int] = {}
        self._workspace_epochs: dict[tuple[str, str], int] = {}

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    def route_epoch(self, route: str, workspace: Optional[str] = None) -> tuple[int, int]:
        """Return ``(global_route_epoch, workspace_epoch)`` for inclusion in ``data_generation``."""
        with self._epoch_lock:
            g = self._route_epochs.get(route, 0)
            w = self._workspace_epochs.get((route, workspace), 0) if workspace is not None else 0
            return (g, w)

    def bump_epoch(self, route: str, workspace: Optional[str] = None) -> None:
        """Invalidate cached entries for *route* (optionally scoped to *workspace*)."""
        with self._epoch_lock:
            if workspace is None:
                self._route_epochs[route] = self._route_epochs.get(route, 0) + 1
            else:
                k = (route, workspace)
                self._workspace_epochs[k] = self._workspace_epochs.get(k, 0) + 1
        with self._write_lock:
            to_remove = [
                k for k in self._entries
                if k.route == route and (workspace is None or k.workspace == workspace)
            ]
            for k in to_remove:
                removed = self._entries.pop(k, None)
                if removed is not None:
                    self._total_bytes -= removed.byte_size
                    ident = k.identity_key()
                    if self._latest_by_identity.get(ident) is removed:
                        self._latest_by_identity.pop(ident, None)

    def clear(self) -> None:
        """Clear all entries and reset epochs (primarily for tests)."""
        with self._write_lock:
            self._entries.clear()
            self._latest_by_identity.clear()
            self._total_bytes = 0
            self._seq = 0
        with self._epoch_lock:
            self._route_epochs.clear()
            self._workspace_epochs.clear()

    def peek(self, key: SwrRepresentationKey) -> Optional[_SwrEntry]:
        """Lock-free dict lookup."""
        return self._entries.get(key)

    def _put(
        self,
        key: SwrRepresentationKey,
        value: Any,
        *,
        byte_size: int,
        fresh_ttl_s: float,
        stale_ttl_s: float,
        etag: Optional[str] = None,
    ) -> Optional[_SwrEntry]:
        if byte_size > self._max_bytes:
            return None
        now = time.monotonic()
        with self._write_lock:
            self._seq += 1
            entry = _SwrEntry(
                key,
                value,
                byte_size=byte_size,
                fresh_until=now + max(0.0, fresh_ttl_s),
                stale_until=now + max(fresh_ttl_s, stale_ttl_s),
                now=now,
                seq=self._seq,
                etag=etag,
            )
            previous = self._entries.get(key)
            if previous is not None:
                self._total_bytes -= previous.byte_size
            self._entries[key] = entry
            self._latest_by_identity[key.identity_key()] = entry
            self._total_bytes += byte_size
            self._evict_locked()
            return entry

    def _evict_locked(self) -> None:
        """Deterministic LRU/byte eviction keeping total_bytes <= max_bytes."""
        if self._total_bytes <= self._max_bytes and len(self._entries) <= self._max_entries:
            return
        ordered = sorted(
            self._entries.values(),
            key=lambda e: (e.last_accessed, e.seq),
        )
        for victim in ordered:
            if self._total_bytes <= self._max_bytes and len(self._entries) <= self._max_entries:
                break
            removed = self._entries.pop(victim.key, None)
            if removed is not None:
                self._total_bytes -= removed.byte_size
                ident = victim.key.identity_key()
                if self._latest_by_identity.get(ident) is removed:
                    self._latest_by_identity.pop(ident, None)

    def _extract_result(
        self,
        raw: Any,
        is_complete: Optional[Callable[[Any], bool]],
    ) -> tuple[Any, bool, int, Optional[str]]:
        if isinstance(raw, CacheResult):
            value = raw.value
            cacheable = raw.cacheable
            etag = raw.etag
            byte_size = raw.byte_size if raw.byte_size is not None else _estimate_bytes(value)
        else:
            value = raw
            cacheable = True
            etag = None
            byte_size = _estimate_bytes(value)
        if cacheable and isinstance(value, Response) and value.status_code >= 400:
            cacheable = False
        if cacheable and is_complete is not None and not is_complete(value):
            cacheable = False
        return value, cacheable, byte_size, etag

    def _start_or_join_flight(
        self,
        key: SwrRepresentationKey,
        builder: Callable[[], Awaitable[Any]],
        *,
        fresh_ttl_s: float,
        stale_ttl_s: float,
        is_complete: Optional[Callable[[Any], bool]] = None,
    ) -> asyncio.Task:
        loop = asyncio.get_running_loop()
        flight_key = (id(loop), key)
        existing = self._inflight.get(flight_key)
        if existing is not None and not existing.done():
            return existing

        async def _run() -> Any:
            try:
                raw = await builder()
                value, cacheable, byte_size, etag = self._extract_result(raw, is_complete)
                if cacheable:
                    self._put(
                        key,
                        value,
                        byte_size=byte_size,
                        fresh_ttl_s=fresh_ttl_s,
                        stale_ttl_s=stale_ttl_s,
                        etag=etag,
                    )
                return value
            finally:
                if self._inflight.get(flight_key) is task:
                    self._inflight.pop(flight_key, None)

        task = loop.create_task(_run())
        self._inflight[flight_key] = task
        return task

    async def get_or_fetch(
        self,
        key: SwrRepresentationKey,
        builder: Callable[[], Awaitable[Any]],
        *,
        fresh_ttl_s: float,
        stale_ttl_s: float = 0.0,
        bypass_cache: bool = False,
        is_complete: Optional[Callable[[Any], bool]] = None,
        foreground_budget_s: Optional[float] = None,
    ) -> Any:
        """Fetch a representation via lock-free lookup + ``asyncio.shield`` singleflight SWR.

        - If ``bypass_cache=True``: skips reading cached entries, runs ``builder`` fresh, and
          stores the result if complete.
        - If a fresh hit exists: returns immediately with zero lock contention.
        - If a stale hit exists: returns stale immediately and triggers a background singleflight
          revalidation.
        - On miss: runs/joins a shielded singleflight task. If ``foreground_budget_s`` is set and
          exceeded while an older stale entry exists, returns the stale value while the shielded
          task completes in the background.
        """
        now = time.monotonic()
        entry = None if bypass_cache else self._entries.get(key)

        if entry is not None:
            entry.last_accessed = now
            if now <= entry.fresh_until:
                return entry.value
            if now <= entry.stale_until:
                # Background revalidation; ignore background errors so they never leak unhandled.
                bg_task = self._start_or_join_flight(
                    key,
                    builder,
                    fresh_ttl_s=fresh_ttl_s,
                    stale_ttl_s=stale_ttl_s,
                    is_complete=is_complete,
                )
                bg_task.add_done_callback(_swallow_background_error)
                return entry.value

        task = self._start_or_join_flight(
            key,
            builder,
            fresh_ttl_s=fresh_ttl_s,
            stale_ttl_s=stale_ttl_s,
            is_complete=is_complete,
        )
        if foreground_budget_s is not None and not bypass_cache:
            # Principal-scoped stale-generation fallback: only matches the exact same
            # VerifiedRequestScope + workspace + args + variant (never cross-principal!).
            fallback = entry if entry is not None else self._latest_by_identity.get(key.identity_key())
            if fallback is not None:
                try:
                    return await asyncio.wait_for(asyncio.shield(task), timeout=foreground_budget_s)
                except TimeoutError:
                    task.add_done_callback(_swallow_background_error)
                    return fallback.value
        return await asyncio.shield(task)

    def get_sync_or_build(
        self,
        key: SwrRepresentationKey,
        builder: Callable[[], Any],
        *,
        fresh_ttl_s: float,
        stale_ttl_s: float = 0.0,
        bypass_cache: bool = False,
        is_complete: Optional[Callable[[Any], bool]] = None,
    ) -> Any:
        """Synchronous helper for sync FastAPI routes (lock-free read, write-locked store)."""
        now = time.monotonic()
        if not bypass_cache:
            entry = self._entries.get(key)
            if entry is not None and now <= entry.fresh_until:
                entry.last_accessed = now
                return entry.value
        raw = builder()
        value, cacheable, byte_size, etag = self._extract_result(raw, is_complete)
        if cacheable:
            self._put(
                key,
                value,
                byte_size=byte_size,
                fresh_ttl_s=fresh_ttl_s,
                stale_ttl_s=stale_ttl_s,
                etag=etag,
            )
        return value


def _swallow_background_error(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        exc = task.exception()
        if exc is not None:
            import logging
            logging.getLogger(__name__).debug("Background SWR revalidation failed: %s", exc)
    except Exception:  # health: allow BLE001 -- background SWR revalidation must not emit unretrieved exception warnings
        import logging
        logging.getLogger(__name__).debug("Background SWR revalidation check failed", exc_info=True)


# Process-wide shared SWR cache instance (<25 MB total across all `:9120` hot routes).
WEB_SWR_CACHE = WebSwrCache(max_bytes=DEFAULT_MAX_BYTES, max_entries=DEFAULT_MAX_ENTRIES)
