"""Process-owned APNs worker; reusable by authenticated Team and Chats adapters."""

import atexit
import hashlib
import logging
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

from . import mobile_inbox_invalidation
from .mobile_push_audit import audit_send
from .mobile_push_payloads import Scope
from .mobile_push_provider import APNsProvider
from .mobile_push_store import REMOTE_START_SCOPES, PushStore

logger = logging.getLogger(__name__)

_PROVIDER_STATUS_MAP = {
    "accepted": "success",
    "retry": "transient_failure",
    "invalid": "invalid_token",
}


def _alert_delivery_audit_fields(job, outcome, *, reason=""):
    """Content-free per-alert delivery summary: scope hash, valid reply row, flag, provider status."""
    payload = job.get("payload") if isinstance(job, dict) else None
    aps = payload.get("aps") if isinstance(payload, dict) else None
    dest = payload.get("hermex.destination") if isinstance(payload, dict) else None
    scope_hash = hashlib.sha256(str(job.get("scope") or "").encode("utf-8")).hexdigest()[:16]
    raw_reply_row = dest.get("reply_row_id") if isinstance(dest, dict) else None
    reply_row_id = raw_reply_row if type(raw_reply_row) is int and 1 <= raw_reply_row <= 2**63 - 1 else None
    content_available = bool(isinstance(aps, dict) and aps.get("content-available") == 1)
    if outcome == "failed":
        provider_status = "local_failure" if reason == "invalid_channel" else "rejected"
    else:
        provider_status = _PROVIDER_STATUS_MAP.get(outcome, "exception")
    return scope_hash, reply_row_id, content_available, provider_status


def _log_alert_delivery(job, outcome, *, reason=""):
    if not isinstance(job, dict) or job.get("kind") != "alert":
        return
    scope_hash, reply_row_id, content_available, provider_status = _alert_delivery_audit_fields(
        job, outcome, reason=reason,
    )
    logger.info(
        "mobile_push_alert scope=%s reply_row_id=%s content_available=%s provider_status=%s",
        scope_hash,
        reply_row_id if reply_row_id is not None else "none",
        "true" if content_available else "false",
        provider_status,
    )


_MAX_UNIX_SOCKET_PATH = 100  # POSIX sun_path limit (104 macOS/BSD, 108 Linux) minus margin


def wake_socket_path(home) -> Path:
    """Unix datagram socket used to wake an external standalone mobile-push daemon.

    Uses ``<home>/mobile-push/wake.sock`` whenever it fits in POSIX ``sun_path``; falls back
    deterministically to a short user-scoped runtime path when ``home`` is deeply nested.
    """
    resolved = Path(home).expanduser().resolve()
    direct = resolved / "mobile-push" / "wake.sock"
    if len(str(direct).encode("utf-8")) <= _MAX_UNIX_SOCKET_PATH:
        return direct
    import tempfile

    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    uid = os.getuid() if hasattr(os, "getuid") else 0  # windows-footgun: ok -- POSIX-only AF_UNIX path
    rel = Path(f"hermes-mp-{uid}-{digest}") / "wake.sock"
    candidates = []
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg and os.path.isabs(xdg):
        candidates.append(Path(xdg) / rel)
    candidates.append(Path(tempfile.gettempdir()) / rel)
    if os.name != "nt":
        candidates.append(Path("/tmp") / rel)  # no-tmp: ok -- AF_UNIX 104-byte path limit needs short /tmp fallback
    return next((c for c in candidates if len(str(c).encode("utf-8")) <= _MAX_UNIX_SOCKET_PATH), direct)


