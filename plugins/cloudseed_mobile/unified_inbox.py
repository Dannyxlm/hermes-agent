"""Typed Unified Inbox store, watchdog state/liveness, draft approval hold, and cron inbox bridge.

Zero parallel shadow stores for Hermes sessions: v0.23.6 ``cron_inbox`` sessions are projected
strictly read-only from the owning profile's ``state.db`` (``PRAGMA query_only=ON``), while
native unified-inbox items (Saige draft approvals, watchdog fix items, heartbeat/teammate cards)
and lightweight triage overlays live in the root-scoped plugin SQLite store partitioned by profile.
"""
from __future__ import annotations

import concurrent.futures
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from cron.inbox import INBOX_MARKER
from hermes_constants import get_default_hermes_root, get_hermes_home
from sqlite_support import read_only_db_uri
from plugins.cloudseed_mobile.scope import profile_id, state_dir
from plugins.cloudseed_mobile.unified_inbox_push import (
    DEDUP_LEDGER_SCHEMA,
    UnifiedInboxPushEmitter,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
SCHEMA_VERSION = 1
# ``dismiss_reason``: /dismiss stores ``reason`` on the approval. Clients offer Discarded only when they see it.
FEATURE_VERSIONS = {"unified_inbox": 1, "dismiss_reason": 1}

VALID_KINDS = frozenset({"approve", "fix", "scheduled", "reply"})
VALID_SOURCES = frozenset({"saige", "watchdog", "cron", "heartbeat", "teammate"})
VALID_TIERS = frozenset({"time_sensitive", "active", "passive", "silent"})
VALID_APPROVAL_STATES = frozenset({"pending", "holding", "approved", "sent", "undone", "dismissed"})
VALID_WATCHDOG_STATUSES = frozenset({"degraded", "resolved"})
VALID_DISMISS_REASONS = frozenset({"discarded"})

DEFAULT_HOLD_SECONDS = 5.0
MAX_HOLD_SECONDS = 300.0
DEFAULT_MAX_SILENCE_SECONDS = 7200.0
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
MAX_REPLY_TEXT_LEN = 4000
WATCHDOG_COLLECTOR_PATH = Path("/home/ubuntu/.hermes/scripts/unified_inbox_watchdog_collector.py")
DEFAULT_WATCHDOG_COLLECTOR_TIMEOUT = 25.0
DEFAULT_CRON_CACHE_TTL_SECONDS = 3.0
DEFAULT_CRON_FALLBACK_MAX_AGE_SECONDS = 60.0
DEFAULT_STATE_DB_TIMEOUT_SECONDS = 1.5
# Single worker preserves strict FIFO ordering so a retraction push can never overtake its alert.
DEFAULT_PUSH_EXECUTOR_WORKERS = 1
MAX_CRON_CACHE_ENTRIES = 64
CRON_ITEM_PREFIX = "cron:"
WATCHDOG_ITEM_PREFIX = "watchdog:"
WATCHDOG_LIVENESS_CHECK_ID = "watchdog_liveness"
CRON_CONTINUED_MARKER = "cron_inbox_continued"

SYSTEMS_FOLDER_KEY = "systems"
SYSTEMS_FOLDER_NAME = "Systems"
DEFAULT_FOLDERS = {
    "approve": ("approvals", "Approvals"),
    "fix": (SYSTEMS_FOLDER_KEY, SYSTEMS_FOLDER_NAME),
    "scheduled": ("scheduled", "Scheduled"),
    "reply": ("inbox", "Inbox"),
}
DEFAULT_QUICK_REPLIES = ("Looks good", "Dig deeper", "Re-run")

_TIER_ORDER = {"time_sensitive": 0, "active": 1, "passive": 2, "silent": 3}
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ID_MAX_LEN = 256
_TEXT_MAX_LEN = 16_000


class UnifiedInboxError(ValueError):
    """Invalid input or state for a Unified Inbox operation."""


class UnifiedInboxNotFound(UnifiedInboxError):
    """Requested inbox item does not exist in the scoped profile."""


class UnifiedInboxConflict(UnifiedInboxError):
    """Operation conflicts with the item's current lifecycle state."""


def _validate_profile(profile: str) -> str:
    if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile):
        raise UnifiedInboxError("Invalid profile name")
    return profile


def _validate_id(value: Any, label: str = "id") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _ID_MAX_LEN or "\x00" in value:
        raise UnifiedInboxError(f"Invalid {label}")
    return value.strip()


def _validate_text(value: Any, label: str, *, allow_empty: bool = True, max_len: int = _TEXT_MAX_LEN) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value:
        raise UnifiedInboxError(f"Invalid {label}")
    cleaned = value.strip() if not allow_empty else value
    if not allow_empty and not cleaned:
        raise UnifiedInboxError(f"{label} required")
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UnifiedInboxError(f"Invalid {label}")
    result = float(value)
    if not math.isfinite(result):
        raise UnifiedInboxError(f"Invalid {label}")
    return result


def _json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def _numeric_metric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            try:
                num = float(match.group(0))
                return num if math.isfinite(num) else None
            except ValueError:
                return None
    return None


def _is_blocking_watchdog(
    check_id: str,
    *,
    title: str = "",
    subtitle: str = "",
    blocking: bool | None = None,
    metric_value: Any = None,
    metric_threshold: Any = None,
    consecutive_failures: int = 1,
) -> bool:
    if blocking is not None:
        return bool(blocking)
    haystack = f"{check_id} {title} {subtitle}".lower()
    # Auth / OAuth / token expiration is blocking.
    if ("auth" in haystack or "oauth" in haystack or "token" in haystack) and (
        "expir" in haystack or "invalid" in haystack or "revoked" in haystack
    ):
        return True
    # Disk pressure at or above 90% is blocking.
    if "disk" in haystack or "storage" in haystack or "filesystem" in haystack:
        val = _numeric_metric(metric_value)
        if val is not None and val >= 90.0:
            return True
    # Repeated backup failures (>= 2 consecutive) are blocking.
    if "backup" in haystack and consecutive_failures >= 2:
        return True
    # Explicit threshold breach on critical metrics if threshold >= 90.
    val = _numeric_metric(metric_value)
    thresh = _numeric_metric(metric_threshold)
    if val is not None and thresh is not None and thresh >= 90.0 and val >= thresh:
        return True
    return False


def _notify_inbox_change(profile: str) -> None:
    """Best-effort hint to mobile inbox invalidation when the gateway module is loaded."""
    mod = sys.modules.get("tui_gateway.mobile_inbox_invalidation")
    if mod is not None:
        note = getattr(mod, "note_profile", None)
        if callable(note):
            try:
                note(profile)
            except Exception:  # health: allow BLE001 -- hint notification is best-effort
                logger.debug("Inbox invalidation hint skipped for %s", profile, exc_info=True)


def _profile_state_db_path(profile: str) -> Path:
    """Resolve the owning profile's ``state.db`` path without creating files."""
    try:
        if profile == profile_id():
            return get_hermes_home() / "state.db"
    except ValueError:
        pass
    root = get_default_hermes_root()
    if profile == "default":
        return root / "state.db"
    return root / "profiles" / profile / "state.db"


