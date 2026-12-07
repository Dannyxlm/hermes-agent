"""Bounded, non-blocking Live Push Emitter & Live Activity Enrichment for Unified Inbox.

Maps Unified Inbox items (watchdogs, draft approvals, scheduled cron digests) into
Ava 3.21 APNs payloads and silent retractions, deduplicated durably per
``(profile, item_id, state)`` so 15-minute collector ticks never double-push.

Also provides privacy-safe Live Activity enrichment helpers (``stageLabel``,
``alertCategory``, ``alertSummary``) aligned with ``AgentRunActivityAttributes.ContentState``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# ── APNs Categories & Interruption Levels (match HermesMobile 3.21) ──────────

CATEGORY_WATCHDOG_FIX = "WATCHDOG_FIX"
CATEGORY_DRAFT_APPROVE = "DRAFT_APPROVE"
CATEGORY_DRAFT_APPROVE_MONEY = "DRAFT_APPROVE_MONEY"
CATEGORY_CRON_DIGEST = "CRON_DIGEST"

VALID_PUSH_CATEGORIES = frozenset({
    CATEGORY_WATCHDOG_FIX,
    CATEGORY_DRAFT_APPROVE,
    CATEGORY_DRAFT_APPROVE_MONEY,
    CATEGORY_CRON_DIGEST,
})

SILENT_TIER = "silent"
TIER_TO_INTERRUPTION_LEVEL: dict[str, str] = {
    "time_sensitive": "time-sensitive",
    "active": "active",
    "passive": "passive",
}

BLOCKING_ALERT_CATEGORIES = frozenset({"watchdog", "approval"})

MAX_COLLAPSE_ID_BYTES = 64
MAX_APNS_PAYLOAD_BYTES = 4000
MAX_TITLE_CHARS = 80
MAX_BODY_CHARS = 160
MAX_STAGE_CHARS = 64
MAX_ALERT_SUMMARY_CHARS = 64
MAX_DEDUP_LEDGER_ROWS = 5000
DEDUP_RETENTION_SECONDS = 30 * 86400
ALERT_TTL_SECONDS = 3600
RETRACTION_TTL_SECONDS = 3600

# Allowlisted agent orb IDs (mirrors tui_gateway.mobile_push_payloads.AGENT_IDS).
_AGENT_IDS: dict[str, str] = {
    "default": "ava",
    "ava": "ava",
    "matisse": "matisse",
    "atlas": "atlas",
    "iris": "iris",
    "nuru": "nuru",
    "vox": "vox",
}

GENERIC_UNIFIED_INBOX_ALERTS: dict[str, dict[str, str]] = {
    CATEGORY_WATCHDOG_FIX: {
        "title": "Ava · Watchdog",
        "body": "A system check needs your attention.",
    },
    CATEGORY_DRAFT_APPROVE: {
        "title": "Ava · Approval",
        "body": "A draft is waiting for your approval.",
    },
    CATEGORY_DRAFT_APPROVE_MONEY: {
        "title": "Ava · Review Required",
        "body": "A payment-related item requires review in Ava.",
    },
    CATEGORY_CRON_DIGEST: {
        "title": "Ava · Scheduled",
        "body": "A scheduled summary is ready.",
    },
}

_PAYMENT_CHANNELS = frozenset({
    "payment",
    "payments",
    "stripe",
    "venmo",
    "zelle",
    "paypal",
    "bank",
    "wire",
    "billing",
    "checkout",
    "invoice",
    "spongewallet",
    "crypto",
    "wallet",
})

_PAYMENT_ACTION_KEYWORDS = (
    "pay",
    "payment",
    "charge",
    "transfer",
    "refund",
    "invoice_pay",
    "stripe",
    "purchase",
    "buy",
    "send_money",
    "wire",
    "checkout",
    "payout",
    "withdraw",
    "disburse",
)

_PAYMENT_ACTION_RE = re.compile(
    r"(?:^|[_\-\s./:])(?:" + "|".join(re.escape(k) for k in _PAYMENT_ACTION_KEYWORDS) + r")(?:$|[_\-\s./:])",
    re.IGNORECASE,
)

# Conservative secret patterns to ensure raw credentials/tokens never enter APNs payloads.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----.*?-----END [A-Z0-9 ]+PRIVATE KEY-----", re.DOTALL), "[redacted]"),
    (re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "[redacted]"),
    (re.compile(r"\b(?:sk|pk)_(?:live|test|ant|proj)?[A-Za-z0-9_-]{12,}\b"), "[redacted]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"), "[redacted]"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|secret|password|passwd|private[_-]?key)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?"), r"\1=[redacted]"),
    (re.compile(r"([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"), r"\1[redacted]@"),
    (re.compile(r"(?i)([?&](?:token|key|api_key|apikey|secret|sig|signature|access_token|password)=)[^&\s]+"), r"\1[redacted]"),
)

_ASCII_COLLAPSE_SAFE_RE = re.compile(r"^[A-Za-z0-9._:@/-]+$")

_STAGE_STATUS_FALLBACKS: dict[str, str] = {
    "starting": "Starting up",
    "thinking": "Thinking through next steps",
    "usingTool": "Working with tools",
    "searchingFiles": "Searching files",
    "readingFiles": "Reading files",
    "runningCommand": "Running command",
    "responding": "Writing response",
    "waitingForApproval": "Waiting for approval",
    "waitingForClarification": "Waiting for your answer",
}

DEDUP_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS push_dedup_ledger (
    profile TEXT NOT NULL,
    item_id TEXT NOT NULL,
    state TEXT NOT NULL,
    collapse_id TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    emitted_at REAL NOT NULL,
    PRIMARY KEY (profile, item_id, state)
);
CREATE INDEX IF NOT EXISTS idx_push_dedup_ledger_emitted
    ON push_dedup_ledger(emitted_at DESC);
"""