def _ping_external_wake(sock_path: Path | None) -> None:
    """Best-effort non-blocking 1-byte Unix datagram wake ping to the standalone daemon."""
    if sock_path is None or not hasattr(socket, "AF_UNIX"):
        return
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.sendto(b"\x01", str(sock_path))
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class PushService:
    def __init__(
        self, path, sender, *, clock=time.time, environments=("production",), external_wake_socket=None,
        remote_start_scope="continuations",
    ):
        self.store = PushStore(path, clock, remote_start_scope=remote_start_scope)
        self.sender = sender
        self.environments = tuple(environments)
        self.remote_start_scope = self.store.remote_start_scope
        self._external_wake_socket = Path(external_wake_socket) if external_wake_socket is not None else None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._drain_lock = threading.Lock()
        self._thread = None
        self._closed = False
        # Set by the owning gateway: () -> (held run ids, running run ids). Without it this
        # process's own runs are never treated as orphans.
        self.live_runs = None
        self.reconcile_runs = None
        self._clock = clock
        self._reconciled_at = 0.0
        self._maintained_at = None
        self._maintain_dirty = True

    def _notify_wake(self) -> None:
        self._wake.set()
        if self._external_wake_socket is not None:
            _ping_external_wake(self._external_wake_socket)

    def register(self, principal, scope, **params):
        if params.get("environment") not in self.environments:
            raise ValueError("delivery environment unavailable")
        receipt = self.store.register(principal, scope, **params)
        self._maintain_dirty = True
        self._notify_wake()
        return receipt

    def unregister(self, principal, **params):
        return self.store.unregister(principal, **params)

    def refresh(self, principal, **params):
        if params.get("environment") not in self.environments:
            raise ValueError("delivery environment unavailable")
        receipt = self.store.refresh(principal, **params)
        self._maintain_dirty = True
        self._notify_wake()
        return receipt

    def start_run(self, scope, run_id=None, event_id=None, **options):
        run = self.store.start_run(scope, run_id, event_id, **options)
        self._maintain_dirty = True
        self._notify_wake()
        return run

    def set_policy(self, principal, **params):
        if params.get("policy") == "all" and params.get("environment") not in self.environments:
            raise ValueError("delivery environment unavailable")
        return self.store.set_policy(principal, **params)

    def register_start_token(self, principal, **params):
        if params.get("environment") not in self.environments:
            raise ValueError("delivery environment unavailable")
        return self.store.register_start_token(principal, **params)

    def _live_run_snapshot(self, *, reconcile=False):
        observer = self.reconcile_runs if reconcile and self.reconcile_runs is not None else self.live_runs
        try:
            return observer() if observer is not None else (None, None)
        except Exception as error:  # health: allow BLE001 -- runtime observers must not block delivery or log private exception details
            logger.warning("mobile push runtime snapshot unavailable (%s)", type(error).__name__)
            return None, None

    def reconcile(self, force=False):
        """Bounded orphan sweep, at most once a minute from the delivery loop."""
        now = self._clock()
        if not force and now - self._reconciled_at < 60:
            return 0
        self._reconciled_at = now
        try:
            held, running = self._live_run_snapshot(reconcile=True)
            closed = self.store.reconcile_orphans(held, running)
        except Exception as error:
            # The sweep is hygiene: it must never hold up deliveries in this pass.
            logger.warning("mobile push run sweep unavailable (%s)", type(error).__name__)
            return 0
        if closed:
            self._notify_wake()
        return closed

    def current_run(self, scope):
        run = self.store.current_run(scope)
        return {key: run[key] for key in ("run_id", "status", "started_at", "updated_at")} if run else None

    def record(self, scope, run_id, event_id, status, *, preview=None, category=None,
               attention_alerts=None, resolved_requests=None):
        result = self.store.record(
            scope, run_id, event_id, status, preview=preview, category=category,
            attention_alerts=attention_alerts, resolved_requests=resolved_requests,
        )
        self._maintain_dirty = True
        self._notify_wake()
        return result

    def resolve_attention(self, scope, run_id, request_id, **options):
        count = self.store.resolve_attention(scope, run_id, request_id, **options)
        self._maintain_dirty = True
        self._notify_wake()
        return count

    _MAINTAIN_INTERVAL_S = 30.0

    def drain_once(self):
        if self.sender is None:
            return 0
        with self._drain_lock:
            now = self._clock()
            activity_active = getattr(self.store, "_activity_cleanup_active", True) is not False
            maintain_due = (
                self._maintain_dirty
                or activity_active
                or self._maintained_at is None
                or not (0 <= now - self._maintained_at < self._MAINTAIN_INTERVAL_S)
            )
            if maintain_due:
                self._maintain_dirty = False
                try:
                    live = self._live_run_snapshot()
                    self.store.maintain(running=live[1] or ())
                except Exception:
                    self._maintain_dirty = True
                    raise
                self._maintained_at = now
            self.reconcile()
            mobile_inbox_invalidation.process(self.store)  # Inbox-changed silent hints (KTD9)
            count = 0
            for _ in range(20):
                if self._stop.is_set():
                    break
                job = self.store.claim()
                if job is None:
                    break
                sent_at = self._clock()
                try:
                    result = self.sender.send(job)
                except Exception:
                    audit_send(self.store.path, job, "exception", sent_at)
                    _log_alert_delivery(job, "exception")
                    raise
                audit_send(self.store.path, job, result.outcome, sent_at, reason=result.reason)
                _log_alert_delivery(job, result.outcome, reason=result.reason)
                self.store.finish(job, result)
                self._maintain_dirty = True
                count += 1
            return count

    def _maintain_once(self) -> bool:
        """Maintenance-only pass for external-service mode (no APNs delivery, no ``store.claim()``)."""
        with self._drain_lock:
            now = self._clock()
            produced = False
            activity_active = getattr(self.store, "_activity_cleanup_active", True) is not False
            maintain_due = (
                self._maintain_dirty
                or activity_active
                or self._maintained_at is None
                or not (0 <= now - self._maintained_at < self._MAINTAIN_INTERVAL_S)
            )
            if maintain_due:
                self._maintain_dirty = False
                try:
                    live = self._live_run_snapshot()
                    produced = bool(self.store.maintain(running=live[1] or ()))
                except Exception:
                    self._maintain_dirty = True
                    raise
                self._maintained_at = now
            closed = self.reconcile()
            if produced and not closed:
                _ping_external_wake(self._external_wake_socket)
            return produced or bool(closed)

    def start(self):
        if _background_services_disabled():
            return
        if self._thread is not None:
            return
        if self.sender is None:
            from agent.memory_provider import spawn_context_thread
            self._thread = spawn_context_thread(
                self._run_maintenance_only, name="mobile-push-maintenance", daemon=True
            )
            self._thread.start()
            return
        self._thread = threading.Thread(target=self._run, name="mobile-push-outbox", daemon=True)
        self._thread.start()

    def _run_maintenance_only(self):
        while not self._stop.is_set():
            try:
                self._maintain_once()
            except Exception as error:  # health: allow BLE001 -- maintenance loop boundary must not kill daemon or log token URLs
                logger.warning("mobile push maintenance unavailable (%s)", type(error).__name__)
            self._stop.wait(self._MAINTAIN_INTERVAL_S)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.drain_once()
            except Exception as error:
                # SQLite/HTTP failures must not kill canonical agent work or expose a token
                # through an exception URL. A leased job becomes available after 30 seconds.
                logger.warning("mobile push delivery unavailable (%s)", type(error).__name__)
            self._wake.wait(2)
            self._wake.clear()

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=12)
            if self._thread.is_alive():
                return  # the process exits; do not close SQLite beneath an in-flight worker
        with self._drain_lock:
            if self._closed:
                return
            if self.sender is not None:
                self.sender.close()
            self.store.close()
            self._closed = True