def _format_silence_title(max_silence_seconds: float) -> str:
    if abs(max_silence_seconds - DEFAULT_MAX_SILENCE_SECONDS) < 1e-6:
        return "Watchdogs haven't reported in 2h"
    if max_silence_seconds >= 3600 and max_silence_seconds % 3600 == 0:
        hours = int(max_silence_seconds // 3600)
        return f"Watchdogs haven't reported in {hours}h"
    minutes = max(1, round(max_silence_seconds / 60.0))
    return f"Watchdogs haven't reported in {minutes}m"


class UnifiedInboxStore:
    """SQLite-backed Unified Inbox store + read-only v0.23.6 cron inbox projector."""

    def __init__(
        self,
        path: Path | str,
        *,
        clock: Callable[[], float] = time.time,
        dispatch_callback: Callable[[dict[str, Any]], Any] | None = None,
        use_timers: bool | None = None,
        push_emitter: Any = None,
    ):
        self.path = Path(path)
        self.clock = clock
        self._dispatch_callback = dispatch_callback
        # Use wall-clock daemon timers only when using real time.time unless explicitly configured.
        self._use_timers = (clock is time.time) if use_timers is None else bool(use_timers)
        self._timers_lock = threading.Lock()
        self._hold_timers: dict[tuple[str, str], threading.Timer] = {}
        self._uses_default_push_emitter = push_emitter is None
        self._push_emitter = (
            push_emitter
            if push_emitter is not None
            else UnifiedInboxPushEmitter(inbox_db_path=self.path, clock=self.clock)
        )
        self._push_executor_lock = threading.Lock()
        self._push_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._closed = False
        self._cron_cache_lock = threading.Lock()
        self._cron_cache: dict[tuple[str, str, int, int, int, int, int], tuple[float, list[dict[str, Any]]]] = {}
        self._cron_last_rows: dict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = {}

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        init_db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            init_db.execute("PRAGMA busy_timeout=5000")
            init_db.execute("PRAGMA journal_mode=WAL")
            init_db.execute("PRAGMA synchronous=NORMAL")
        finally:
            init_db.close()
        with self.connection() as db:
            db.executescript(
                DEDUP_LEDGER_SCHEMA
                + """
                CREATE TABLE IF NOT EXISTS inbox_items (
                    profile TEXT NOT NULL,
                    id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    folder_key TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    subtitle TEXT NOT NULL DEFAULT '',
                    tier TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    unread INTEGER NOT NULL DEFAULT 1,
                    done INTEGER NOT NULL DEFAULT 0,
                    snoozed_until REAL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    approval_state TEXT,
                    undo_token TEXT,
                    hold_until REAL,
                    dispatch_error TEXT,
                    PRIMARY KEY (profile, id)
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_items_profile_active
                    ON inbox_items(profile, done, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_inbox_items_holding
                    ON inbox_items(approval_state, hold_until);

                CREATE TABLE IF NOT EXISTS watchdog_checks (
                    profile TEXT NOT NULL,
                    check_id TEXT NOT NULL,
                    synthetic INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    ok INTEGER NOT NULL,
                    blocking INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    self_healing_count INTEGER NOT NULL DEFAULT 0,
                    metric_value_json TEXT,
                    metric_threshold_json TEXT,
                    fix_label TEXT NOT NULL DEFAULT '',
                    fix_action TEXT NOT NULL DEFAULT '',
                    last_checked_at REAL NOT NULL,
                    last_healthy_at REAL,
                    last_degraded_at REAL,
                    active_item_id TEXT,
                    active_push_id TEXT,
                    incident_seq INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (profile, check_id)
                );

                CREATE TABLE IF NOT EXISTS push_retractions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile TEXT NOT NULL,
                    push_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    check_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_push_retractions_profile_created
                    ON push_retractions(profile, created_at DESC);

                CREATE TABLE IF NOT EXISTS cron_overlays (
                    profile TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    done INTEGER,
                    unread INTEGER,
                    snoozed_until REAL,
                    updated_at REAL NOT NULL,
                    reply_text TEXT,
                    replied_at REAL,
                    PRIMARY KEY (profile, session_id)
                );
                """
            )
            overlay_cols = {r["name"] for r in db.execute("PRAGMA table_info(cron_overlays)").fetchall()}
            if "reply_text" not in overlay_cols:
                db.execute("ALTER TABLE cron_overlays ADD COLUMN reply_text TEXT")
            if "replied_at" not in overlay_cols:
                db.execute("ALTER TABLE cron_overlays ADD COLUMN replied_at REAL")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def read_connection(self):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=3000")
            # Single deferred read transaction prevents torn reads across queries without taking a write lock.
            db.execute("BEGIN DEFERRED")
            yield db
        finally:
            if db.in_transaction:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            db.close()

    def set_dispatch_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self._dispatch_callback = callback

    def set_push_emitter(self, emitter: Any) -> None:
        self._push_emitter = emitter
        self._uses_default_push_emitter = False

    def _should_async_push(self) -> bool:
        return bool(
            self._use_timers
            and self._uses_default_push_emitter
            and isinstance(self._push_emitter, UnifiedInboxPushEmitter)
        )

    def _get_push_executor(self) -> concurrent.futures.ThreadPoolExecutor | None:
        with self._push_executor_lock:
            if self._closed:
                return None
            if self._push_executor is None:
                self._push_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=DEFAULT_PUSH_EXECUTOR_WORKERS,
                    thread_name_prefix="unified-inbox-push",
                )
            return self._push_executor

    @staticmethod
    def _run_item_push(emitter: Any, profile: str, item: dict[str, Any]) -> None:
        try:
            emitter.emit_item(profile, item)
        except Exception:  # health: allow BLE001 -- live push emission must never break UnifiedInboxStore
            logger.debug("Unified inbox item push skipped for %s", profile, exc_info=True)

    @staticmethod
    def _run_retraction_push(
        emitter: Any,
        profile: str,
        *,
        item_id: str,
        watchdog_id: str | None = None,
        retract_push_ids: tuple[str, ...] = (),
        reason: str = "resolved",
    ) -> None:
        try:
            emitter.emit_retraction(
                profile,
                item_id=item_id,
                watchdog_id=watchdog_id,
                retract_push_ids=retract_push_ids,
                reason=reason,
            )
        except Exception:  # health: allow BLE001 -- retraction push must never break UnifiedInboxStore
            logger.debug("Unified inbox retraction push skipped for %s", profile, exc_info=True)

    def _emit_item_push(self, profile: str, item: dict[str, Any]) -> None:
        emitter = self._push_emitter
        if emitter is None:
            return
        if self._should_async_push():
            executor = self._get_push_executor()
            if executor is None:
                return
            try:
                executor.submit(self._run_item_push, emitter, profile, dict(item))
                return
            except RuntimeError:
                logger.debug("Unified inbox item push executor closed for %s", profile)
                return
        self._run_item_push(emitter, profile, item)

    def _emit_retraction_push(
        self,
        profile: str,
        *,
        item_id: str,
        watchdog_id: str | None = None,
        retract_push_ids: list[str] | tuple[str, ...] = (),
        reason: str = "resolved",
    ) -> None:
        emitter = self._push_emitter
        if emitter is None:
            return
        ids_tuple = tuple(retract_push_ids)
        if self._should_async_push():
            executor = self._get_push_executor()
            if executor is None:
                return
            try:
                executor.submit(
                    self._run_retraction_push,
                    emitter,
                    profile,
                    item_id=item_id,
                    watchdog_id=watchdog_id,
                    retract_push_ids=ids_tuple,
                    reason=reason,
                )
                return
            except RuntimeError:
                logger.debug("Unified inbox retraction push executor closed for %s", profile)
                return
        self._run_retraction_push(
            emitter,
            profile,
            item_id=item_id,
            watchdog_id=watchdog_id,
            retract_push_ids=ids_tuple,
            reason=reason,
        )

    def close(self) -> None:
        with self._timers_lock:
            timers = list(self._hold_timers.values())
            self._hold_timers.clear()
        for timer in timers:
            timer.cancel()
        with self._push_executor_lock:
            self._closed = True
            executor = self._push_executor
            self._push_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=False)

    def _cancel_timer(self, profile: str, item_id: str) -> None:
        with self._timers_lock:
            timer = self._hold_timers.pop((profile, item_id), None)
        if timer is not None:
            timer.cancel()

    def _schedule_timer(self, profile: str, item_id: str, undo_token: str, delay_seconds: float) -> None:
        if not self._use_timers:
            return
        self._cancel_timer(profile, item_id)
        delay = max(0.0, float(delay_seconds))
        timer = threading.Timer(delay, self._timer_fire, args=(profile, item_id, undo_token))
        timer.daemon = True
        with self._timers_lock:
            self._hold_timers[(profile, item_id)] = timer
        timer.start()

    def _timer_fire(self, profile: str, item_id: str, undo_token: str) -> None:
        with self._timers_lock:
            self._hold_timers.pop((profile, item_id), None)
        try:
            self._finalize_single_hold(profile, item_id, expected_token=undo_token)
        except Exception:  # health: allow BLE001 -- background timer must never crash host
            logger.warning("Approval hold finalization failed for %s/%s", profile, item_id, exc_info=True)

    # ── Serialization helpers ──────────────────────────────────────────────

    @staticmethod
    def _fetch_row(db: sqlite3.Connection, profile: str, item_id: str) -> Any:
        return db.execute("SELECT * FROM inbox_items WHERE profile=? AND id=?", (profile, item_id)).fetchone()

    def _row_to_item(
        self,
        row: sqlite3.Row,
        *,
        summary: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        payload_wrap = _json_loads(row["payload_json"])
        if not isinstance(payload_wrap, dict):
            payload_wrap = {}
        snoozed = row["snoozed_until"]
        if snoozed is not None and now is not None and snoozed <= now:
            snoozed = None
        item: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "id": row["id"],
            "kind": row["kind"],
            "source": row["source"],
            "folder_key": row["folder_key"],
            "folder_name": row["folder_name"],
            "title": row["title"],
            "subtitle": row["subtitle"],
            "tier": row["tier"],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "unread": bool(row["unread"]),
            "done": bool(row["done"]),
            "snoozed_until": float(snoozed) if snoozed is not None else None,
        }
        if "approval" in payload_wrap and isinstance(payload_wrap["approval"], dict):
            approval = dict(payload_wrap["approval"])
            state = row["approval_state"] or approval.get("state") or "pending"
            approval["state"] = state
            if state == "holding" and row["undo_token"]:
                approval["undo_token"] = row["undo_token"]
                if row["hold_until"] is not None:
                    approval["hold_until"] = float(row["hold_until"])
            else:
                approval.pop("undo_token", None)
                approval.pop("hold_until", None)
            if row["dispatch_error"]:
                approval["dispatch_error"] = row["dispatch_error"]
            item["approval"] = approval
        if "watchdog" in payload_wrap and isinstance(payload_wrap["watchdog"], dict):
            watchdog = dict(payload_wrap["watchdog"])
            if summary is not None:
                watchdog["healthy_count"] = summary["healthy_count"]
                watchdog["total_count"] = summary["total_count"]
            item["watchdog"] = watchdog
        if "scheduled" in payload_wrap and isinstance(payload_wrap["scheduled"], dict):
            item["scheduled"] = dict(payload_wrap["scheduled"])
        if "reply" in payload_wrap and isinstance(payload_wrap["reply"], dict):
            item["reply"] = dict(payload_wrap["reply"])
        return item

    def _compute_systems_summary(self, db: sqlite3.Connection, profile: str) -> dict[str, Any]:
        rows = db.execute(
            "SELECT check_id, synthetic, ok, self_healing_count, last_checked_at, last_healthy_at "
            "FROM watchdog_checks WHERE profile=?",
            (profile,),
        ).fetchall()
        real_rows = [r for r in rows if not r["synthetic"]]
        liveness_row = next((r for r in rows if r["check_id"] == WATCHDOG_LIVENESS_CHECK_ID), None)
        total = len(real_rows)
        healthy = sum(1 for r in real_rows if r["ok"])
        last_checked = max((float(r["last_checked_at"]) for r in real_rows), default=None)
        healthy_times = [float(r["last_healthy_at"]) for r in real_rows if r["last_healthy_at"] is not None]
        last_healthy = max(healthy_times) if healthy_times else None
        self_healing_total = sum(int(r["self_healing_count"] or 0) for r in real_rows)
        liveness_degraded = bool(liveness_row is not None and not liveness_row["ok"])
        all_healthy = (healthy == total) and not liveness_degraded
        return {
            "healthy_count": healthy,
            "total_count": total,
            "last_checked_at": last_checked,
            "last_healthy_at": last_healthy,
            "all_healthy": all_healthy,
            "self_healing_count": self_healing_total,
        }

    def systems_summary(self, profile: str) -> dict[str, Any]:
        profile = _validate_profile(profile)
        with self.read_connection() as db:
            return self._compute_systems_summary(db, profile)

    # ── Native item creation / upsert ──────────────────────────────────────

    def upsert_item(
        self,
        profile: str,
        *,
        kind: str,
        source: str,
        title: str,
        subtitle: str = "",
        item_id: str | None = None,
        folder_key: str | None = None,
        folder_name: str | None = None,
        tier: str = "active",
        unread: bool = True,
        done: bool = False,
        snoozed_until: float | None = None,
        approval: dict[str, Any] | None = None,
        watchdog: dict[str, Any] | None = None,
        scheduled: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        profile = _validate_profile(profile)
        if kind not in VALID_KINDS:
            raise UnifiedInboxError(f"Unsupported item kind: {kind!r}")
        if source not in VALID_SOURCES:
            raise UnifiedInboxError(f"Unsupported item source: {source!r}")
        if tier not in VALID_TIERS:
            raise UnifiedInboxError(f"Unsupported item tier: {tier!r}")
        title = _validate_text(title, "title", allow_empty=False, max_len=500)
        subtitle = _validate_text(subtitle, "subtitle", allow_empty=True, max_len=2000)
        default_fkey, default_fname = DEFAULT_FOLDERS[kind]
        fkey = _validate_text(folder_key or default_fkey, "folder_key", allow_empty=False, max_len=128)
        fname = _validate_text(folder_name or default_fname, "folder_name", allow_empty=False, max_len=128)
        if snoozed_until is not None:
            snoozed_until = _finite_number(snoozed_until, "snoozed_until")

        payload_wrap: dict[str, Any] = {}
        approval_state: str | None = None
        if kind == "approve" or approval is not None:
            if not isinstance(approval, dict):
                raise UnifiedInboxError("approval payload required for approve items")
            state = str(approval.get("state") or "pending")
            if state not in VALID_APPROVAL_STATES:
                raise UnifiedInboxError(f"Invalid approval state: {state!r}")
            hold_seconds = _finite_number(approval.get("hold_seconds", DEFAULT_HOLD_SECONDS), "hold_seconds")
            if hold_seconds < 0 or hold_seconds > MAX_HOLD_SECONDS:
                raise UnifiedInboxError("hold_seconds out of bounds")
            send_action = approval.get("send_action")
            if send_action is None or (isinstance(send_action, str) and not send_action.strip()):
                raise UnifiedInboxError("approval.send_action required")
            approval_payload: dict[str, Any] = {
                "recipient": _validate_text(approval.get("recipient"), "recipient", allow_empty=False, max_len=500),
                "channel": _validate_text(approval.get("channel"), "channel", allow_empty=False, max_len=128),
                "draft_text": _validate_text(approval.get("draft_text"), "draft_text", allow_empty=False),
                "context_summary": _validate_text(approval.get("context_summary", ""), "context_summary"),
                "hold_seconds": hold_seconds,
                "send_action": send_action,
                "state": state,
            }
            if approval.get("review_url") is not None:
                cleaned_review_url = _validate_text(
                    approval.get("review_url"), "review_url", allow_empty=True, max_len=2048
                ).strip()
                if cleaned_review_url:
                    approval_payload["review_url"] = cleaned_review_url
            if approval.get("edited_draft") is not None:
                cleaned_edited = _validate_text(
                    approval.get("edited_draft"), "edited_draft", allow_empty=True
                ).strip()
                if cleaned_edited:
                    approval_payload["edited_draft"] = cleaned_edited
            if approval.get("option_label") is not None:
                cleaned_option = _validate_text(
                    approval.get("option_label"), "option_label", allow_empty=True, max_len=200
                ).strip()
                if cleaned_option:
                    approval_payload["option_label"] = cleaned_option
            if approval.get("involves_money") is not None:
                approval_payload["involves_money"] = bool(approval.get("involves_money"))
            if approval.get("payment") is not None:
                approval_payload["payment"] = approval.get("payment")
            payload_wrap["approval"] = approval_payload
            approval_state = state

        if watchdog is not None:
            if not isinstance(watchdog, dict):
                raise UnifiedInboxError("watchdog payload must be an object")
            status = str(watchdog.get("status") or "degraded")
            if status not in VALID_WATCHDOG_STATUSES:
                raise UnifiedInboxError(f"Invalid watchdog status: {status!r}")
            payload_wrap["watchdog"] = dict(watchdog, status=status)

        if scheduled is not None:
            if not isinstance(scheduled, dict):
                raise UnifiedInboxError("scheduled payload must be an object")
            payload_wrap["scheduled"] = dict(scheduled)

        resolved_id = _validate_id(item_id, "item_id") if item_id is not None else f"{kind}:{uuid.uuid4().hex[:16]}"
        now = float(self.clock())

        with self.connection() as db:
            existing = db.execute(
                "SELECT created_at FROM inbox_items WHERE profile=? AND id=?",
                (profile, resolved_id),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing else now
            db.execute(
                """
                INSERT INTO inbox_items (
                    profile, id, kind, source, folder_key, folder_name, title, subtitle,
                    tier, created_at, updated_at, unread, done, snoozed_until,
                    payload_json, approval_state, undo_token, hold_until, dispatch_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
                ON CONFLICT(profile, id) DO UPDATE SET
                    kind=excluded.kind,
                    source=excluded.source,
                    folder_key=excluded.folder_key,
                    folder_name=excluded.folder_name,
                    title=excluded.title,
                    subtitle=excluded.subtitle,
                    tier=excluded.tier,
                    updated_at=excluded.updated_at,
                    unread=excluded.unread,
                    done=excluded.done,
                    snoozed_until=excluded.snoozed_until,
                    payload_json=excluded.payload_json,
                    approval_state=excluded.approval_state
                """,
                (
                    profile,
                    resolved_id,
                    kind,
                    source,
                    fkey,
                    fname,
                    title,
                    subtitle,
                    tier,
                    created_at,
                    now,
                    1 if unread else 0,
                    1 if done else 0,
                    snoozed_until,
                    _json_dumps(payload_wrap),
                    approval_state,
                ),
            )
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, resolved_id),
            ).fetchone()
            summary = self._compute_systems_summary(db, profile) if "watchdog" in payload_wrap else None
            item = self._row_to_item(row, summary=summary, now=now)
        _notify_inbox_change(profile)
        if not item["done"] and (
            (kind == "approve" and approval_state == "pending")
            or kind in {"fix", "scheduled"}
        ):
            self._emit_item_push(profile, item)
        return item

    def create_approval_item(
        self,
        profile: str,
        *,
        recipient: str,
        channel: str,
        draft_text: str,
        context_summary: str,
        send_action: str | dict[str, Any],
        title: str | None = None,
        subtitle: str | None = None,
        source: str = "saige",
        folder_key: str = "approvals",
        folder_name: str = "Approvals",
        tier: str = "active",
        hold_seconds: float = DEFAULT_HOLD_SECONDS,
        review_url: str | None = None,
        involves_money: bool | None = None,
        payment: Any = None,
        item_id: str | None = None,
    ) -> dict[str, Any]:
        approval_data: dict[str, Any] = {
            "recipient": recipient,
            "channel": channel,
            "draft_text": draft_text,
            "context_summary": context_summary,
            "hold_seconds": hold_seconds,
            "send_action": send_action,
            "state": "pending",
        }
        if review_url is not None:
            approval_data["review_url"] = review_url
        if involves_money is not None:
            approval_data["involves_money"] = bool(involves_money)
        if payment is not None:
            approval_data["payment"] = payment
        return self.upsert_item(
            profile,
            item_id=item_id,
            kind="approve",
            source=source,
            folder_key=folder_key,
            folder_name=folder_name,
            title=title or f"Send {channel} to {recipient}",
            subtitle=subtitle if subtitle is not None else context_summary,
            tier=tier,
            approval=approval_data,
        )

    # ── Watchdog State + Auto-Resolution + Watchdog-of-Watchdogs ───────────

    def _record_retraction(
        self,
        db: sqlite3.Connection,
        profile: str,
        push_id: str,
        item_id: str,
        check_id: str,
        reason: str,
        now: float,
    ) -> None:
        db.execute(
            "INSERT INTO push_retractions(profile, push_id, item_id, check_id, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (profile, push_id, item_id, check_id, reason, now),
        )

    def report_watchdog_check(
        self,
        profile: str,
        check_id: str,
        ok: bool,
        *,
        title: str | None = None,
        subtitle: str = "",
        blocking: bool | None = None,
        tier: str | None = None,
        metric_value: Any = None,
        metric_threshold: Any = None,
        fix_label: str = "Inspect",
        fix_action: str = "",
        self_healing_count: int | None = None,
        push_id: str | None = None,
        synthetic: bool = False,
    ) -> dict[str, Any]:
        profile = _validate_profile(profile)
        check_id = _validate_id(check_id, "check_id")
        if not isinstance(ok, bool):
            raise UnifiedInboxError("ok must be a boolean")
        if tier is not None and tier not in VALID_TIERS:
            raise UnifiedInboxError(f"Unsupported tier: {tier!r}")
        if self_healing_count is not None and (isinstance(self_healing_count, bool) or not isinstance(self_healing_count, int) or self_healing_count < 0):
            raise UnifiedInboxError("self_healing_count must be a non-negative integer")

        now = float(self.clock())
        item_id = f"{WATCHDOG_ITEM_PREFIX}{check_id}"
        retract_push_ids: list[str] = []
        liveness_retracted: list[str] = []
        result_item: dict[str, Any] | None = None
        status_label = "healthy"

        with self.connection() as db:
            existing = db.execute(
                "SELECT * FROM watchdog_checks WHERE profile=? AND check_id=?",
                (profile, check_id),
            ).fetchone()

            existing_healing = int(existing["self_healing_count"]) if existing else 0
            incident_seq = int(existing["incident_seq"]) if existing else 0
            existing_push_id = existing["active_push_id"] if existing else None
            was_degraded = bool(existing is not None and not existing["ok"])
            check_title = _validate_text(
                title or (existing["title"] if existing and existing["title"] else f"{check_id} health check"),
                "title",
                allow_empty=False,
                max_len=500,
            )

            if ok:
                # Healthy: silent if no prior degraded item; otherwise resolve + retract push.
                new_healing = existing_healing
                if self_healing_count is not None:
                    new_healing = max(existing_healing, self_healing_count)
                elif was_degraded:
                    new_healing = existing_healing + 1

                db.execute(
                    """
                    INSERT INTO watchdog_checks (
                        profile, check_id, synthetic, title, ok, blocking, consecutive_failures,
                        self_healing_count, metric_value_json, metric_threshold_json,
                        fix_label, fix_action, last_checked_at, last_healthy_at, last_degraded_at,
                        active_item_id, active_push_id, incident_seq
                    ) VALUES (?, ?, ?, ?, 1, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    ON CONFLICT(profile, check_id) DO UPDATE SET
                        synthetic=excluded.synthetic,
                        title=excluded.title,
                        ok=1,
                        blocking=0,
                        consecutive_failures=0,
                        self_healing_count=excluded.self_healing_count,
                        metric_value_json=excluded.metric_value_json,
                        metric_threshold_json=excluded.metric_threshold_json,
                        fix_label=excluded.fix_label,
                        fix_action=excluded.fix_action,
                        last_checked_at=excluded.last_checked_at,
                        last_healthy_at=excluded.last_healthy_at,
                        active_item_id=NULL,
                        active_push_id=NULL
                    """,
                    (
                        profile,
                        check_id,
                        1 if synthetic else 0,
                        check_title,
                        new_healing,
                        _json_dumps(metric_value) if metric_value is not None else None,
                        _json_dumps(metric_threshold) if metric_threshold is not None else None,
                        _validate_text(fix_label, "fix_label", max_len=200),
                        _validate_text(fix_action, "fix_action", max_len=500),
                        now,
                        now,
                        existing["last_degraded_at"] if existing else None,
                        incident_seq,
                    ),
                )

                summary = self._compute_systems_summary(db, profile)
                prior_item_row = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                if prior_item_row is not None:
                    prior_payload = _json_loads(prior_item_row["payload_json"]) or {}
                    prior_wd = dict(prior_payload.get("watchdog") or {})
                    prior_status = prior_wd.get("status")
                    if prior_status != "resolved" or not prior_item_row["done"]:
                        status_label = "resolved"
                        prior_wd.update(
                            {
                                "check_id": check_id,
                                "healthy_count": summary["healthy_count"],
                                "total_count": summary["total_count"],
                                "self_healing_count": new_healing,
                                "status": "resolved",
                            }
                        )
                        if metric_value is not None:
                            prior_wd["metric_value"] = metric_value
                        if metric_threshold is not None:
                            prior_wd["metric_threshold"] = metric_threshold
                        prior_payload["watchdog"] = prior_wd
                        db.execute(
                            "UPDATE inbox_items SET done=1, unread=0, updated_at=?, payload_json=? "
                            "WHERE profile=? AND id=?",
                            (now, _json_dumps(prior_payload), profile, item_id),
                        )
                        if existing_push_id:
                            self._record_retraction(db, profile, existing_push_id, item_id, check_id, "resolved", now)
                            retract_push_ids.append(existing_push_id)
                        updated_row = db.execute(
                            "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                            (profile, item_id),
                        ).fetchone()
                        result_item = self._row_to_item(updated_row, summary=summary, now=now)
                last_healthy_at = now
            else:
                # Degraded: create or update deduplicated Systems "fix" item.
                status_label = "degraded"
                consecutive = (int(existing["consecutive_failures"]) + 1) if was_degraded else 1
                is_blocking = _is_blocking_watchdog(
                    check_id,
                    title=check_title,
                    subtitle=subtitle,
                    blocking=blocking,
                    metric_value=metric_value,
                    metric_threshold=metric_threshold,
                    consecutive_failures=consecutive,
                )
                resolved_tier = tier or ("time_sensitive" if is_blocking else "active")
                new_healing = max(existing_healing, self_healing_count) if self_healing_count is not None else existing_healing

                if not was_degraded or not existing_push_id:
                    incident_seq += 1
                    active_push = _validate_id(push_id, "push_id") if push_id else f"watchdog:{profile}:{check_id}:{incident_seq}"
                else:
                    active_push = _validate_id(push_id, "push_id") if push_id else existing_push_id

                last_healthy_at = float(existing["last_healthy_at"]) if (existing and existing["last_healthy_at"] is not None) else None
                db.execute(
                    """
                    INSERT INTO watchdog_checks (
                        profile, check_id, synthetic, title, ok, blocking, consecutive_failures,
                        self_healing_count, metric_value_json, metric_threshold_json,
                        fix_label, fix_action, last_checked_at, last_healthy_at, last_degraded_at,
                        active_item_id, active_push_id, incident_seq
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile, check_id) DO UPDATE SET
                        synthetic=excluded.synthetic,
                        title=excluded.title,
                        ok=0,
                        blocking=excluded.blocking,
                        consecutive_failures=excluded.consecutive_failures,
                        self_healing_count=excluded.self_healing_count,
                        metric_value_json=excluded.metric_value_json,
                        metric_threshold_json=excluded.metric_threshold_json,
                        fix_label=excluded.fix_label,
                        fix_action=excluded.fix_action,
                        last_checked_at=excluded.last_checked_at,
                        last_degraded_at=excluded.last_degraded_at,
                        active_item_id=excluded.active_item_id,
                        active_push_id=excluded.active_push_id,
                        incident_seq=excluded.incident_seq
                    """,
                    (
                        profile,
                        check_id,
                        1 if synthetic else 0,
                        check_title,
                        1 if (resolved_tier == "time_sensitive") else 0,
                        consecutive,
                        new_healing,
                        _json_dumps(metric_value) if metric_value is not None else None,
                        _json_dumps(metric_threshold) if metric_threshold is not None else None,
                        _validate_text(fix_label, "fix_label", max_len=200),
                        _validate_text(fix_action, "fix_action", max_len=500),
                        now,
                        last_healthy_at,
                        now,
                        item_id,
                        active_push,
                        incident_seq,
                    ),
                )

                summary = self._compute_systems_summary(db, profile)
                wd_payload: dict[str, Any] = {
                    "check_id": check_id,
                    "healthy_count": summary["healthy_count"],
                    "total_count": summary["total_count"],
                    "fix_label": _validate_text(fix_label, "fix_label", max_len=200),
                    "fix_action": _validate_text(fix_action, "fix_action", max_len=500),
                    "self_healing_count": new_healing,
                    "status": "degraded",
                    "push_id": active_push,
                    "consecutive_failures": consecutive,
                }
                if metric_value is not None:
                    wd_payload["metric_value"] = metric_value
                if metric_threshold is not None:
                    wd_payload["metric_threshold"] = metric_threshold

                existing_item = db.execute(
                    "SELECT created_at, done FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                created_at = float(existing_item["created_at"]) if (existing_item and not existing_item["done"]) else now
                db.execute(
                    """
                    INSERT INTO inbox_items (
                        profile, id, kind, source, folder_key, folder_name, title, subtitle,
                        tier, created_at, updated_at, unread, done, snoozed_until,
                        payload_json, approval_state, undo_token, hold_until, dispatch_error
                    ) VALUES (?, ?, 'fix', 'watchdog', ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?, NULL, NULL, NULL, NULL)
                    ON CONFLICT(profile, id) DO UPDATE SET
                        folder_key=excluded.folder_key,
                        folder_name=excluded.folder_name,
                        title=excluded.title,
                        subtitle=excluded.subtitle,
                        tier=excluded.tier,
                        created_at=excluded.created_at,
                        updated_at=excluded.updated_at,
                        unread=1,
                        done=0,
                        snoozed_until=NULL,
                        payload_json=excluded.payload_json
                    """,
                    (
                        profile,
                        item_id,
                        SYSTEMS_FOLDER_KEY,
                        SYSTEMS_FOLDER_NAME,
                        check_title,
                        _validate_text(subtitle, "subtitle", max_len=2000),
                        resolved_tier,
                        created_at,
                        now,
                        _json_dumps({"watchdog": wd_payload}),
                    ),
                )
                row = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                result_item = self._row_to_item(row, summary=summary, now=now)

            # If a non-synthetic watchdog reported and a liveness alert was open, re-check if all are fresh.
            if not synthetic:
                liveness = db.execute(
                    "SELECT ok FROM watchdog_checks WHERE profile=? AND check_id=?",
                    (profile, WATCHDOG_LIVENESS_CHECK_ID),
                ).fetchone()
                if liveness is not None and not liveness["ok"]:
                    stale_exists = db.execute(
                        "SELECT 1 FROM watchdog_checks WHERE profile=? AND synthetic=0 AND (? - last_checked_at) > ? LIMIT 1",
                        (profile, now, DEFAULT_MAX_SILENCE_SECONDS),
                    ).fetchone()
                    if stale_exists is None:
                        liveness_retracted = self._resolve_liveness_in_tx(db, profile, now)
                        retract_push_ids.extend(liveness_retracted)
                        summary = self._compute_systems_summary(db, profile)

        if result_item is not None or retract_push_ids:
            _notify_inbox_change(profile)
        if status_label == "degraded" and result_item is not None:
            self._emit_item_push(profile, result_item)
        check_retracted = [pid for pid in retract_push_ids if pid not in liveness_retracted]
        if check_retracted:
            self._emit_retraction_push(
                profile,
                item_id=item_id,
                watchdog_id=check_id,
                retract_push_ids=check_retracted,
                reason="resolved",
            )
        if liveness_retracted:
            self._emit_retraction_push(
                profile,
                item_id=f"{WATCHDOG_ITEM_PREFIX}{WATCHDOG_LIVENESS_CHECK_ID}",
                watchdog_id=WATCHDOG_LIVENESS_CHECK_ID,
                retract_push_ids=liveness_retracted,
                reason="resolved",
            )
        return {
            "ok": True,
            "check_id": check_id,
            "status": status_label,
            "item": result_item,
            "last_healthy_at": last_healthy_at,
            "retract_push_ids": retract_push_ids,
            "systems_summary": summary,
        }

    def _resolve_liveness_in_tx(self, db: sqlite3.Connection, profile: str, now: float) -> list[str]:
        row = db.execute(
            "SELECT * FROM watchdog_checks WHERE profile=? AND check_id=?",
            (profile, WATCHDOG_LIVENESS_CHECK_ID),
        ).fetchone()
        if row is None or row["ok"]:
            return []
        retracted: list[str] = []
        item_id = f"{WATCHDOG_ITEM_PREFIX}{WATCHDOG_LIVENESS_CHECK_ID}"
        push_id = row["active_push_id"]
        db.execute(
            "UPDATE watchdog_checks SET ok=1, blocking=0, consecutive_failures=0, last_checked_at=?, "
            "last_healthy_at=?, active_item_id=NULL, active_push_id=NULL WHERE profile=? AND check_id=?",
            (now, now, profile, WATCHDOG_LIVENESS_CHECK_ID),
        )
        summary = self._compute_systems_summary(db, profile)
        item_row = db.execute(
            "SELECT * FROM inbox_items WHERE profile=? AND id=?",
            (profile, item_id),
        ).fetchone()
        if item_row is not None:
            payload = _json_loads(item_row["payload_json"]) or {}
            wd = dict(payload.get("watchdog") or {})
            wd.update(
                {
                    "check_id": WATCHDOG_LIVENESS_CHECK_ID,
                    "healthy_count": summary["healthy_count"],
                    "total_count": summary["total_count"],
                    "status": "resolved",
                }
            )
            payload["watchdog"] = wd
            db.execute(
                "UPDATE inbox_items SET done=1, unread=0, updated_at=?, payload_json=? WHERE profile=? AND id=?",
                (now, _json_dumps(payload), profile, item_id),
            )
        if push_id:
            self._record_retraction(db, profile, push_id, item_id, WATCHDOG_LIVENESS_CHECK_ID, "resolved", now)
            retracted.append(push_id)
        return retracted

    def check_watchdog_liveness(
        self,
        profile: str,
        *,
        max_silence_seconds: float = DEFAULT_MAX_SILENCE_SECONDS,
    ) -> dict[str, Any]:
        """Watchdog-of-watchdogs: synthesize a fix item if registered watchdogs go silent."""
        profile = _validate_profile(profile)
        max_silence = _finite_number(max_silence_seconds, "max_silence_seconds")
        if max_silence <= 0:
            raise UnifiedInboxError("max_silence_seconds must be positive")
        now = float(self.clock())

        needs_liveness_resolve = False
        with self.read_connection() as db:
            registered = db.execute(
                "SELECT check_id, last_checked_at FROM watchdog_checks "
                "WHERE profile=? AND synthetic=0 ORDER BY check_id ASC",
                (profile,),
            ).fetchall()
            if not registered:
                summary = self._compute_systems_summary(db, profile)
                return {
                    "ok": True,
                    "stale_check_ids": [],
                    "alert_item": None,
                    "retract_push_ids": [],
                    "systems_summary": summary,
                }
            stale = [r for r in registered if (now - float(r["last_checked_at"])) > max_silence]
            stale_ids = [r["check_id"] for r in stale]
            if not stale:
                liveness_row = db.execute(
                    "SELECT ok FROM watchdog_checks WHERE profile=? AND check_id=?",
                    (profile, WATCHDOG_LIVENESS_CHECK_ID),
                ).fetchone()
                if liveness_row is None or liveness_row["ok"]:
                    summary = self._compute_systems_summary(db, profile)
                    return {
                        "ok": True,
                        "stale_check_ids": [],
                        "alert_item": None,
                        "retract_push_ids": [],
                        "systems_summary": summary,
                    }
                needs_liveness_resolve = True
                result = None
            else:
                oldest_silence = max(now - float(r["last_checked_at"]) for r in stale)
                result = None

        if needs_liveness_resolve:
            with self.connection() as db:
                retracted = self._resolve_liveness_in_tx(db, profile, now)
                summary = self._compute_systems_summary(db, profile)
                result = {
                    "ok": True,
                    "stale_check_ids": [],
                    "alert_item": None,
                    "retract_push_ids": retracted,
                    "systems_summary": summary,
                }

        if result is not None:
            if result["retract_push_ids"]:
                _notify_inbox_change(profile)
                self._emit_retraction_push(
                    profile,
                    item_id=f"{WATCHDOG_ITEM_PREFIX}{WATCHDOG_LIVENESS_CHECK_ID}",
                    watchdog_id=WATCHDOG_LIVENESS_CHECK_ID,
                    retract_push_ids=result["retract_push_ids"],
                    reason="resolved",
                )
            return result

        # Synthesize/update the watchdog_liveness fix item outside the prior transaction.
        title = _format_silence_title(max_silence)
        mins = int(oldest_silence // 60)
        preview_ids = ", ".join(stale_ids[:5])
        if len(stale_ids) > 5:
            preview_ids += f" (+{len(stale_ids) - 5} more)"
        subtitle = f"Silent watchdogs ({mins}m since last report): {preview_ids}"
        report = self.report_watchdog_check(
            profile,
            WATCHDOG_LIVENESS_CHECK_ID,
            False,
            title=title,
            subtitle=subtitle,
            blocking=True,
            tier="time_sensitive",
            metric_value=round(oldest_silence, 1),
            metric_threshold=max_silence,
            fix_label="Check Watchdogs",
            fix_action="watchdog:inspect_liveness",
            synthetic=True,
        )
        return {
            "ok": True,
            "stale_check_ids": stale_ids,
            "alert_item": report["item"],
            "retract_push_ids": report["retract_push_ids"],
            "systems_summary": report["systems_summary"],
        }

    # ── Saige / Draft Approval 5-Second Send-Hold + Auto-Done + Undo ───────

    def approve_item(
        self,
        profile: str,
        item_id: str,
        *,
        hold_seconds: float | None = None,
        edited_draft: str | None = None,
        option_label: str | None = None,
    ) -> dict[str, Any]:
        """Approve a draft: enter 5s send-hold, mark done=True, and return undo_token."""
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        if hold_seconds is not None:
            hold_seconds = _finite_number(hold_seconds, "hold_seconds")
            if hold_seconds < 0 or hold_seconds > MAX_HOLD_SECONDS:
                raise UnifiedInboxError("hold_seconds out of bounds")

        cleaned_edited_draft: str | None = None
        if edited_draft is not None:
            cleaned = _validate_text(edited_draft, "edited_draft", allow_empty=True).strip()
            if cleaned:
                cleaned_edited_draft = cleaned

        cleaned_option_label: str | None = None
        if option_label is not None:
            cleaned_opt = _validate_text(option_label, "option_label", allow_empty=True, max_len=200).strip()
            if cleaned_opt:
                cleaned_option_label = cleaned_opt

        now = float(self.clock())
        with self.connection() as db:
            row = self._fetch_row(db, profile, item_id)
            if row is None:
                raise UnifiedInboxNotFound("Inbox item not found")
            if row["kind"] != "approve":
                raise UnifiedInboxConflict("Only approval items can be approved")
            payload = _json_loads(row["payload_json"]) or {}
            approval = dict(payload.get("approval") or {})
            state = row["approval_state"] or approval.get("state") or "pending"
            if state == "holding":
                raise UnifiedInboxConflict("Approval is already in send-hold")
            if state == "sent":
                raise UnifiedInboxConflict("Approval has already been sent")
            if state == "approved":
                raise UnifiedInboxConflict("Approval has already been approved")
            if state == "dismissed":
                raise UnifiedInboxConflict("Approval was dismissed")
            if state not in ("pending", "undone"):
                raise UnifiedInboxConflict(f"Cannot approve item in state {state!r}")

            effective_hold = float(
                hold_seconds if hold_seconds is not None else approval.get("hold_seconds", DEFAULT_HOLD_SECONDS)
            )
            undo_token = secrets.token_urlsafe(24)
            hold_until = now + effective_hold
            if cleaned_edited_draft is not None:
                approval["edited_draft"] = cleaned_edited_draft
            if cleaned_option_label is not None:
                approval["option_label"] = cleaned_option_label
            approval["hold_seconds"] = effective_hold
            approval["state"] = "holding"
            payload["approval"] = approval

            db.execute(
                """
                UPDATE inbox_items
                SET done=1, unread=0, updated_at=?, snoozed_until=NULL,
                    payload_json=?, approval_state='holding', undo_token=?, hold_until=?, dispatch_error=NULL
                WHERE profile=? AND id=?
                """,
                (now, _json_dumps(payload), undo_token, hold_until, profile, item_id),
            )
            updated = self._fetch_row(db, profile, item_id)
            item = self._row_to_item(updated, now=now)

        if effective_hold == 0:
            finalized = self._finalize_single_hold(profile, item_id, expected_token=undo_token)
            if finalized is not None:
                item = finalized
        else:
            self._schedule_timer(profile, item_id, undo_token, effective_hold)
        _notify_inbox_change(profile)
        return {
            "ok": True,
            "item": item,
            "undo_token": undo_token,
            "hold_until": hold_until,
            "hold_seconds": effective_hold,
        }

    def undo_approve(self, profile: str, item_id: str, undo_token: str) -> dict[str, Any]:
        """Cancel a holding approval within its hold window and restore pending + done=False."""
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        if not isinstance(undo_token, str) or not undo_token:
            raise UnifiedInboxError("undo_token required")

        now = float(self.clock())
        with self.connection() as db:
            row = self._fetch_row(db, profile, item_id)
            if row is None:
                raise UnifiedInboxNotFound("Inbox item not found")
            if row["kind"] != "approve":
                raise UnifiedInboxConflict("Only approval items support undo")
            state = row["approval_state"]
            if state != "holding":
                raise UnifiedInboxConflict("Approval is not in an active hold window")
            stored_token = row["undo_token"] or ""
            if not hmac.compare_digest(stored_token, undo_token):
                raise UnifiedInboxConflict("Invalid undo_token")
            hold_until = float(row["hold_until"] or 0.0)
            if now > hold_until:
                raise UnifiedInboxConflict("Hold window has already expired")

            payload = _json_loads(row["payload_json"]) or {}
            approval = dict(payload.get("approval") or {})
            approval["state"] = "pending"
            approval.pop("undo_token", None)
            approval.pop("hold_until", None)
            payload["approval"] = approval

            db.execute(
                """
                UPDATE inbox_items
                SET done=0, unread=1, updated_at=?, payload_json=?,
                    approval_state='pending', undo_token=NULL, hold_until=NULL
                WHERE profile=? AND id=?
                """,
                (now, _json_dumps(payload), profile, item_id),
            )
            updated = self._fetch_row(db, profile, item_id)
            item = self._row_to_item(updated, now=now)

        # Cancel hold timer only after undo has been validated and committed so a wrong or
        # expired undo attempt never strands an active hold item.
        self._cancel_timer(profile, item_id)
        _notify_inbox_change(profile)
        return {"ok": True, "undone": True, "state": "pending", "item": item}

    def _finalize_single_hold(
        self,
        profile: str,
        item_id: str,
        *,
        expected_token: str | None = None,
    ) -> dict[str, Any] | None:
        now = float(self.clock())
        claimed_item: dict[str, Any] | None = None
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            if row is None or row["approval_state"] != "holding":
                return None
            if expected_token is not None and not hmac.compare_digest(row["undo_token"] or "", expected_token):
                return None
            hold_until = float(row["hold_until"] or 0.0)
            if now < hold_until:
                return None
            payload = _json_loads(row["payload_json"]) or {}
            approval = dict(payload.get("approval") or {})
            # Transition atomically to "approved" first; only promote to "sent" if a real
            # dispatch callback is registered and succeeds.
            approval["state"] = "approved"
            approval.pop("undo_token", None)
            approval.pop("hold_until", None)
            payload["approval"] = approval
            cur = db.execute(
                """
                UPDATE inbox_items
                SET done=1, unread=0, updated_at=?, payload_json=?,
                    approval_state='approved', undo_token=NULL, hold_until=NULL, dispatch_error=NULL
                WHERE profile=? AND id=? AND approval_state='holding'
                """,
                (now, _json_dumps(payload), profile, item_id),
            )
            if cur.rowcount != 1:
                return None
            updated = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            claimed_item = self._row_to_item(updated, now=now)

        self._cancel_timer(profile, item_id)
        if claimed_item is not None and self._dispatch_callback is not None:
            try:
                self._dispatch_callback(claimed_item)
            except Exception as exc:  # health: allow BLE001 -- never double-send or crash on dispatch callback failure
                logger.warning("Approval dispatch callback error for %s/%s: %s", profile, item_id, type(exc).__name__)
                with self.connection() as db:
                    db.execute(
                        "UPDATE inbox_items SET dispatch_error=? WHERE profile=? AND id=?",
                        (type(exc).__name__, profile, item_id),
                    )
                    updated = db.execute(
                        "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                        (profile, item_id),
                    ).fetchone()
                    if updated is not None:
                        claimed_item = self._row_to_item(updated, now=float(self.clock()))
            else:
                sent_at = float(self.clock())
                with self.connection() as db:
                    row2 = db.execute(
                        "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                        (profile, item_id),
                    ).fetchone()
                    if row2 is not None and row2["approval_state"] == "approved":
                        payload2 = _json_loads(row2["payload_json"]) or {}
                        approval2 = dict(payload2.get("approval") or {})
                        approval2["state"] = "sent"
                        payload2["approval"] = approval2
                        db.execute(
                            """
                            UPDATE inbox_items
                            SET updated_at=?, payload_json=?, approval_state='sent', dispatch_error=NULL
                            WHERE profile=? AND id=? AND approval_state='approved'
                            """,
                            (sent_at, _json_dumps(payload2), profile, item_id),
                        )
                        updated2 = db.execute(
                            "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                            (profile, item_id),
                        ).fetchone()
                        if updated2 is not None:
                            claimed_item = self._row_to_item(updated2, now=sent_at)
        if claimed_item is not None:
            _notify_inbox_change(profile)
        return claimed_item

    def flush_due_holds(self, profile: str | None = None) -> list[dict[str, Any]]:
        """Finalize any holding approvals whose hold window has elapsed and invoke dispatch."""
        if profile is not None:
            profile = _validate_profile(profile)
        now = float(self.clock())
        with self.read_connection() as db:
            if profile is not None:
                due = db.execute(
                    "SELECT profile, id, undo_token FROM inbox_items "
                    "WHERE profile=? AND approval_state='holding' AND hold_until <= ?",
                    (profile, now),
                ).fetchall()
            else:
                due = db.execute(
                    "SELECT profile, id, undo_token FROM inbox_items "
                    "WHERE approval_state='holding' AND hold_until <= ?",
                    (now,),
                ).fetchall()
        if not due:
            return []
        finalized: list[dict[str, Any]] = []
        for row in due:
            item = self._finalize_single_hold(row["profile"], row["id"], expected_token=row["undo_token"])
            if item is not None:
                finalized.append(item)
        return finalized

    # ── Dismiss / Done / Bulk Done / Snooze / Mark Read ────────────────────

    def _clear_item_in_tx(
        self,
        db: sqlite3.Connection,
        profile: str,
        item_id: str,
        now: float,
        *,
        reason: str,
        dismiss_reason: str | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Mark an item done/dismissed WITHOUT EVER dispatching an approval draft."""
        retracted: list[str] = []
        if item_id.startswith(CRON_ITEM_PREFIX):
            session_id = item_id[len(CRON_ITEM_PREFIX):]
            if not session_id:
                raise UnifiedInboxNotFound("Cron session item not found")
            db.execute(
                """
                INSERT INTO cron_overlays(profile, session_id, done, unread, snoozed_until, updated_at)
                VALUES (?, ?, 1, 0, NULL, ?)
                ON CONFLICT(profile, session_id) DO UPDATE SET
                    done=1, unread=0, snoozed_until=NULL, updated_at=excluded.updated_at
                """,
                (profile, session_id, now),
            )
            return None, retracted

        row = self._fetch_row(db, profile, item_id)
        if row is None:
            raise UnifiedInboxNotFound(f"Inbox item not found: {item_id}")

        payload = _json_loads(row["payload_json"]) or {}
        approval_state = row["approval_state"]
        if row["kind"] == "approve":
            # Strictly clear without sending; cancel any in-flight hold if present.
            approval = dict(payload.get("approval") or {})
            if approval_state not in ("sent", "approved"):
                approval["state"] = "dismissed"
                approval.pop("undo_token", None)
                approval.pop("hold_until", None)
                if dismiss_reason is not None:
                    approval["dismiss_reason"] = dismiss_reason
                payload["approval"] = approval
                approval_state = "dismissed"
            db.execute(
                """
                UPDATE inbox_items
                SET done=1, unread=0, snoozed_until=NULL, updated_at=?,
                    payload_json=?, approval_state=?, undo_token=NULL, hold_until=NULL
                WHERE profile=? AND id=?
                """,
                (now, _json_dumps(payload), approval_state, profile, item_id),
            )
        else:
            db.execute(
                "UPDATE inbox_items SET done=1, unread=0, snoozed_until=NULL, updated_at=? WHERE profile=? AND id=?",
                (now, profile, item_id),
            )
            if row["source"] == "watchdog" and item_id.startswith(WATCHDOG_ITEM_PREFIX):
                check_id = item_id[len(WATCHDOG_ITEM_PREFIX):]
                wd_row = db.execute(
                    "SELECT active_push_id FROM watchdog_checks WHERE profile=? AND check_id=?",
                    (profile, check_id),
                ).fetchone()
                if wd_row is not None and wd_row["active_push_id"]:
                    self._record_retraction(db, profile, wd_row["active_push_id"], item_id, check_id, reason, now)
                    retracted.append(wd_row["active_push_id"])
                    db.execute(
                        "UPDATE watchdog_checks SET active_push_id=NULL WHERE profile=? AND check_id=?",
                        (profile, check_id),
                    )

        updated = self._fetch_row(db, profile, item_id)
        summary = self._compute_systems_summary(db, profile) if row["source"] == "watchdog" else None
        return self._row_to_item(updated, summary=summary, now=now), retracted

    def dismiss_item(self, profile: str, item_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """Dismiss an item without ever dispatching an approval draft.

        ``reason="discarded"`` records what Danny did with the draft as ``approval.dismiss_reason``. An already
        approved or sent draft keeps its state and gets no reason; ``undo_done`` removes it.
        """
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        if reason is not None and (not isinstance(reason, str) or reason not in VALID_DISMISS_REASONS):
            raise UnifiedInboxError(f"Unsupported dismiss reason: {reason!r}")
        now = float(self.clock())
        self._cancel_timer(profile, item_id)
        with self.connection() as db:
            item, retracted = self._clear_item_in_tx(
                db, profile, item_id, now, reason="dismissed", dismiss_reason=reason
            )
            if reason is not None and (item is None or item["kind"] != "approve"):
                raise UnifiedInboxError("Only approval items take a dismiss reason")
        _notify_inbox_change(profile)
        if retracted:
            wd_id = item_id[len(WATCHDOG_ITEM_PREFIX):] if item_id.startswith(WATCHDOG_ITEM_PREFIX) else None
            self._emit_retraction_push(
                profile,
                item_id=item_id,
                watchdog_id=wd_id,
                retract_push_ids=retracted,
                reason="dismissed",
            )
        return {"ok": True, "item_id": item_id, "item": item, "retract_push_ids": retracted}

    def bulk_done(self, profile: str, item_ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
        """Mark multiple items done; NEVER dispatches/sends any approval draft."""
        profile = _validate_profile(profile)
        if not isinstance(item_ids, (list, tuple)) or not item_ids:
            raise UnifiedInboxError("item_ids must be a non-empty list")
        if len(item_ids) > MAX_LIST_LIMIT:
            raise UnifiedInboxError("Too many item_ids")
        cleaned = list(dict.fromkeys(_validate_id(i, "item_id") for i in item_ids))
        for item_id in cleaned:
            self._cancel_timer(profile, item_id)
        now = float(self.clock())
        updated_ids: list[str] = []
        items: list[dict[str, Any]] = []
        retracted: list[str] = []
        retracted_by_item: list[tuple[str, list[str]]] = []
        with self.connection() as db:
            for item_id in cleaned:
                item, item_retracted = self._clear_item_in_tx(db, profile, item_id, now, reason="done")
                updated_ids.append(item_id)
                if item is not None:
                    items.append(item)
                if item_retracted:
                    retracted.extend(item_retracted)
                    retracted_by_item.append((item_id, item_retracted))
        _notify_inbox_change(profile)
        for rec_item_id, rec_ids in retracted_by_item:
            wd_id = rec_item_id[len(WATCHDOG_ITEM_PREFIX):] if rec_item_id.startswith(WATCHDOG_ITEM_PREFIX) else None
            self._emit_retraction_push(
                profile,
                item_id=rec_item_id,
                watchdog_id=wd_id,
                retract_push_ids=rec_ids,
                reason="done",
            )
        return {
            "ok": True,
            "updated_ids": updated_ids,
            "items": items,
            "retract_push_ids": retracted,
        }

    def undo_done(self, profile: str, item_ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
        """Restore items previously marked done/dismissed (never mutating sent/holding approvals)."""
        profile = _validate_profile(profile)
        if not isinstance(item_ids, (list, tuple)) or not item_ids:
            raise UnifiedInboxError("item_ids must be a non-empty list")
        if len(item_ids) > MAX_LIST_LIMIT:
            raise UnifiedInboxError("Too many item_ids")
        cleaned = list(dict.fromkeys(_validate_id(i, "item_id") for i in item_ids))
        now = float(self.clock())
        restored_ids: list[str] = []
        items: list[dict[str, Any]] = []
        with self.connection() as db:
            for item_id in cleaned:
                if item_id.startswith(CRON_ITEM_PREFIX):
                    session_id = item_id[len(CRON_ITEM_PREFIX):]
                    if not session_id:
                        raise UnifiedInboxNotFound("Cron session item not found")
                    db.execute(
                        """
                        INSERT INTO cron_overlays(profile, session_id, done, unread, snoozed_until, updated_at)
                        VALUES (?, ?, 0, 1, NULL, ?)
                        ON CONFLICT(profile, session_id) DO UPDATE SET
                            done=0, snoozed_until=NULL, updated_at=excluded.updated_at
                        """,
                        (profile, session_id, now),
                    )
                    restored_ids.append(item_id)
                    continue

                row = self._fetch_row(db, profile, item_id)
                if row is None:
                    raise UnifiedInboxNotFound("Inbox item not found")
                if row["kind"] == "approve" and row["approval_state"] in ("holding", "approved", "sent"):
                    raise UnifiedInboxConflict("Cannot undo done on an already approved item")

                if row["kind"] == "approve":
                    payload = _json_loads(row["payload_json"]) or {}
                    approval = dict(payload.get("approval") or {})
                    approval["state"] = "pending"
                    approval.pop("dismiss_reason", None)
                    payload["approval"] = approval
                    db.execute(
                        """
                        UPDATE inbox_items
                        SET done=0, unread=1, snoozed_until=NULL, updated_at=?,
                            payload_json=?, approval_state='pending'
                        WHERE profile=? AND id=?
                        """,
                        (now, _json_dumps(payload), profile, item_id),
                    )
                else:
                    db.execute(
                        "UPDATE inbox_items SET done=0, snoozed_until=NULL, updated_at=? WHERE profile=? AND id=?",
                        (now, profile, item_id),
                    )
                updated = self._fetch_row(db, profile, item_id)
                restored_ids.append(item_id)
                if updated is not None:
                    summary = self._compute_systems_summary(db, profile) if updated["source"] == "watchdog" else None
                    items.append(self._row_to_item(updated, summary=summary, now=now))
        _notify_inbox_change(profile)
        return {"ok": True, "undone": True, "restored_ids": restored_ids, "items": items}

    def undo_snooze(self, profile: str, item_id: str) -> dict[str, Any]:
        """Clear an active snooze on an inbox or cron item."""
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        now = float(self.clock())
        with self.connection() as db:
            if item_id.startswith(CRON_ITEM_PREFIX):
                session_id = item_id[len(CRON_ITEM_PREFIX):]
                if not session_id:
                    raise UnifiedInboxNotFound("Cron session item not found")
                db.execute(
                    """
                    INSERT INTO cron_overlays(profile, session_id, done, unread, snoozed_until, updated_at)
                    VALUES (?, ?, 0, NULL, NULL, ?)
                    ON CONFLICT(profile, session_id) DO UPDATE SET
                        snoozed_until=NULL, updated_at=excluded.updated_at
                    """,
                    (profile, session_id, now),
                )
                item = None
            else:
                row = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                if row is None:
                    raise UnifiedInboxNotFound("Inbox item not found")
                db.execute(
                    "UPDATE inbox_items SET snoozed_until=NULL, updated_at=? WHERE profile=? AND id=?",
                    (now, profile, item_id),
                )
                updated = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                summary = self._compute_systems_summary(db, profile) if updated["source"] == "watchdog" else None
                item = self._row_to_item(updated, summary=summary, now=now)
        _notify_inbox_change(profile)
        return {"ok": True, "undone": True, "item_id": item_id, "item": item}

    def snooze_item(
        self,
        profile: str,
        item_id: str,
        *,
        snoozed_until: float | None = None,
        snooze_seconds: float | None = None,
    ) -> dict[str, Any]:
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        now = float(self.clock())
        if snoozed_until is not None:
            target = _finite_number(snoozed_until, "snoozed_until")
        elif snooze_seconds is not None:
            delta = _finite_number(snooze_seconds, "snooze_seconds")
            if delta <= 0:
                raise UnifiedInboxError("snooze_seconds must be positive")
            target = now + delta
        else:
            raise UnifiedInboxError("snoozed_until or snooze_seconds required")
        if target <= now:
            raise UnifiedInboxError("snoozed_until must be in the future")

        with self.connection() as db:
            if item_id.startswith(CRON_ITEM_PREFIX):
                session_id = item_id[len(CRON_ITEM_PREFIX):]
                if not session_id:
                    raise UnifiedInboxNotFound("Cron session item not found")
                db.execute(
                    """
                    INSERT INTO cron_overlays(profile, session_id, done, unread, snoozed_until, updated_at)
                    VALUES (?, ?, 0, NULL, ?, ?)
                    ON CONFLICT(profile, session_id) DO UPDATE SET
                        done=0, snoozed_until=excluded.snoozed_until, updated_at=excluded.updated_at
                    """,
                    (profile, session_id, target, now),
                )
                item = None
            else:
                row = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                if row is None:
                    raise UnifiedInboxNotFound("Inbox item not found")
                db.execute(
                    "UPDATE inbox_items SET snoozed_until=?, updated_at=? WHERE profile=? AND id=?",
                    (target, now, profile, item_id),
                )
                updated = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                summary = self._compute_systems_summary(db, profile) if row["source"] == "watchdog" else None
                item = self._row_to_item(updated, summary=summary, now=now)

        _notify_inbox_change(profile)
        return {"ok": True, "item_id": item_id, "snoozed_until": target, "item": item}

    def mark_read(self, profile: str, item_id: str, *, read: bool = True) -> dict[str, Any]:
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        if not isinstance(read, bool):
            raise UnifiedInboxError("read must be a boolean")
        now = float(self.clock())
        with self.connection() as db:
            if item_id.startswith(CRON_ITEM_PREFIX):
                session_id = item_id[len(CRON_ITEM_PREFIX):]
                db.execute(
                    """
                    INSERT INTO cron_overlays(profile, session_id, done, unread, snoozed_until, updated_at)
                    VALUES (?, ?, NULL, ?, NULL, ?)
                    ON CONFLICT(profile, session_id) DO UPDATE SET
                        unread=excluded.unread, updated_at=excluded.updated_at
                    """,
                    (profile, session_id, 0 if read else 1, now),
                )
                return {"ok": True, "item_id": item_id, "unread": not read, "item": None}
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            if row is None:
                raise UnifiedInboxNotFound("Inbox item not found")
            db.execute(
                "UPDATE inbox_items SET unread=?, updated_at=? WHERE profile=? AND id=?",
                (0 if read else 1, now, profile, item_id),
            )
            updated = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            summary = self._compute_systems_summary(db, profile) if row["source"] == "watchdog" else None
            item = self._row_to_item(updated, summary=summary, now=now)
        _notify_inbox_change(profile)
        return {"ok": True, "item_id": item_id, "unread": not read, "item": item}

    def reply_item(
        self,
        profile: str,
        item_id: str,
        text: str,
        *,
        state_db_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Record a reply on a Cron Inbox or native item and mark it read & done.

        Never writes to the owning profile's ``state.db`` (read-only safety) and never
        requires an active gateway socket.
        """
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        if not isinstance(text, str) or "\x00" in text:
            raise UnifiedInboxError("Invalid reply text")
        cleaned_text = text.strip()
        if not cleaned_text:
            raise UnifiedInboxError("Reply text required")
        if len(cleaned_text) > MAX_REPLY_TEXT_LEN:
            raise UnifiedInboxError(f"Reply text exceeds {MAX_REPLY_TEXT_LEN} characters")

        now = float(self.clock())
        if item_id.startswith(CRON_ITEM_PREFIX):
            session_id = item_id[len(CRON_ITEM_PREFIX):]
            if not session_id:
                raise UnifiedInboxNotFound("Cron session item not found")
            existing_cron = next(
                (it for it in self.project_cron_inbox(profile, state_db_path=state_db_path) if it["id"] == item_id),
                None,
            )
            if existing_cron is None:
                raise UnifiedInboxNotFound(f"Inbox item not found: {item_id}")
            with self.connection() as db:
                db.execute(
                    """
                    INSERT INTO cron_overlays(
                        profile, session_id, done, unread, snoozed_until, updated_at, reply_text, replied_at
                    )
                    VALUES (?, ?, 1, 0, NULL, ?, ?, ?)
                    ON CONFLICT(profile, session_id) DO UPDATE SET
                        done=1,
                        unread=0,
                        snoozed_until=NULL,
                        updated_at=excluded.updated_at,
                        reply_text=excluded.reply_text,
                        replied_at=excluded.replied_at
                    """,
                    (profile, session_id, now, cleaned_text, now),
                )
            item = self.get_item(profile, item_id, state_db_path=state_db_path)
            _notify_inbox_change(profile)
            return {
                "ok": True,
                "item_id": item_id,
                "session_id": session_id,
                "text": cleaned_text,
                "state": "replied",
                "item": item,
            }

        session_id: str | None = None
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            if row is None:
                raise UnifiedInboxNotFound(f"Inbox item not found: {item_id}")
            payload = _json_loads(row["payload_json"])
            if not isinstance(payload, dict):
                payload = {}
            scheduled = payload.get("scheduled")
            if isinstance(scheduled, dict) and isinstance(scheduled.get("session_id"), str) and scheduled["session_id"].strip():
                session_id = scheduled["session_id"].strip()
            elif isinstance(payload.get("session_id"), str) and payload["session_id"].strip():
                session_id = payload["session_id"].strip()

            reply_entry: dict[str, Any] = {
                "text": cleaned_text,
                "replied_at": now,
                "state": "replied",
            }
            if session_id:
                reply_entry["session_id"] = session_id
            replies = payload.get("replies")
            history = list(replies) if isinstance(replies, list) else []
            history.append(reply_entry)
            payload["reply"] = reply_entry
            payload["replies"] = history[-20:]

            db.execute(
                """
                UPDATE inbox_items
                SET done=1, unread=0, snoozed_until=NULL, updated_at=?, payload_json=?
                WHERE profile=? AND id=?
                """,
                (now, _json_dumps(payload), profile, item_id),
            )
            updated = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            summary = self._compute_systems_summary(db, profile) if row["source"] == "watchdog" else None
            item = self._row_to_item(updated, summary=summary, now=now)

        _notify_inbox_change(profile)
        result: dict[str, Any] = {
            "ok": True,
            "item_id": item_id,
            "text": cleaned_text,
            "state": "replied",
            "item": item,
        }
        if session_id:
            result["session_id"] = session_id
        return result

    def fix_item(
        self,
        profile: str,
        item_id: str,
        action: str | None = None,
        *,
        collector_script: Path | str | None = None,
        collector_timeout: float = DEFAULT_WATCHDOG_COLLECTOR_TIMEOUT,
    ) -> dict[str, Any]:
        """Execute a safe fix action or return an honest handoff for a watchdog/fix item.

        For ``rerun`` on a known watchdog item, runs the watchdog collector script if present
        (with a bounded timeout) and re-reads actual watchdog status without ever faking
        resolution. For ``sign_in``, ``free_up``, ``open_thread``, or custom actions, returns
        ``resolved=False`` with ``handoff="open_thread"``.
        """
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        now = float(self.clock())

        with self.read_connection() as db:
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            if row is None:
                raise UnifiedInboxNotFound(f"Inbox item not found: {item_id}")
            payload = _json_loads(row["payload_json"])
            if not isinstance(payload, dict):
                payload = {}
            watchdog_payload = payload.get("watchdog") if isinstance(payload.get("watchdog"), dict) else None
            check_id: str | None = None
            if watchdog_payload and isinstance(watchdog_payload.get("check_id"), str) and watchdog_payload["check_id"].strip():
                check_id = watchdog_payload["check_id"].strip()
            elif item_id.startswith(WATCHDOG_ITEM_PREFIX):
                candidate = item_id[len(WATCHDOG_ITEM_PREFIX):].strip()
                if candidate:
                    check_id = candidate

            if action is not None:
                effective_action = _validate_text(action, "action", allow_empty=False, max_len=200)
            elif watchdog_payload and isinstance(watchdog_payload.get("fix_action"), str) and watchdog_payload["fix_action"].strip():
                effective_action = _validate_text(watchdog_payload["fix_action"], "action", allow_empty=False, max_len=200)
            else:
                raise UnifiedInboxError("action required")

            wd_row = (
                db.execute(
                    "SELECT * FROM watchdog_checks WHERE profile=? AND check_id=?",
                    (profile, check_id),
                ).fetchone()
                if check_id is not None
                else None
            )
            is_known_watchdog = bool(wd_row is not None or watchdog_payload is not None or row["source"] == "watchdog")
            summary = self._compute_systems_summary(db, profile)
            current_item = self._row_to_item(row, summary=summary if is_known_watchdog else None, now=now)

        if effective_action == "rerun" and is_known_watchdog:
            script_path = Path(collector_script) if collector_script is not None else WATCHDOG_COLLECTOR_PATH
            collector_ran = False
            if script_path.is_file():
                try:
                    subprocess.run(
                        [sys.executable, str(script_path)],
                        capture_output=True,
                        text=True,
                        timeout=collector_timeout,
                        check=False,
                    )
                    collector_ran = True
                except (subprocess.TimeoutExpired, OSError) as exc:
                    logger.warning("Watchdog collector rerun failed for %s/%s: %s", profile, item_id, type(exc).__name__)

            after_now = float(self.clock())
            with self.read_connection() as db:
                updated_summary = self._compute_systems_summary(db, profile)
                updated_wd = (
                    db.execute(
                        "SELECT ok FROM watchdog_checks WHERE profile=? AND check_id=?",
                        (profile, check_id),
                    ).fetchone()
                    if check_id is not None
                    else None
                )
                updated_row = db.execute(
                    "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                    (profile, item_id),
                ).fetchone()
                updated_item = (
                    self._row_to_item(updated_row, summary=updated_summary, now=after_now)
                    if updated_row is not None
                    else None
                )

            if updated_wd is not None:
                resolved = bool(updated_wd["ok"])
            elif updated_item is not None:
                wd_after = updated_item.get("watchdog") if isinstance(updated_item.get("watchdog"), dict) else {}
                resolved = bool(updated_item["done"] or wd_after.get("status") == "resolved")
            else:
                resolved = False

            if collector_ran:
                _notify_inbox_change(profile)

            return {
                "ok": True,
                "item_id": item_id,
                "action": effective_action,
                "resolved": resolved,
                "collector_ran": collector_ran,
                "systems_summary": updated_summary,
                "item": updated_item,
            }

        return {
            "ok": True,
            "item_id": item_id,
            "action": effective_action,
            "resolved": False,
            "handoff": "open_thread",
            "systems_summary": summary,
            "item": current_item,
        }

    def get_item(self, profile: str, item_id: str, *, state_db_path: Path | str | None = None) -> dict[str, Any] | None:
        profile = _validate_profile(profile)
        item_id = _validate_id(item_id, "item_id")
        self.flush_due_holds(profile)
        now = float(self.clock())
        if item_id.startswith(CRON_ITEM_PREFIX):
            projected = self.project_cron_inbox(profile, state_db_path=state_db_path)
            return next((it for it in projected if it["id"] == item_id), None)
        with self.read_connection() as db:
            row = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? AND id=?",
                (profile, item_id),
            ).fetchone()
            if row is None:
                return None
            summary = self._compute_systems_summary(db, profile) if row["source"] == "watchdog" else None
            return self._row_to_item(row, summary=summary, now=now)

    def recent_retractions(
        self,
        profile: str,
        *,
        since: float | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        profile = _validate_profile(profile)
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        with self.read_connection() as db:
            if since is not None:
                rows = db.execute(
                    "SELECT push_id, item_id, check_id, reason, created_at FROM push_retractions "
                    "WHERE profile=? AND created_at >= ? ORDER BY id DESC LIMIT ?",
                    (profile, float(since), bounded),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT push_id, item_id, check_id, reason, created_at FROM push_retractions "
                    "WHERE profile=? ORDER BY id DESC LIMIT ?",
                    (profile, bounded),
                ).fetchall()
        return [
            {
                "push_id": r["push_id"],
                "item_id": r["item_id"],
                "check_id": r["check_id"],
                "reason": r["reason"],
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    # ── Read-Only Bridge: Hermes v0.23.6 Cron Inbox (state.db) ─────────────

    def project_cron_inbox(
        self,
        profile: str,
        *,
        state_db_path: Path | str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Project ``cron_inbox``-marked sessions from the owning profile's ``state.db`` (read-only)."""
        profile = _validate_profile(profile)
        db_path = Path(state_db_path) if state_db_path is not None else _profile_state_db_path(profile)
        if not db_path.is_file():
            return []

        now = float(self.clock())
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        resolved_db_path = db_path.resolve()
        resolved_key = str(resolved_db_path)
        fallback_key = (profile, resolved_key, bounded)

        overlays: dict[str, sqlite3.Row] = {}
        with self.read_connection() as inbox_db:
            for ov in inbox_db.execute(
                "SELECT session_id, done, unread, snoozed_until, updated_at, reply_text, replied_at "
                "FROM cron_overlays WHERE profile=?",
                (profile,),
            ).fetchall():
                overlays[ov["session_id"]] = ov

        # Lightweight TTL cache in production mode (bypass when state_db_path is explicitly passed
        # or timers are disabled so unit tests stay 100% deterministic). Overlays are still applied
        # fresh above on every call. Include the WAL file stat so WAL commits invalidate immediately.
        use_ttl_cache = bool(self._use_timers and state_db_path is None)
        cache_key: tuple[str, str, int, int, int, int, int] | None = None
        rows: list[dict[str, Any]] | None = None
        if use_ttl_cache:
            try:
                st = resolved_db_path.stat()
            except OSError:
                return []
            wal_path = Path(f"{resolved_key}-wal")
            try:
                wal_st = wal_path.stat()
                wal_mtime_ns, wal_size = wal_st.st_mtime_ns, wal_st.st_size
            except OSError:
                wal_mtime_ns, wal_size = 0, 0
            cache_key = (profile, resolved_key, st.st_mtime_ns, st.st_size, wal_mtime_ns, wal_size, bounded)
            mono_now = time.monotonic()
            with self._cron_cache_lock:
                cached = self._cron_cache.get(cache_key)
                if cached is not None and (mono_now - cached[0]) <= DEFAULT_CRON_CACHE_TTL_SECONDS:
                    rows = cached[1]

        if rows is None:
            # Open state.db strictly read-only with bounded busy timeout; never migrate or acquire write locks.
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    read_only_db_uri(db_path),
                    uri=True,
                    timeout=DEFAULT_STATE_DB_TIMEOUT_SECONDS,
                )
                conn.execute("PRAGMA busy_timeout=1500")
                conn.execute("PRAGMA query_only=ON")
                conn.row_factory = sqlite3.Row
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
                if "id" not in cols or "model_config" not in cols:
                    return []

                def col_or(name: str, fallback: str) -> str:
                    return name if name in cols else f"{fallback} AS {name}"

                where_parts = [
                    f"json_extract((CASE WHEN json_valid(model_config) THEN model_config ELSE json_object() END), '$.{INBOX_MARKER}') IS NOT NULL"
                ]
                if "end_reason" in cols:
                    where_parts.append("COALESCE(end_reason, '') != 'compression'")
                if "hidden" in cols:
                    where_parts.append("COALESCE(hidden, 0) = 0")

                order_col = "started_at DESC" if "started_at" in cols else "rowid DESC"
                sql = (
                    "SELECT "
                    f"id, {col_or('title', 'NULL')}, model_config, "
                    f"{col_or('started_at', '0.0')}, {col_or('ended_at', 'NULL')}, "
                    f"{col_or('last_activity_at', 'NULL')}, {col_or('last_read_at', 'NULL')}, "
                    f"{col_or('archived', '0')} "
                    f"FROM sessions WHERE {' AND '.join(where_parts)} "
                    f"ORDER BY {order_col} LIMIT ?"
                )
                rows = [dict(r) for r in conn.execute(sql, (bounded,)).fetchall()]
            except sqlite3.OperationalError as exc:
                logger.warning(
                    "Read-only cron inbox projection busy/unavailable for %s (%s); returning cached fallback",
                    profile,
                    exc,
                )
                mono_now = time.monotonic()
                with self._cron_cache_lock:
                    fb = self._cron_last_rows.get(fallback_key)
                    if fb is not None and (mono_now - fb[0]) <= DEFAULT_CRON_FALLBACK_MAX_AGE_SECONDS:
                        rows = list(fb[1])
                    else:
                        rows = []
            except sqlite3.Error:
                logger.warning("Read-only cron inbox projection unavailable for %s", profile, exc_info=True)
                return []
            else:
                mono_now = time.monotonic()
                with self._cron_cache_lock:
                    if len(self._cron_last_rows) >= MAX_CRON_CACHE_ENTRIES:
                        self._cron_last_rows.clear()
                    self._cron_last_rows[fallback_key] = (mono_now, rows)
                    if cache_key is not None:
                        if len(self._cron_cache) >= MAX_CRON_CACHE_ENTRIES:
                            self._cron_cache.clear()
                        self._cron_cache[cache_key] = (mono_now, rows)
            finally:
                if conn is not None:
                    conn.close()

        items: list[dict[str, Any]] = []
        for row in rows:
            cfg = _json_loads(row["model_config"])
            if not isinstance(cfg, dict):
                continue
            marker = cfg.get(INBOX_MARKER)
            if not isinstance(marker, dict):
                continue
            session_id = str(row["id"])
            job_id = str(marker.get("job_id") or "")
            job_name = str(marker.get("job_name") or job_id or row["title"] or "Scheduled Run")
            preview = str(marker.get("preview") or "")
            started_at = float(row["started_at"] or 0.0)
            delivered_at = float(marker.get("delivered_at") or started_at or 0.0)
            ended_at = float(row["ended_at"]) if row["ended_at"] is not None else None
            last_activity = float(row["last_activity_at"]) if row["last_activity_at"] is not None else 0.0
            last_read = row["last_read_at"]
            continued = bool(cfg.get(CRON_CONTINUED_MARKER))
            running = ended_at is None and not continued
            last_active = max(started_at, delivered_at, ended_at or 0.0, last_activity)
            if continued:
                unread = last_read == 0
            else:
                unread = last_read is not None and last_active > float(last_read)
            done = bool(row["archived"])
            snoozed_until: float | None = None
            updated_at = max(delivered_at, started_at, ended_at or 0.0)

            ov = overlays.get(session_id)
            reply_info: dict[str, Any] | None = None
            if ov is not None:
                if ov["done"] is not None:
                    done = bool(ov["done"])
                if ov["unread"] is not None:
                    unread = bool(ov["unread"])
                if ov["snoozed_until"] is not None and float(ov["snoozed_until"]) > now:
                    snoozed_until = float(ov["snoozed_until"])
                updated_at = max(updated_at, float(ov["updated_at"]))
                if ov["reply_text"]:
                    reply_info = {
                        "text": ov["reply_text"],
                        "replied_at": float(ov["replied_at"]) if ov["replied_at"] is not None else float(ov["updated_at"]),
                        "state": "replied",
                        "session_id": session_id,
                    }

            raw_replies = marker.get("quick_replies")
            if isinstance(raw_replies, list) and all(isinstance(r, str) and r.strip() for r in raw_replies):
                quick_replies = [r.strip()[:120] for r in raw_replies[:6]]
            else:
                quick_replies = list(DEFAULT_QUICK_REPLIES)

            projected_item: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "id": f"{CRON_ITEM_PREFIX}{session_id}",
                "kind": "scheduled",
                "source": "cron",
                "folder_key": "scheduled",
                "folder_name": "Scheduled",
                "title": job_name,
                "subtitle": preview,
                "tier": "active",
                "created_at": started_at or delivered_at,
                "updated_at": updated_at,
                "unread": unread,
                "done": done,
                "snoozed_until": snoozed_until,
                "scheduled": {
                    "session_id": session_id,
                    "job_id": job_id,
                    "job_name": job_name,
                    "result_summary": preview,
                    "quick_replies": quick_replies,
                    "can_continue_in_place": not running,
                },
            }
            if reply_info is not None:
                projected_item["reply"] = reply_info
            items.append(projected_item)
        return items

    # ── Unified Inbox Projection ───────────────────────────────────────────

    def list_items(
        self,
        profile: str,
        *,
        state_db_path: Path | str | None = None,
        folder_key: str | None = None,
        kind: str | None = None,
        include_done: bool = False,
        include_snoozed: bool = False,
        limit: int = DEFAULT_LIST_LIMIT,
        check_liveness: bool = True,
        max_silence_seconds: float = DEFAULT_MAX_SILENCE_SECONDS,
    ) -> dict[str, Any]:
        profile = _validate_profile(profile)
        if kind is not None and kind not in VALID_KINDS:
            raise UnifiedInboxError(f"Unsupported kind filter: {kind!r}")
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))

        # Finalize any elapsed approval holds and run watchdog-of-watchdogs check.
        self.flush_due_holds(profile)
        if check_liveness:
            self.check_watchdog_liveness(profile, max_silence_seconds=max_silence_seconds)

        now = float(self.clock())
        with self.read_connection() as db:
            summary = self._compute_systems_summary(db, profile)
            rows = db.execute(
                "SELECT * FROM inbox_items WHERE profile=? ORDER BY updated_at DESC",
                (profile,),
            ).fetchall()
            native_items = [self._row_to_item(r, summary=summary, now=now) for r in rows]
            retractions = [
                r["push_id"]
                for r in db.execute(
                    "SELECT push_id FROM push_retractions WHERE profile=? ORDER BY id DESC LIMIT 100",
                    (profile,),
                ).fetchall()
            ]

        cron_items = self.project_cron_inbox(profile, state_db_path=state_db_path, limit=bounded)
        all_items = native_items + cron_items

        filtered: list[dict[str, Any]] = []
        for item in all_items:
            if not include_done and item["done"]:
                continue
            if not include_snoozed and item["snoozed_until"] is not None and item["snoozed_until"] > now:
                continue
            if folder_key is not None and item["folder_key"] != folder_key:
                continue
            if kind is not None and item["kind"] != kind:
                continue
            filtered.append(item)

        filtered.sort(
            key=lambda it: (
                _TIER_ORDER.get(it.get("tier", "active"), 1),
                -float(it.get("updated_at") or 0.0),
                -float(it.get("created_at") or 0.0),
                it["id"],
            )
        )
        page = filtered[:bounded]
        unread_count = sum(1 for it in filtered if it["unread"] and not it["done"])

        return {
            "ok": True,
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
            "feature_versions": dict(FEATURE_VERSIONS),
            "profile": profile,
            "generated_at": now,
            "unread_count": unread_count,
            "systems_summary": summary,
            "retract_push_ids": retractions,
            "items": page,
        }


# ── Process-scoped store cache (keyed by resolved DB path) ────────────────

_STORES_LOCK = threading.Lock()
_STORES: dict[Path, UnifiedInboxStore] = {}


def default_store(path: Path | str | None = None) -> UnifiedInboxStore:
    resolved = (Path(path) if path is not None else (state_dir() / "unified-inbox" / "inbox.sqlite3")).resolve()
    with _STORES_LOCK:
        store = _STORES.get(resolved)
        if store is None:
            store = UnifiedInboxStore(resolved)
            _STORES[resolved] = store
        return store


def close_cached_stores() -> None:
    with _STORES_LOCK:
        stores = list(_STORES.values())
        _STORES.clear()
    for store in stores:
        store.close()


def _resolve_store_and_profile(
    store: UnifiedInboxStore | None,
    profile: str | None,
) -> tuple[UnifiedInboxStore, str]:
    return (store if store is not None else default_store()), (profile if profile is not None else profile_id())


def report_watchdog_check(
    check_id: str,
    ok: bool,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.report_watchdog_check(p, check_id, ok, **kwargs)


def check_watchdog_liveness(
    max_silence_seconds: float = DEFAULT_MAX_SILENCE_SECONDS,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.check_watchdog_liveness(p, max_silence_seconds=max_silence_seconds)


def approve_item(
    item_id: str,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
    hold_seconds: float | None = None,
    edited_draft: str | None = None,
    option_label: str | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.approve_item(
        p,
        item_id,
        hold_seconds=hold_seconds,
        edited_draft=edited_draft,
        option_label=option_label,
    )


def reply_item(
    item_id: str,
    text: str,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
    state_db_path: Path | str | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.reply_item(p, item_id, text, state_db_path=state_db_path)


def fix_item(
    item_id: str,
    action: str | None = None,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
    collector_script: Path | str | None = None,
    collector_timeout: float = DEFAULT_WATCHDOG_COLLECTOR_TIMEOUT,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.fix_item(
        p,
        item_id,
        action,
        collector_script=collector_script,
        collector_timeout=collector_timeout,
    )


def undo_approve(
    item_id: str,
    undo_token: str,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.undo_approve(p, item_id, undo_token)


def dismiss_item(
    item_id: str,
    *,
    reason: str | None = None,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.dismiss_item(p, item_id, reason=reason)


def bulk_done(
    item_ids: list[str] | tuple[str, ...],
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.bulk_done(p, item_ids)


def snooze_item(
    item_id: str,
    *,
    profile: str | None = None,
    store: UnifiedInboxStore | None = None,
    snoozed_until: float | None = None,
    snooze_seconds: float | None = None,
) -> dict[str, Any]:
    s, p = _resolve_store_and_profile(store, profile)
    return s.snooze_item(p, item_id, snoozed_until=snoozed_until, snooze_seconds=snooze_seconds)