@dataclass(frozen=True)
class EmitResult:
    """Structured non-blocking outcome of a Unified Inbox push attempt."""

    emitted: int = 0
    deduplicated: bool = False
    cancelled_pending: int = 0
    category: str | None = None
    interruption_level: str | None = None
    collapse_id: str | None = None
    skipped_reason: str = ""


# ── Privacy / Secret Scrubbing & Formatting ──────────────────────────────────


def scrub_sensitive_text(value: str) -> str:
    """Redact common credentials, bearer tokens, API keys, and URL secrets."""
    if not isinstance(value, str) or not value:
        return ""
    cleaned = value[:8192]
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def sanitize_push_text(value: Any, limit: int) -> str:
    """Bounded single-line display excerpt with markdown, control chars, and secrets stripped."""
    if not isinstance(value, str) or limit <= 0:
        return ""
    text = scrub_sensitive_text(value[:8192])
    text = re.sub(r"```.*?(?:```|$)", " ", text, flags=re.DOTALL)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|>\s*|[-*+]\s+)", "", text)
    text = re.sub(r"(\*\*|__|~~|`)(.+?)\1", r"\2", text)
    text = "".join(c for c in text if unicodedata.category(c) not in {"Cc", "Cf"} or c.isspace())
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1].rstrip() + "…"


def generic_unified_inbox_alert(category: str | None) -> dict[str, str]:
    """Safe previews-off alert copy for a Unified Inbox category."""
    base = GENERIC_UNIFIED_INBOX_ALERTS.get(category or "")
    if base is not None:
        return dict(base)
    return {"title": "Ava · Inbox", "body": "You have a new item in Inbox."}


# ── Tier, Money-Safety, Category & Collapse-ID Mapping ───────────────────────


def _has_non_empty_payment(container: dict[str, Any]) -> bool:
    if container.get("involves_money") is True:
        return True
    payment = container.get("payment")
    if payment is not None and payment is not False and payment != "" and payment != {}:
        return True
    amount = container.get("amount")
    if amount is not None and amount is not False and str(amount).strip() != "":
        return True
    return False


def item_involves_money(item: dict[str, Any]) -> bool:
    """Return True if an item or its approval/send_action carries payment/money signals.

    Safety invariant: money/payment items ALWAYS route to ``DRAFT_APPROVE_MONEY``
    so iOS never exposes a Lock Screen Approve button.
    """
    if not isinstance(item, dict):
        return False
    if _has_non_empty_payment(item):
        return True
    approval = item.get("approval")
    if isinstance(approval, dict):
        if _has_non_empty_payment(approval):
            return True
        channel = str(approval.get("channel") or "").strip().lower()
        if channel in _PAYMENT_CHANNELS:
            return True
        send_action = approval.get("send_action")
        if isinstance(send_action, dict):
            if _has_non_empty_payment(send_action):
                return True
            for key in ("type", "action", "kind", "tool", "tool_name", "method", "channel"):
                val = send_action.get(key)
                if isinstance(val, str) and val.strip() and _PAYMENT_ACTION_RE.search(val):
                    return True
        elif isinstance(send_action, str) and send_action.strip():
            if _PAYMENT_ACTION_RE.search(send_action):
                return True
    return False


def resolve_tier(item: dict[str, Any]) -> str:
    """Resolve effective 4-tier push tier for a Unified Inbox item."""
    if not isinstance(item, dict):
        return SILENT_TIER
    if item.get("done") is True:
        return SILENT_TIER
    raw_tier = str(item.get("tier") or "").strip().lower()
    if raw_tier == SILENT_TIER:
        return SILENT_TIER
    watchdog = item.get("watchdog")
    if isinstance(watchdog, dict):
        wd_status = str(watchdog.get("status") or "").strip().lower()
        if wd_status in {"resolved", "healthy", "ok"}:
            return SILENT_TIER
    if raw_tier in TIER_TO_INTERRUPTION_LEVEL:
        return raw_tier
    kind = str(item.get("kind") or "").strip().lower()
    if kind == "fix":
        return "time_sensitive"
    if kind == "approve":
        return "active"
    if kind == "scheduled":
        return "passive"
    return SILENT_TIER


def resolve_interruption_level(tier: str | None) -> str | None:
    """Map Unified Inbox tier to APNs ``interruption-level`` (None for silent)."""
    if not isinstance(tier, str):
        return None
    return TIER_TO_INTERRUPTION_LEVEL.get(tier.strip().lower())