_services = {}
_services_lock = threading.Lock()


def _background_services_disabled() -> bool:
    return os.environ.get("HERMES_DASHBOARD_NO_BACKGROUND_SERVICES", "").strip().lower() in {"1", "true", "yes", "on"}  # health: allow HX002 -- per-unit systemd flag (:9119 shares config.yaml with gateway :9120)


def _external_mobile_push_service_enabled() -> bool:
    return (
        os.environ.get("HERMES_MOBILE_PUSH_EXTERNAL_SERVICE", "").strip().lower() in {"1", "true", "yes", "on"}  # health: allow HX002 -- per-unit systemd opt-in for standalone hermes-mobile-push service
    )


def service_for_home(home):
    """Configuration is loaded once per process; restart after changing its normal config."""
    if _background_services_disabled():
        return None
    from hermes_cli.config import read_user_config_raw

    home = Path(home).resolve()
    with _services_lock:
        if home in _services:
            return _services[home]
        service = None
        provider = None
        try:
            config = read_user_config_raw(home / "config.yaml").get("mobile_push", {})
            if not isinstance(config, dict):
                raise ValueError("invalid mobile push configuration")
            if config.get("enabled") is True:
                environments = config.get("environments", ["production"])
                if (not isinstance(environments, list) or not environments
                        or any(v not in {"production", "sandbox"} for v in environments)):
                    raise ValueError("invalid environments")
                remote_start_scope = config.get("remote_start_scope", "continuations")
                if not isinstance(remote_start_scope, str) or remote_start_scope not in REMOTE_START_SCOPES:
                    raise ValueError("invalid remote_start_scope")
                if _external_mobile_push_service_enabled():
                    service = PushService(
                        home / "mobile-push" / "outbox.sqlite3",
                        sender=None,
                        environments=environments,
                        external_wake_socket=wake_socket_path(home),
                        remote_start_scope=remote_start_scope,
                    )
                    service.start()
                    atexit.register(service.close)
                else:
                    provider = APNsProvider(config)
                    service = PushService(
                        home / "mobile-push" / "outbox.sqlite3",
                        provider,
                        environments=environments,
                        remote_start_scope=remote_start_scope,
                    )
                    service.start()
                    atexit.register(service.close)
        except (OSError, ValueError, KeyError, ImportError, TypeError, sqlite3.Error) as error:
            if provider is not None:
                provider.close()
            logger.warning("mobile push configuration unavailable (%s)", type(error).__name__)
        _services[home] = service
        return service


def _offline_store(home, action):
    """Run an opt-out against the stored outbox when delivery is disabled or unconfigured."""
    path = Path(home) / "mobile-push" / "outbox.sqlite3"
    if not path.is_file():
        return 0
    store = PushStore(path, time.time)
    try:
        return action(store)
    finally:
        store.close()


def unregister_start_token_for_home(home, principal, **params):
    service = service_for_home(home)
    if service:
        return service.store.unregister_start_token(principal, **params)
    return _offline_store(home, lambda store: store.unregister_start_token(principal, **params))


def unregister_for_home(home, principal, **params):
    """Opt-out remains effective if delivery is disabled or its credential is missing."""
    service = service_for_home(home)
    if service:
        return service.unregister(principal, **params)
    return _offline_store(home, lambda store: store.unregister(principal, **params))