def resolve_category(item: dict[str, Any], tier: str | None = None) -> str | None:
    """Map item kind/source/money-metadata/tier to an Ava 3.21 APNs category."""
    effective_tier = tier if tier is not None else resolve_tier(item)
    if effective_tier not in TIER_TO_INTERRUPTION_LEVEL:
        return None
    kind = str(item.get("kind") or "").strip().lower()
    source = str(item.get("source") or "").strip().lower()
    if kind == "fix" or source == "watchdog":
        return CATEGORY_WATCHDOG_FIX
    if kind == "approve":
        return CATEGORY_DRAFT_APPROVE_MONEY if item_involves_money(item) else CATEGORY_DRAFT_APPROVE
    if kind == "scheduled" or source in {"cron", "heartbeat"}:
        return CATEGORY_CRON_DIGEST
    if effective_tier == "time_sensitive":
        return CATEGORY_WATCHDOG_FIX
    if effective_tier == "active":
        return CATEGORY_DRAFT_APPROVE_MONEY if item_involves_money(item) else CATEGORY_DRAFT_APPROVE
    if effective_tier == "passive":
        return CATEGORY_CRON_DIGEST
    return None


def collapse_id_for(profile: str, item_id: str) -> str:
    """Deterministic <= 64-byte ``apns-collapse-id`` for a ``(profile, item_id)`` alert."""
    candidate = f"ui:{profile}:{item_id}"
    if (
        len(candidate.encode("utf-8")) <= MAX_COLLAPSE_ID_BYTES
        and _ASCII_COLLAPSE_SAFE_RE.fullmatch(candidate)
    ):
        return candidate
    digest = hashlib.sha256(f"{profile}\0{item_id}".encode("utf-8")).hexdigest()[:40]
    return f"ui:{digest}"


def retraction_collapse_id(profile: str, item_id: str) -> str:
    """Deterministic <= 64-byte ``apns-collapse-id`` for a silent retraction push."""
    digest = hashlib.sha256(f"retract\0{profile}\0{item_id}".encode("utf-8")).hexdigest()[:40]
    return f"ui-ret:{digest}"


def dedup_state_for_item(item: dict[str, Any], *, tier: str, category: str) -> str:
    """Compute stable state token for ``(profile, item_id, state)`` deduplication.

    - Repeated 15-min collector ticks for the same degraded watchdog incident produce
      the exact same state token and are deduplicated.
    - Tier escalation (``active`` -> ``time_sensitive``) changes the state token and
      re-emits cleanly using the same ``apns-collapse-id``.
    - A new incident after recovery bumps ``watchdog.push_id`` / ``incident_seq`` so
      a fresh alert IS emitted.
    """
    kind = str(item.get("kind") or "").strip().lower()
    watchdog = item.get("watchdog")
    if kind == "fix" or isinstance(watchdog, dict):
        wd = watchdog if isinstance(watchdog, dict) else {}
        push_id = str(wd.get("push_id") or "").strip()
        wd_status = str(wd.get("status") or "degraded").strip().lower()
        return f"watchdog:{wd_status}:{push_id or 'active'}:{tier}"
    approval = item.get("approval")
    if kind == "approve" or isinstance(approval, dict):
        ap = approval if isinstance(approval, dict) else {}
        ap_state = str(ap.get("state") or "pending").strip().lower()
        return f"approve:{ap_state}:{category}:{tier}"
    return f"{kind or 'item'}:{category}:{tier}"


# ── APNs Payload Builders ────────────────────────────────────────────────────


def build_unified_inbox_alert_payload(
    profile: str,
    item: dict[str, Any],
    *,
    preview_enabled: bool = False,
) -> dict[str, Any] | None:
    """Build an APNs alert payload for a Unified Inbox item, or ``None`` if silent."""
    tier = resolve_tier(item)
    interruption = resolve_interruption_level(tier)
    category = resolve_category(item, tier=tier)
    if interruption is None or category is None:
        return None

    item_id = str(item.get("id") or "").strip()
    if not item_id:
        return None

    generic = generic_unified_inbox_alert(category)
    if preview_enabled:
        title = sanitize_push_text(item.get("title"), MAX_TITLE_CHARS) or generic["title"]
        # Never put raw draft_text or raw prompt bodies into APNs notifications.
        body_source = item.get("subtitle")
        if not body_source:
            approval = item.get("approval")
            if isinstance(approval, dict):
                body_source = approval.get("context_summary")
        body = sanitize_push_text(body_source, MAX_BODY_CHARS) or generic["body"]
        alert = {"title": title, "body": body}
    else:
        alert = dict(generic)

    thread_digest = hashlib.sha256(f"unified-inbox\0{profile}".encode("utf-8")).hexdigest()[:16]
    aps: dict[str, Any] = {
        "alert": alert,
        "category": category,
        "interruption-level": interruption,
        "mutable-content": 1,
        "thread-id": f"unified-inbox:{thread_digest}",
    }
    # Passive alerts are delivered quietly without lighting the screen or playing a sound.
    if interruption in {"time-sensitive", "active"}:
        aps["sound"] = "default"

    payload: dict[str, Any] = {
        "aps": aps,
        "hermex.item_id": item_id,
        "hermex.unified_inbox": {
            "version": 1,
            "item_id": item_id,
            "kind": str(item.get("kind") or ""),
            "tier": tier,
            "category": category,
        },
    }

    watchdog = item.get("watchdog")
    if isinstance(watchdog, dict):
        check_id = str(watchdog.get("check_id") or "").strip()
        if check_id:
            payload["hermex.watchdog_id"] = check_id
        push_id = str(watchdog.get("push_id") or "").strip()
        if push_id:
            payload["hermex.push_id"] = push_id
    elif item_id.startswith("watchdog:"):
        check_id = item_id[len("watchdog:"):].strip()
        if check_id:
            payload["hermex.watchdog_id"] = check_id

    if category == CATEGORY_DRAFT_APPROVE_MONEY:
        # Defense-in-depth for iOS UnifiedInboxNotificationCategories.allowsLockScreenApprove.
        payload["involves_money"] = True

    agent = _AGENT_IDS.get(profile.lower()) if isinstance(profile, str) else None
    if agent is not None:
        payload["hermex.agent_id"] = agent

    # Strictly enforce APNs 4 KB payload cap; degrade to generic copy if needed.
    if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_APNS_PAYLOAD_BYTES:
        payload["aps"]["alert"] = dict(generic)

    return payload


def build_retraction_payload(
    profile: str,
    *,
    item_id: str,
    watchdog_id: str | None = None,
    retract_push_ids: list[str] | tuple[str, ...] = (),
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Build a content-free silent background APNs push to trigger retraction on iOS."""
    cleaned_ids = [str(pid).strip() for pid in retract_push_ids if isinstance(pid, str) and pid.strip()]
    # Include item_id and watchdog_id in the retraction list so iOS matches every identifier.
    all_targets: list[str] = []
    seen: set[str] = set()
    for candidate in (*cleaned_ids, item_id, watchdog_id or ""):
        if candidate and candidate not in seen:
            seen.add(candidate)
            all_targets.append(candidate)

    payload: dict[str, Any] = {
        "aps": {"content-available": 1},
        "hermex.item_id": item_id,
        "hermex.retract_push_ids": all_targets[:32],
        "hermex.unified_inbox": {
            "version": 1,
            "action": "retract",
            "item_id": item_id,
            "retract_push_ids": all_targets[:32],
        },
    }
    if watchdog_id:
        payload["hermex.watchdog_id"] = watchdog_id
        payload["hermex.unified_inbox"]["watchdog_id"] = watchdog_id
    if scope_token:
        # Matches NativeBackgroundRefreshCoordinator.inboxScopeToken(userInfo) on iOS 3.21.
        payload["hermex.inbox"] = {"version": 1, "scope": scope_token}
    return payload


# ── Live Activity Enrichment Helpers (stageLabel / alertCategory / alertSummary) ─


def format_live_activity_stage(
    *,
    stage_label: str = "",
    step: str = "",
    tool: str = "",
    status: str = "",
    previews_enabled: bool = True,
    secure: bool = False,
) -> str | None:
    """Format a bounded human-readable ``stageLabel`` for Dynamic Island / Lock Screen.

    Strictly returns ``None`` when ``previews_enabled`` is False, ``secure`` is True,
    or the status is terminal (``complete``/``failed``/``cancelled``).
    """
    if not previews_enabled or secure:
        return None
    if status in {"complete", "failed", "cancelled"}:
        return None
    for candidate in (stage_label, step):
        cleaned = sanitize_push_text(candidate, MAX_STAGE_CHARS)
        if cleaned:
            return cleaned
    if isinstance(tool, str) and tool.strip():
        tool_name = tool.strip().split("__")[-1].replace("_", " ").replace("-", " ")
        cleaned_tool = sanitize_push_text(f"Using {tool_name}", MAX_STAGE_CHARS)
        if cleaned_tool:
            return cleaned_tool
    fallback = _STAGE_STATUS_FALLBACKS.get(status, "")
    return sanitize_push_text(fallback, MAX_STAGE_CHARS) if fallback else None


def format_live_activity_alert(
    *,
    item: dict[str, Any] | None = None,
    alert_category: str = "",
    alert_summary: str = "",
    previews_enabled: bool = True,
    secure: bool = False,
) -> dict[str, str]:
    """Format ``alertCategory`` and ``alertSummary`` for blocking ember Live Activity alerts.

    - ``alertCategory`` is allowlisted strictly to ``"watchdog"`` or ``"approval"``
      (public non-PII enum, safe even when ``previews_enabled=False`` unless ``secure=True``).
    - ``alertSummary`` is private display text (bounded <= 64 chars, secret-scrubbed) and
      is NEVER included when ``previews_enabled=False`` or ``secure=True``.
    """
    if secure:
        return {}

    raw_cat = str(alert_category or "").strip().lower()
    summary_source = str(alert_summary or "").strip()

    if not raw_cat and isinstance(item, dict):
        tier = resolve_tier(item)
        if tier != SILENT_TIER and not item.get("done"):
            kind = str(item.get("kind") or "").strip().lower()
            source = str(item.get("source") or "").strip().lower()
            if (kind == "fix" or source == "watchdog") and tier == "time_sensitive":
                raw_cat = "watchdog"
                if not summary_source:
                    wd = item.get("watchdog") if isinstance(item.get("watchdog"), dict) else {}
                    healthy = wd.get("healthy_count")
                    total = wd.get("total_count")
                    if isinstance(healthy, int) and isinstance(total, int) and total > 0:
                        summary_source = f"Health {healthy}/{total}"
                    else:
                        summary_source = str(item.get("title") or "")
            elif kind == "approve":
                raw_cat = "approval"
                if not summary_source:
                    summary_source = str(item.get("title") or "")

    if raw_cat not in BLOCKING_ALERT_CATEGORIES:
        return {}

    result: dict[str, str] = {"alertCategory": raw_cat}
    if previews_enabled and summary_source:
        clean_summary = sanitize_push_text(summary_source, MAX_ALERT_SUMMARY_CHARS)
        if clean_summary:
            result["alertSummary"] = clean_summary
    return result


def enrich_live_activity_content_state(
    content_state: dict[str, Any],
    *,
    stage_label: str | None = None,
    step: str | None = None,
    tool: str | None = None,
    alert_category: str | None = None,
    alert_summary: str | None = None,
    item: dict[str, Any] | None = None,
    previews_enabled: bool | None = None,
    secure: bool = False,
) -> dict[str, Any]:
    """Return a copy of a Live Activity ``content-state`` enriched with 3.21 fields.

    Clears ``stageLabel`` / ``alertCategory`` / ``alertSummary`` on final states or
    secure prompts, and omits private wording whenever ``previewsEnabled`` is False.
    """
    enriched = dict(content_state)
    is_final = bool(enriched.get("isFinal")) or enriched.get("status") in {"complete", "failed", "cancelled"}
    pending_input = enriched.get("pendingInput")
    is_secure = secure or (
        isinstance(pending_input, dict)
        and pending_input.get("category") == "HERMEX_SECURE_INPUT_V1"
    )
    previews = bool(enriched.get("previewsEnabled")) if previews_enabled is None else bool(previews_enabled)

    if is_final or is_secure:
        enriched.pop("stageLabel", None)
        enriched.pop("alertCategory", None)
        enriched.pop("alertSummary", None)
        return enriched

    stage = format_live_activity_stage(
        stage_label=stage_label if stage_label is not None else str(enriched.get("stageLabel") or ""),
        step=step if step is not None else "",
        tool=tool or "",
        status=str(enriched.get("status") or ""),
        previews_enabled=previews,
        secure=is_secure,
    )
    if stage:
        enriched["stageLabel"] = stage
    else:
        enriched.pop("stageLabel", None)

    alert = format_live_activity_alert(
        item=item,
        alert_category=alert_category if alert_category is not None else str(enriched.get("alertCategory") or ""),
        alert_summary=alert_summary if alert_summary is not None else str(enriched.get("alertSummary") or ""),
        previews_enabled=previews,
        secure=is_secure,
    )
    if "alertCategory" in alert:
        enriched["alertCategory"] = alert["alertCategory"]
    else:
        enriched.pop("alertCategory", None)
    if "alertSummary" in alert:
        enriched["alertSummary"] = alert["alertSummary"]
    else:
        enriched.pop("alertSummary", None)

    return enriched


# ── Live Push Emitter (Durable Dedup + Graceful mobile_push Transport) ───────


class UnifiedInboxPushEmitter:
    """Bounded, non-blocking APNs emitter for Unified Inbox items & watchdog retractions.

    - Deduplicates durably per ``(profile, item_id, state)`` so 15-min collector runs
      never double-push the same alert.
    - Routes through the existing ``mobile_push`` SQLite outbox / ``PushService`` worker
      without ever performing network I/O on the caller's thread.
    - Gracefully no-ops if no devices are registered or push config/outbox is absent.
    - Never raises into ``UnifiedInboxStore`` callers.
    """

    def __init__(
        self,
        *,
        inbox_db_path: Path | str | None = None,
        push_service: Any = None,
        push_store: Any = None,
        push_db_path: Path | str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._inbox_db_path = Path(inbox_db_path).resolve() if inbox_db_path is not None else None
        self._push_service = push_service
        self._push_store = push_store
        self._push_db_path = Path(push_db_path).resolve() if push_db_path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        self._mem_dedup: dict[tuple[str, str, str], float] = {}

    # ── Durable / In-Memory Deduplication ────────────────────────────────

    def _check_and_record_dedup(
        self,
        profile: str,
        item_id: str,
        state: str,
        *,
        collapse_id: str,
        category: str,
        tier: str,
        now: float,
        db: sqlite3.Connection | None = None,
    ) -> bool:
        """Return True if this ``(profile, item_id, state)`` is NEW (not yet emitted)."""
        key = (profile, item_id, state)
        if db is not None:
            return self._record_dedup_in_conn(db, key, collapse_id, category, tier, now)
        if self._inbox_db_path is not None and self._inbox_db_path.is_file():
            conn = sqlite3.connect(self._inbox_db_path, timeout=2)
            try:
                conn.execute("PRAGMA busy_timeout=2000")
                conn.executescript(DEDUP_LEDGER_SCHEMA)
                with conn:
                    return self._record_dedup_in_conn(conn, key, collapse_id, category, tier, now)
            finally:
                conn.close()
        with self._lock:
            if key in self._mem_dedup:
                return False
            self._mem_dedup[key] = now
            if len(self._mem_dedup) > MAX_DEDUP_LEDGER_ROWS:
                # Prune oldest half to stay strictly bounded.
                oldest = sorted(self._mem_dedup.items(), key=lambda kv: kv[1])
                for old_key, _ in oldest[: len(oldest) // 2]:
                    self._mem_dedup.pop(old_key, None)
            return True

    def _record_dedup_in_conn(
        self,
        conn: sqlite3.Connection,
        key: tuple[str, str, str],
        collapse_id: str,
        category: str,
        tier: str,
        now: float,
    ) -> bool:
        profile, item_id, state = key
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO push_dedup_ledger
                (profile, item_id, state, collapse_id, category, tier, emitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (profile, item_id, state, collapse_id, category, tier, now),
        )
        if cur.rowcount == 0:
            return False
        # Bounded hygiene: prune expired rows if ledger grows past cap.
        count = conn.execute("SELECT COUNT(*) FROM push_dedup_ledger").fetchone()[0]
        if count > MAX_DEDUP_LEDGER_ROWS:
            conn.execute(
                "DELETE FROM push_dedup_ledger WHERE emitted_at < ?",
                (now - DEDUP_RETENTION_SECONDS,),
            )
            remaining = conn.execute("SELECT COUNT(*) FROM push_dedup_ledger").fetchone()[0]
            if remaining > MAX_DEDUP_LEDGER_ROWS:
                conn.execute(
                    """
                    DELETE FROM push_dedup_ledger WHERE rowid IN (
                        SELECT rowid FROM push_dedup_ledger
                        ORDER BY emitted_at ASC LIMIT ?
                    )
                    """,
                    (remaining - MAX_DEDUP_LEDGER_ROWS,),
                )
        return True

    def _rollback_dedup(
        self,
        profile: str,
        item_id: str,
        state: str,
        *,
        db: sqlite3.Connection | None = None,
    ) -> None:
        key = (profile, item_id, state)
        try:
            if db is not None:
                db.execute(
                    "DELETE FROM push_dedup_ledger WHERE profile=? AND item_id=? AND state=?",
                    key,
                )
                return
            if self._inbox_db_path is not None and self._inbox_db_path.is_file():
                conn = sqlite3.connect(self._inbox_db_path, timeout=2)
                try:
                    conn.execute("PRAGMA busy_timeout=2000")
                    with conn:
                        conn.execute(
                            "DELETE FROM push_dedup_ledger WHERE profile=? AND item_id=? AND state=?",
                            key,
                        )
                finally:
                    conn.close()
                return
            with self._lock:
                self._mem_dedup.pop(key, None)
        except Exception:
            logger.debug("push dedup rollback skipped", exc_info=True)

    # ── Transport Resolution (Non-Blocking, Zero Accidental Prod Leakage) ─

    def _derive_hermes_root(self) -> Path | None:
        """Derive Hermes root only for standard ``<root>/webui/unified-inbox/<file>`` paths."""
        if self._inbox_db_path is None:
            return None
        parts = self._inbox_db_path.parts
        if (
            len(parts) >= 4
            and self._inbox_db_path.parent.name == "unified-inbox"
            and self._inbox_db_path.parent.parent.name == "webui"
        ):
            return self._inbox_db_path.parent.parent.parent
        return None

    def _resolve_transport(self) -> tuple[Any | None, Any | None, bool]:
        """Return ``(store, wake_event, owns_store)`` without starting background threads."""
        if self._push_service is not None:
            return self._push_service.store, getattr(self._push_service, "_wake", None), False
        if self._push_store is not None:
            return self._push_store, None, False

        push_db: Path | None = self._push_db_path
        if push_db is None:
            root = self._derive_hermes_root()
            if root is None:
                return None, None, False
            # Prefer an already-running in-process PushService if the gateway loaded it.
            mp = sys.modules.get("tui_gateway.mobile_push")
            if mp is not None:
                services = getattr(mp, "_services", None)
                services_lock = getattr(mp, "_services_lock", None)
                if isinstance(services, dict):
                    if services_lock is not None:
                        with services_lock:
                            svc = services.get(root)
                    else:
                        svc = services.get(root)
                    if svc is not None:
                        return svc.store, getattr(svc, "_wake", None), False
            push_db = root / "mobile-push" / "outbox.sqlite3"

        if not push_db.is_file():
            return None, None, False

        from tui_gateway.mobile_push_store import PushStore

        store = PushStore(push_db, self._clock)
        return store, None, True

    # ── Public Emit Operations ───────────────────────────────────────────

    def emit_item(
        self,
        profile: str,
        item: dict[str, Any],
        *,
        state: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> EmitResult:
        """Enqueue a live APNs alert for a Unified Inbox item (bounded & non-blocking)."""
        try:
            return self._emit_item_inner(profile, item, state=state, db=db)
        except Exception as error:  # health: allow BLE001 -- push emission must never break UnifiedInboxStore
            logger.warning("unified inbox live push unavailable (%s)", type(error).__name__)
            return EmitResult(skipped_reason=f"error:{type(error).__name__}")

    def _emit_item_inner(
        self,
        profile: str,
        item: dict[str, Any],
        *,
        state: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> EmitResult:
        tier = resolve_tier(item)
        interruption = resolve_interruption_level(tier)
        category = resolve_category(item, tier=tier)
        if interruption is None or category is None:
            return EmitResult(skipped_reason="silent_tier")

        item_id = str(item.get("id") or "").strip()
        if not item_id:
            return EmitResult(skipped_reason="missing_item_id")

        collapse_id = collapse_id_for(profile, item_id)
        dedup_state = state or dedup_state_for_item(item, tier=tier, category=category)
        now = float(self._clock())

        if not self._check_and_record_dedup(
            profile,
            item_id,
            dedup_state,
            collapse_id=collapse_id,
            category=category,
            tier=tier,
            now=now,
            db=db,
        ):
            return EmitResult(
                emitted=0,
                deduplicated=True,
                category=category,
                interruption_level=interruption,
                collapse_id=collapse_id,
                skipped_reason="deduplicated",
            )

        store, wake, owns_store = self._resolve_transport()
        if store is None:
            self._rollback_dedup(profile, item_id, dedup_state, db=db)
            return EmitResult(
                emitted=0,
                category=category,
                interruption_level=interruption,
                collapse_id=collapse_id,
                skipped_reason="transport_unavailable",
            )

        urgent = interruption in {"time-sensitive", "active"}
        outbox_category = "attention" if urgent else "completion"
        event_id = f"unified-inbox:{profile}:{item_id}:{dedup_state}"
        enqueued = 0

        try:
            with store.transaction() as push_db:
                rows = push_db.execute(
                    """
                    SELECT * FROM subscriptions
                    WHERE profile=? AND kind='alert' AND expires_at>? AND token!=''
                      AND EXISTS (SELECT 1 FROM json_each(categories) WHERE value=?)
                    ORDER BY (surface='native') DESC, expires_at DESC, id ASC
                    """,
                    (profile, now, outbox_category),
                ).fetchall()

                seen_devices: set[tuple[str, str]] = set()
                seen_identities: set[tuple[str, str, str]] = set()
                for sub in rows:
                    identity = (sub["principal"], sub["installation_id"], sub["connection_id"])
                    device_key = (sub["token"], sub["environment"])
                    if identity in seen_identities or device_key in seen_devices:
                        continue
                    seen_identities.add(identity)
                    seen_devices.add(device_key)

                    payload = build_unified_inbox_alert_payload(
                        profile,
                        item,
                        preview_enabled=bool(sub["preview_enabled"]),
                    )
                    if payload is None:
                        continue
                    payload["event_id"] = hashlib.sha256(event_id.encode("utf-8")).hexdigest()

                    expires = min(float(sub["expires_at"]), now + ALERT_TTL_SECONDS)
                    if expires <= now:
                        continue

                    # Replace any older pending unsent alert for the same collapse_id on this sub.
                    push_db.execute(
                        "DELETE FROM outbox WHERE subscription_id=? AND collapse_id=? AND state='pending' AND lease_until<=?",
                        (sub["id"], collapse_id, now),
                    )
                    cur = push_db.execute(
                        """
                        INSERT OR IGNORE INTO outbox
                            (job_id, subscription_id, event_id, run_id, payload, urgent,
                             collapse_id, expires_at, next_attempt, category)
                        VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid.uuid4()),
                            sub["id"],
                            event_id,
                            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                            1 if urgent else 0,
                            collapse_id,
                            expires,
                            now,
                            outbox_category,
                        ),
                    )
                    if cur.rowcount > 0:
                        enqueued += 1
        finally:
            if owns_store:
                store.close()

        if enqueued == 0:
            self._rollback_dedup(profile, item_id, dedup_state, db=db)
            return EmitResult(
                emitted=0,
                category=category,
                interruption_level=interruption,
                collapse_id=collapse_id,
                skipped_reason="no_registered_devices",
            )

        if wake is not None:
            wake.set()

        return EmitResult(
            emitted=enqueued,
            deduplicated=False,
            category=category,
            interruption_level=interruption,
            collapse_id=collapse_id,
        )

    def emit_retraction(
        self,
        profile: str,
        *,
        item_id: str,
        watchdog_id: str | None = None,
        retract_push_ids: list[str] | tuple[str, ...] = (),
        reason: str = "resolved",
        db: sqlite3.Connection | None = None,
    ) -> EmitResult:
        """Cancel pending unsent alerts for ``item_id`` and emit a silent retraction push."""
        try:
            return self._emit_retraction_inner(
                profile,
                item_id=item_id,
                watchdog_id=watchdog_id,
                retract_push_ids=retract_push_ids,
                reason=reason,
                db=db,
            )
        except Exception as error:  # health: allow BLE001 -- retraction must never break UnifiedInboxStore
            logger.warning("unified inbox retraction push unavailable (%s)", type(error).__name__)
            return EmitResult(skipped_reason=f"error:{type(error).__name__}")

    def _emit_retraction_inner(
        self,
        profile: str,
        *,
        item_id: str,
        watchdog_id: str | None = None,
        retract_push_ids: list[str] | tuple[str, ...] = (),
        reason: str = "resolved",
        db: sqlite3.Connection | None = None,
    ) -> EmitResult:
        cleaned_item = str(item_id or "").strip()
        if not cleaned_item:
            return EmitResult(skipped_reason="missing_item_id")

        cleaned_ids = sorted({str(pid).strip() for pid in retract_push_ids if isinstance(pid, str) and pid.strip()})
        retract_token = ",".join(cleaned_ids) if cleaned_ids else (watchdog_id or cleaned_item)
        dedup_state = f"retract:{reason}:{retract_token}"
        alert_collapse = collapse_id_for(profile, cleaned_item)
        ret_collapse = retraction_collapse_id(profile, cleaned_item)
        now = float(self._clock())

        if not self._check_and_record_dedup(
            profile,
            cleaned_item,
            dedup_state,
            collapse_id=ret_collapse,
            category="retract",
            tier=SILENT_TIER,
            now=now,
            db=db,
        ):
            return EmitResult(
                emitted=0,
                deduplicated=True,
                collapse_id=ret_collapse,
                skipped_reason="deduplicated",
            )

        store, wake, owns_store = self._resolve_transport()
        if store is None:
            self._rollback_dedup(profile, cleaned_item, dedup_state, db=db)
            return EmitResult(
                emitted=0,
                collapse_id=ret_collapse,
                skipped_reason="transport_unavailable",
            )

        cancelled = 0
        enqueued = 0
        event_id = f"unified-inbox-retract:{profile}:{cleaned_item}:{retract_token}"

        try:
            with store.transaction() as push_db:
                # 1. Drop any still-pending unsent alert jobs for this item immediately.
                cur_del = push_db.execute(
                    "DELETE FROM outbox WHERE state='pending' AND lease_until<=? AND collapse_id=?",
                    (now, alert_collapse),
                )
                cancelled = cur_del.rowcount or 0

                # 2. Enqueue a silent background push on active inbox background leases.
                has_hints = push_db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_hints'"
                ).fetchone() is not None
                if has_hints:
                    bg_rows = push_db.execute(
                        """
                        SELECT s.*, h.scope_token
                        FROM subscriptions s
                        LEFT JOIN inbox_hints h ON h.subscription_id=s.id
                        WHERE s.profile=? AND s.kind='background' AND s.surface='inbox'
                          AND s.expires_at>? AND s.token!=''
                        ORDER BY s.expires_at DESC, s.id ASC
                        """,
                        (profile, now),
                    ).fetchall()
                else:
                    bg_rows = push_db.execute(
                        """
                        SELECT s.*, NULL AS scope_token
                        FROM subscriptions s
                        WHERE s.profile=? AND s.kind='background' AND s.surface='inbox'
                          AND s.expires_at>? AND s.token!=''
                        ORDER BY s.expires_at DESC, s.id ASC
                        """,
                        (profile, now),
                    ).fetchall()

                seen_devices: set[tuple[str, str]] = set()
                for sub in bg_rows:
                    device_key = (sub["token"], sub["environment"])
                    if device_key in seen_devices:
                        continue
                    seen_devices.add(device_key)

                    payload = build_retraction_payload(
                        profile,
                        item_id=cleaned_item,
                        watchdog_id=watchdog_id,
                        retract_push_ids=cleaned_ids,
                        scope_token=sub["scope_token"],
                    )
                    expires = min(float(sub["expires_at"]), now + RETRACTION_TTL_SECONDS)
                    if expires <= now:
                        continue

                    cur = push_db.execute(
                        """
                        INSERT OR IGNORE INTO outbox
                            (job_id, subscription_id, event_id, run_id, payload, urgent,
                             collapse_id, expires_at, next_attempt, category)
                        VALUES (?, ?, ?, '', ?, 0, ?, ?, ?, 'completion')
                        """,
                        (
                            str(uuid.uuid4()),
                            sub["id"],
                            event_id,
                            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                            ret_collapse,
                            expires,
                            now,
                        ),
                    )
                    if cur.rowcount > 0:
                        enqueued += 1
                        if has_hints and sub["scope_token"]:
                            push_db.execute(
                                "UPDATE inbox_hints SET last_sent_at=?, dirty=0 WHERE subscription_id=?",
                                (now, sub["id"]),
                            )
        finally:
            if owns_store:
                store.close()

        if wake is not None and enqueued > 0:
            wake.set()

        if enqueued == 0 and cancelled == 0:
            self._rollback_dedup(profile, cleaned_item, dedup_state, db=db)
            return EmitResult(
                emitted=0,
                cancelled_pending=0,
                collapse_id=ret_collapse,
                skipped_reason="no_registered_devices",
            )

        return EmitResult(
            emitted=enqueued,
            deduplicated=False,
            cancelled_pending=cancelled,
            collapse_id=ret_collapse,
        )
