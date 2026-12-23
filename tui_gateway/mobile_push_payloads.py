"""Scoped alert and Live Activity projections; private text only for opted-in devices.

Copy for previews-off states lives in ``GENERIC_ALERT_BODIES`` and ``generic_activity_line`` so the
round-9 content contract (DECISIONS-round9 §6) can be applied in one place.
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass

TOPIC = "co.cloudseed.hermex.ava"
SWIFT_EPOCH = 978307200
MAX_COLLAPSE_ID_BYTES = 64
MAX_INLINE_REPLY_BYTES = 1800
MAX_APNS_INLINE_PAYLOAD_BYTES = 3800
MAX_APNS_PAYLOAD_BYTES = 4000
# Reserve bytes for ``,"event_id":"<64-hex>"`` added at outbox enqueue time.
_APNS_EVENT_ID_OVERHEAD_BYTES = 80
QUIET_ORIGIN_KINDS = frozenset({"desktop", "mac", "scheduled"})
TERMINAL = frozenset({"complete", "failed", "cancelled"})
ATTENTION = frozenset({"waitingForApproval", "waitingForClarification"})
LABELS = {
    "starting": "Starting", "thinking": "Working", "usingTool": "Working with tools",
    "responding": "Writing a reply", "waitingForApproval": "Approval needed",
    "waitingForClarification": "Answer needed", "complete": "Complete",
    "failed": "Needs attention", "cancelled": "Stopped",
}
CONTENT_VERSION = 2
GENERIC_TITLE = "Hermex Ava"
INPUT_KINDS = {"waitingForApproval": "approval", "waitingForClarification": "answer"}  # app AgentRunInputKind
# Allowlisted orb identities. Anything else carries no agent id and the app shows Ava's orb.
AGENT_IDS = {"default": "ava", "ava": "ava", "matisse": "matisse", "atlas": "atlas",
             "iris": "iris", "nuru": "nuru", "vox": "vox"}
GENERIC_ALERT_BODIES = {
    "complete": "Your reply is ready.",
    "failed": "Something went wrong with this run.",
    "cancelled": "The run has stopped.",
    "waitingForApproval": "Needs your approval.",
    "waitingForClarification": "Has a question for you.",
}
CLOSED_LINES = {"superseded": "Ended", "orphaned": "Interrupted"}
BLOCKING_ALERT_CATEGORIES = frozenset({"watchdog", "approval"})
GENERIC_UNIFIED_INBOX_ALERTS = {
    "WATCHDOG_FIX": {"title": "Ava · Watchdog", "body": "A system check needs your attention."},
    "DRAFT_APPROVE": {"title": "Ava · Approval", "body": "A draft is waiting for your approval."},
    "DRAFT_APPROVE_MONEY": {"title": "Ava · Review Required", "body": "A payment-related item requires review in Ava."},
    "CRON_DIGEST": {"title": "Ava · Scheduled", "body": "A scheduled summary is ready."},
}
_LIVE_ACTIVITY_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----.*?-----END [A-Z0-9 ]+PRIVATE KEY-----", re.DOTALL), "[redacted]"),
    (re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "[redacted]"),
    (re.compile(r"\b(?:sk|pk)_(?:live|test|ant|proj)?[A-Za-z0-9_-]{12,}\b"), "[redacted]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"), "[redacted]"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|secret|password|passwd|private[_-]?key)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?"), r"\1=[redacted]"),
    (re.compile(r"([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"), r"\1[redacted]@"),
    (re.compile(r"(?i)([?&](?:token|key|api_key|apikey|secret|sig|signature|access_token|password)=)[^&\s]+"), r"\1[redacted]"),
)


@dataclass(frozen=True)
class Scope:
    surface: str
    profile: str
    session_id: str

    def __post_init__(self):
        if self.surface not in {"native", "chats", "native_session", "connection"}:
            raise ValueError("invalid surface")
        for value in (self.profile, self.session_id):
            if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
                raise ValueError("invalid canonical scope")

    @property
    def key(self):
        return hashlib.sha256("\0".join((self.surface, self.profile, self.session_id)).encode()).hexdigest()


def agent_id(profile):
    return AGENT_IDS.get(profile.lower()) if isinstance(profile, str) else None


def agent_name(profile):
    """A display name for generic copy; never a chat title."""
    ident = agent_id(profile)
    return ident.capitalize() if ident else "Ava"


def scrub_sensitive_text(value):
    """Strip credentials, tokens, and URL secrets before display formatting."""
    if not isinstance(value, str) or not value:
        return ""
    cleaned = value[:8192]
    for pattern, replacement in _LIVE_ACTIVITY_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _scrub_full_reply_for_inline(value):
    """Scrub and secret-redact the ENTIRE reply BEFORE any truncation, preserving markdown newlines."""
    if not isinstance(value, str) or not value:
        return ""
    cleaned = value
    for pattern, replacement in _LIVE_ACTIVITY_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = "".join(
        c for c in cleaned
        if unicodedata.category(c) not in {"Cc", "Cf"} or c in "\n\r\t"
    )
    return cleaned.strip()


def _truncate_utf8_bytes(value: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate *value* to at most *max_bytes* UTF-8 bytes without splitting code points."""
    if max_bytes <= 0:
        return "", bool(value)
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()
    return truncated, True


def _valid_stored_session_id(value) -> str:
    if isinstance(value, str) and value and len(value) <= 256 and not any(ord(c) < 32 for c in value):
        return value
    return ""


def _apns_payload_wire_bytes(payload: dict) -> int:
    """Worst-case serialized APNs byte length (covers both UTF-8 and ASCII-escaped JSON plus event_id)."""
    utf8_len = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    ascii_len = len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
    return max(utf8_len, ascii_len) + _APNS_EVENT_ID_OVERHEAD_BYTES


def _attach_inline_reply(
    payload: dict,
    run: dict,
    scope: Scope,
    preview: "AlertPreview",
    *,
    reply_row_id: int | None,
    stored_session_id: str,
) -> None:
    """Embed optional scrubbed & budgeted ``hermex.reply`` for zero-hop NSE caching."""
    # Only attach inline assistant reply when backed by a committed assistant row_id;
    # fallback producer text (with no persisted row_id) must never be tagged role="assistant".
    if type(reply_row_id) is not int or reply_row_id <= 0:
        return
    # Always scrub the ENTIRE reply before any truncation so secrets straddling the cutoff cannot leak.
    scrubbed = _scrub_full_reply_for_inline(preview.reply)
    if not scrubbed:
        return
    resolved_sid = stored_session_id or (scope.session_id if scope.surface != "native" else "")
    base_reply: dict = {
        "role": "assistant",
        "row_id": reply_row_id,
        "timestamp": run["updated_at"],
        "text": "",
        "truncated": False,
    }
    if resolved_sid:
        base_reply["stored_session_id"] = resolved_sid

    probe = {**payload, "hermex.reply": {**base_reply, "truncated": True}}
    overhead = _apns_payload_wire_bytes(probe)
    max_text_bytes = min(MAX_INLINE_REPLY_BYTES, MAX_APNS_INLINE_PAYLOAD_BYTES - overhead)
    if max_text_bytes <= 0:
        return

    text, truncated = _truncate_utf8_bytes(scrubbed, max_text_bytes)
    if not text:
        return
    candidate_reply = {**base_reply, "text": text, "truncated": truncated}
    if _apns_payload_wire_bytes({**payload, "hermex.reply": candidate_reply}) <= MAX_APNS_INLINE_PAYLOAD_BYTES:
        payload["hermex.reply"] = candidate_reply
        return

    # Binary-search the largest UTF-8 byte budget that fits under MAX_APNS_INLINE_PAYLOAD_BYTES
    # even under heavy JSON escaping (multi-byte emojis -> \uXXXX surrogate pairs, quotes, newlines).
    lo, hi = 1, len(text.encode("utf-8")) - 1
    best_reply = None
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_text, _ = _truncate_utf8_bytes(scrubbed, mid)
        if not cand_text:
            lo = mid + 1
            continue
        cand_reply = {**base_reply, "text": cand_text, "truncated": True}
        if _apns_payload_wire_bytes({**payload, "hermex.reply": cand_reply}) <= MAX_APNS_INLINE_PAYLOAD_BYTES:
            best_reply = cand_reply
            lo = mid + 1
        else:
            hi = mid - 1
    if best_reply is not None:
        payload["hermex.reply"] = best_reply


def preview_text(value, limit):
    """A bounded display excerpt, never serialized objects or hidden control text."""
    if not isinstance(value, str):
        return ""
    value = scrub_sensitive_text(value[:8192])
    value = re.sub(r"```.*?(?:```|$)", " ", value, flags=re.DOTALL)
    value = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|>\s*|[-*+]\s+)", "", value)
    value = re.sub(r"(\*\*|__|~~|`)(.+?)\1", r"\2", value)
    value = "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cf"} or c.isspace())
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def first_line(value, limit):
    """The first non-empty display line of a reply (code fences never count)."""
    if not isinstance(value, str):
        return ""
    value = re.sub(r"```.*?(?:```|$)", "\n", value[:8192], flags=re.DOTALL)
    for line in value.splitlines():
        text = preview_text(line, limit)
        if text:
            return text
    return ""


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 999 else 0


@dataclass(frozen=True)
class AlertPreview:
    """Everything a device may show about a run. Text fields are private; counts are not."""
    title: str = ""
    reply: str = ""
    ask: str = ""
    step: str = ""
    agents: int = 0
    plan_done: int = 0
    plan_total: int = 0
    attention: dict | None = None
    tool: str = ""
    step_id: str = ""
    step_started_at: float = 0
    stage_label: str = ""
    alert_category: str = ""
    alert_summary: str = ""
    reply_row_id: int | None = None
    stored_session_id: str = ""
    # 3.31.3 strictly optional Live Activity presentation fields (ignored by 3.31.2 Codable).
    portrait_key: str = ""
    last_step: str = ""
    crew: list | tuple | None = None
    ask_detail: dict | None = None
    choices: list | tuple | None = None
    resolved_on: str = ""

    def alert(self, status):
        alert = generic_alert(status)
        title = preview_text(self.title, 80)
        if status == "complete":
            body = first_line(self.reply, 240)
        elif status in ATTENTION:
            body = preview_text(self.ask, 240)
        else:
            body = ""
        if title:
            alert["title"] = title
        if body:
            alert["body"] = body
        return alert

    def to_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, value):
        try:
            data = json.loads(value) if value else None
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in fields})


def generic_alert(status):
    return {"title": GENERIC_TITLE, "body": GENERIC_ALERT_BODIES[status]}


def generic_unified_inbox_alert(category):
    base = GENERIC_UNIFIED_INBOX_ALERTS.get(category or "")
    return dict(base) if base is not None else {"title": "Ava · Inbox", "body": "You have a new item in Inbox."}


def generic_activity_line(status, profile):
    if status in TERMINAL:
        return LABELS[status]
    name = agent_name(profile)
    return f"{name} needs you" if status in ATTENTION else f"{name} is working"


def destination(subscription, scope, run_id):
    target = {"version": 1, "surface": scope.surface,
              "installation_id": subscription["installation_id"], "connection_id": subscription["connection_id"],
              "profile": scope.profile, "run_id": run_id}
    if scope.surface != "connection":
        target["canonical_root_id" if scope.surface == "native" else "session_id"] = scope.session_id
    return target


def completion_summary(run, preview=None):
    """Public elapsed time and plan counts; independent of preview permission."""
    seconds = max(0, int(run["updated_at"] - run["started_at"]))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes_part = divmod(minutes, 60)
    duration = f"{hours}h {minutes_part:02d}m {seconds:02d}s" if hours else f"{minutes}m {seconds:02d}s"
    total = _count(preview.plan_total) if preview else 0
    return duration + (f" · {total} steps" if total else "")


def long_completion(run):
    return run["status"] == "complete" and run["updated_at"] - run["started_at"] > 1500


def tool_verb(name):
    """Exact HermexOrbVerb.toolVerb identifiers; opaque executors stay Running."""
    if name in {"patch", "write_file"}:
        return "editing"
    if name == "delegate_task":
        return "delegating"
    if name in {"image_generate", "video_generate", "xai_video_edit", "xai_video_extend", "text_to_speech"}:
        return "making"
    if name in {"web_search", "web_extract", "x_search", "session_search", "search_files", "read_file",
                "vision_analyze", "video_analyze", "feishu_doc_read", "read_terminal", "read_window_below",
                "browser_navigate", "browser_snapshot", "browser_get_images", "browser_vision", "browser_console"}:
        return "searching"
    return "working"


def attention_collapse_id(request_id: str) -> str:
    """Deterministic <= 64-byte APNs collapse id scoped to one open request."""
    digest = hashlib.sha256(f"hermex-req:{request_id}".encode("utf-8")).hexdigest()[:48]
    return f"req-{digest}"


def reply_collapse_id(scope_key: str, run_id: str) -> str:
    """Deterministic <= 64-byte APNs collapse id scoped to one chat run's reply/terminal alert."""
    digest = hashlib.sha256(f"hermex-run:{scope_key}:{run_id}".encode("utf-8")).hexdigest()[:48]
    return f"run-{digest}"


def dismissal_hint_collapse_id(request_id: str) -> str:
    """Deterministic <= 64-byte APNs collapse id for a background dismissal hint."""
    digest = hashlib.sha256(f"hermex-dis:{request_id}".encode("utf-8")).hexdigest()[:48]
    return f"dis-{digest}"


def alert_collapse_id(sub_id: str, scope_key: str, run_id: str, payload: dict, event_id: str) -> str:
    """Request-specific collapse id for attention alerts; chat+run for replies so replies never overwrite open asks."""
    dest = payload.get("hermex.destination") if isinstance(payload, dict) else None
    human_input = dest.get("human_input") if isinstance(dest, dict) else None
    if isinstance(human_input, dict):
        ident = human_input.get("request_id") or human_input.get("operation_id")
        if isinstance(ident, str) and ident:
            return attention_collapse_id(ident)
    dismiss_req = payload.get("hermex.dismiss_request_id") if isinstance(payload, dict) else None
    if isinstance(dismiss_req, str) and dismiss_req:
        return attention_collapse_id(dismiss_req)
    if payload.get("hermex.status") in ATTENTION:
        digest = hashlib.sha256(f"hermex-att:{sub_id}:{run_id}:{event_id}".encode("utf-8")).hexdigest()[:48]
        return f"att-{digest}"
    return reply_collapse_id(scope_key, run_id)


def _alert_interruption(status: str, *, category: str | None = None, origin_kind: str = "") -> tuple[str, float, bool]:
    """Return ``(interruption_level, relevance_score, audible)`` for an alert notification."""
    if status in ATTENTION:
        return "time-sensitive", 1.0, True
    if status == "complete" and category == "attention":
        # Producer/Bot Chat [NEEDS YOU] alert: time-sensitive so it breaks through Focus.
        return "time-sensitive", 0.95, True
    if status == "failed":
        return "active", 0.8, True
    if status == "complete":
        if origin_kind in QUIET_ORIGIN_KINDS:
            return "passive", 0.2, False
        return "active", 0.7, True
    return "passive", 0.1, False


def alert_payload(subscription, run, scope, preview=None, *, category=None, origin_kind=""):
    previews = bool(subscription["preview_enabled"])
    alert = preview.alert(run["status"]) if previews and preview else generic_alert(run["status"])
    if long_completion(run):
        alert["subtitle"] = "Done · " + completion_summary(run, preview)
    effective_origin = origin_kind or str(run.get("origin_kind") or "")
    interruption, relevance, audible = _alert_interruption(
        run["status"], category=category, origin_kind=effective_origin,
    )
    # thread-id is the opaque scope digest, so one chat stacks as one thread without naming it.
    aps = {
        "alert": alert,
        "interruption-level": interruption,
        "relevance-score": relevance,
        "mutable-content": 1,
        "thread-id": scope.key,
    }
    if audible:
        aps["sound"] = "default"
    dest = destination(subscription, scope, run["run_id"])
    reply_row_id = None
    stored_sid = ""
    if run["status"] == "complete" and scope.surface != "connection":
        aps["content-available"] = 1
        raw_row_id = preview.reply_row_id if preview is not None else None
        if type(raw_row_id) is int and raw_row_id > 0:
            reply_row_id = raw_row_id
            dest["reply_row_id"] = reply_row_id
        stored_sid = _valid_stored_session_id(preview.stored_session_id if preview is not None else "")
        if scope.surface == "native" and stored_sid:
            dest["stored_session_id"] = stored_sid
    payload = {"aps": aps, "hermex.destination": dest,
               "hermex.status": run["status"], "hermex.run_started_at": run["started_at"],
               "hermex.updated_at": run["updated_at"]}
    if preview and preview.attention and run["status"] in ATTENTION:
        attention = preview.attention
        target = attention["primary"]
        aps["category"] = target["category"]
        if target["category"] == "HERMEX_SECURE_INPUT_V1":
            aps["alert"] = generic_alert(run["status"])
        readable_request = (
            previews
            and target["category"] != "HERMEX_SECURE_INPUT_V1"
            and bool(preview_text(preview.ask, 240))
        )
        payload["hermex.destination"]["human_input"] = (
            _copy_input(target) if readable_request else _strip_once(target)
        )
        payload["hermex.pending_count"] = attention["count"]
        payload["hermex.nearest_expires_at"] = attention["nearest_expires_at"]
    if (ident := agent_id(scope.profile)) is not None:
        payload["hermex.agent_id"] = ident
    if run["status"] in INPUT_KINDS:
        payload["hermex.input_kind"] = INPUT_KINDS[run["status"]]
    if (
        subscription["preview_enabled"]
        and run["status"] == "complete"
        and scope.surface != "connection"
        and preview is not None
        and preview.reply
        and type(reply_row_id) is int
        and reply_row_id > 0
    ):
        _attach_inline_reply(
            payload, run, scope, preview,
            reply_row_id=reply_row_id, stored_session_id=stored_sid,
        )
    return payload


def resolved_alert_payload(subscription, scope, run_id, request_id, *,
                           method="", reason="resolved", resolved_on="", preview_title=""):
    """Passive in-place replacement for a resolved/cancelled ask; strips actionable category & sound."""
    previews = bool(subscription["preview_enabled"])
    title = (preview_text(preview_title, 80) if previews and preview_title else "") or GENERIC_TITLE
    clean_where = preview_text(resolved_on, 40) if previews and resolved_on else ""
    if not previews:
        body = "Request handled."
    elif reason == "timeout":
        body = "Request expired."
    elif reason != "resolved":
        body = "Request cancelled."
    elif clean_where:
        verb = "Handled" if method not in {"approval", "clarify"} else (
            "Resolved" if method == "approval" else "Answered"
        )
        body = f"{verb} on {clean_where}."
    else:
        body = "Handled."
    aps = {
        "alert": {"title": title, "body": body},
        "interruption-level": "passive",
        "relevance-score": 0.0,
        "mutable-content": 1,
        "thread-id": scope.key,
    }
    # Strictly no sound and no actionable category so iOS strips Allow/Deny/Reply buttons on 3.31.2+.
    payload = {
        "aps": aps,
        "hermex.destination": destination(subscription, scope, run_id),
        "hermex.status": "resolved",
        "hermex.dismiss_request_id": request_id,
        "hermex.resolved_reason": reason if reason in {"resolved", "timeout", "interrupted", "cancelled"} else "resolved",
    }
    if (ident := agent_id(scope.profile)) is not None:
        payload["hermex.agent_id"] = ident
    return payload


def dismiss_hint_payload(request_id, collapse_id, *, reason="resolved"):
    """Content-free priority-5 background hint so 3.31.3 removes the answered alert; 3.31.2 ignores safely."""
    return {
        "aps": {"content-available": 1},
        "hermex.dismiss": {
            "version": 1,
            "request_id": request_id,
            "collapse_id": collapse_id,
            "reason": reason if reason in {"resolved", "timeout", "interrupted", "cancelled"} else "resolved",
        },
    }


def _sanitize_crew(raw_crew):
    """Up to 4 crew members ``[{id, name?, label, done}]``; never invent a helper name."""
    if not isinstance(raw_crew, (list, tuple)):
        return []
    out = []
    for entry in raw_crew:
        if not isinstance(entry, dict):
            continue
        ident = preview_text(str(entry.get("id") or ""), 40)
        label = preview_text(str(entry.get("label") or ""), 40)
        if not ident or not label:
            continue
        item = {"id": ident, "label": label, "done": bool(entry.get("done", False))}
        raw_name = entry.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            clean_name = preview_text(raw_name, 32)
            if clean_name:
                item["name"] = clean_name
        out.append(item)
        if len(out) >= 4:
            break
    return out


def _sanitize_ask_detail(raw_ask):
    """Redacted optional ``{title?, command?, where?, why?}`` card context; never raw secrets."""
    if not isinstance(raw_ask, dict):
        return None
    limits = (("title", 80), ("command", 140), ("where", 64), ("why", 120))
    out = {}
    for key, limit in limits:
        val = raw_ask.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = preview_text(val, limit)
            if cleaned:
                out[key] = cleaned
    return out or None


def _nonempty_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _copy_input(target):
    """Return a shallow copy of *target* with a copied ``allowed_actions`` list when present."""
    if not isinstance(target, dict):
        return target
    actions = target.get("allowed_actions")
    if isinstance(actions, (list, tuple)):
        return {**target, "allowed_actions": list(actions)}
    return dict(target)


def _strip_once(target):
    """Return a copy of *target* with ``'once'`` removed from a copy of ``allowed_actions``."""
    if not isinstance(target, dict):
        return target
    actions = target.get("allowed_actions")
    if not isinstance(actions, (list, tuple)) or "once" not in actions:
        return _copy_input(target)
    return {**target, "allowed_actions": [a for a in actions if a != "once"]}


def strip_alert_once(payload):
    """Remove ``'once'`` from an alert payload's ``human_input`` without mutating shared inputs."""
    if not isinstance(payload, dict):
        return
    dest = payload.get("hermex.destination")
    if not isinstance(dest, dict):
        return
    hi = dest.get("human_input")
    if isinstance(hi, dict):
        actions = hi.get("allowed_actions")
        if isinstance(actions, (list, tuple)) and "once" in actions:
            dest["human_input"] = _strip_once(hi)


def _has_readable_activity_text(content, *, status: str, profile: str = "default") -> bool:
    """True when a Live Activity ``content-state`` carries readable approval text (title, command, summary, or ask)."""
    if not isinstance(content, dict) or not content.get("previewsEnabled"):
        return False
    ask = content.get("ask")
    if isinstance(ask, dict) and (_nonempty_text(ask.get("title")) or _nonempty_text(ask.get("command"))):
        return True
    if _nonempty_text(content.get("alertSummary")):
        return True
    activity = content.get("currentActivity")
    if not _nonempty_text(activity):
        return False
    if content.get("activityExpired") or content.get("closedReason") in CLOSED_LINES:
        return False
    effective_status = content.get("status") if content.get("status") in LABELS else status
    generic_lines = {
        "Open the chat for the latest",
        *CLOSED_LINES.values(),
        *LABELS.values(),
    }
    if effective_status in LABELS:
        generic_lines.add(generic_activity_line(effective_status, profile))
        generic_lines.add(generic_activity_line(effective_status, content.get("agentID") or ""))
    return activity not in generic_lines


def _offered_input(preview, shown_ask, *, has_readable_text=False):
    """The primary request a card offers; Allow goes without readable text or beside an inexact command."""
    target = preview.attention["primary"]
    if not has_readable_text:
        return _strip_once(target)
    raw_command = preview.ask_detail.get("command") if isinstance(preview.ask_detail, dict) else None
    if isinstance(raw_command, str) and raw_command.strip():
        shown = (shown_ask or {}).get("command")
        if shown != raw_command:
            return _strip_once(target)
    return _copy_input(target)


def _sanitize_choices(raw_choices):
    """Up to 2 short scrubbed answers, at most 18 characters each."""
    if not isinstance(raw_choices, (list, tuple)):
        return []
    out = []
    for choice in raw_choices:
        if not isinstance(choice, str) or not choice.strip():
            continue
        cleaned = preview_text(choice, 18)
        if cleaned and cleaned not in out:
            out.append(cleaned)
        if len(out) >= 2:
            break
    return out


def _valid_portrait_key(value, profile):
    if isinstance(value, str) and value.lower() in AGENT_IDS.values():
        return value.lower()
    return agent_id(profile)


def enforce_apns_budget(payload: dict, *, status: str, profile: str = "default") -> dict:
    """Guarantee any APNs payload fits strictly within Apple's 4 KB limit (4000-byte budget including event_id)."""
    if _apns_payload_wire_bytes(payload) <= MAX_APNS_PAYLOAD_BYTES:
        return payload
    aps = payload.get("aps")
    if not isinstance(aps, dict):
        return payload
    content = aps.get("content-state")
    if isinstance(content, dict):
        had_ask_command = isinstance(content.get("ask"), dict) and _nonempty_text(content["ask"].get("command"))
        # Shed optional 3.31.3 Live Activity presentation fields first, lowest priority first.
        if "crew" in content:
            while content["crew"] and _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES:
                content["crew"].pop()
            if not content["crew"] or _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES:
                content.pop("crew", None)
        if _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES and isinstance(content.get("ask"), dict):
            for field in ("why", "where", "command", "title"):
                content["ask"].pop(field, None)
                if _apns_payload_wire_bytes(payload) <= MAX_APNS_PAYLOAD_BYTES:
                    break
            if not content["ask"] or _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES:
                content.pop("ask", None)
        for field in ("choices", "lastStep", "resolvedOn", "alertSummary", "stageLabel"):
            if _apns_payload_wire_bytes(payload) <= MAX_APNS_PAYLOAD_BYTES:
                break
            content.pop(field, None)
        if _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES and content.get("responseExcerpt"):
            content["responseExcerpt"] = ""
        if _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES:
            if status in LABELS:
                content["currentActivity"] = generic_activity_line(status, profile)
            content["sessionTitle"] = GENERIC_TITLE
        if _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES and aps.get("event") == "start":
            if isinstance(aps.get("attributes"), dict):
                aps["attributes"]["sessionTitle"] = GENERIC_TITLE
            if isinstance(aps.get("alert"), dict):
                aps["alert"] = {"title": agent_name(profile), "body": generic_activity_line(status, profile)}
        lost_ask_command = had_ask_command and not (
            isinstance(content.get("ask"), dict) and _nonempty_text(content["ask"].get("command"))
        )
        if isinstance(content.get("pendingInput"), dict) and (
            lost_ask_command or not _has_readable_activity_text(content, status=status, profile=profile)
        ):
            content["pendingInput"] = _strip_once(content["pendingInput"])
        return payload

    # Alert payload shedding.
    if "hermex.reply" in payload:
        payload.pop("hermex.reply", None)
    if _apns_payload_wire_bytes(payload) > MAX_APNS_PAYLOAD_BYTES and "alert" in aps:
        if status == "resolved":
            aps["alert"] = {"title": GENERIC_TITLE, "body": "Request handled."}
        elif status in GENERIC_ALERT_BODIES:
            aps["alert"] = generic_alert(status)
            strip_alert_once(payload)
    return payload


def content_state(run, scope, *, preview=None, previews=False):
    """Content-state v1 keys (decodable by every shipped app) plus optional v2/3.31.3 keys.

    The app's U1 decoder (AgentRunActivityAttributes.ContentState) reads ``agentCount`` and
    ``plan`` {completed, total}; title and step ride the v1 ``sessionTitle``/``currentActivity``.
    ``contentVersion``, ``previewsEnabled``, ``agentID``, ``inputKind``, ``portraitKey``,
    ``lastStep``, ``crew``, ``ask``, ``choices``, and ``resolvedOn`` are strictly optional
    additive camelCase keys that 3.31.2's Codable decoder safely ignores.
    """
    status = run["status"]
    final = status in TERMINAL
    preview = preview or AlertPreview()
    content = {"sessionID": scope.session_id, "sessionTitle": GENERIC_TITLE,
        "status": status, "currentActivity": generic_activity_line(status, scope.profile), "responseExcerpt": "",
        "startedAt": run["started_at"] - SWIFT_EPOCH, "updatedAt": run["updated_at"] - SWIFT_EPOCH,
        "isStale": False, "isFinal": final,
        "contentVersion": CONTENT_VERSION, "previewsEnabled": bool(previews)}
    if status == "usingTool":
        content["verb"] = tool_verb(preview.tool)
    elif status in {"starting", "thinking", "responding"}:
        content["verb"] = "writing" if status == "responding" else "thinking"
    if (ident := agent_id(scope.profile)) is not None:
        content["agentID"] = ident
    if (pkey := _valid_portrait_key(preview.portrait_key, scope.profile)) is not None:
        content["portraitKey"] = pkey
    if status in INPUT_KINDS:
        content["inputKind"] = INPUT_KINDS[status]
    if not final and (agents := _count(preview.agents)):
        content["agentCount"] = agents
    if (total := _count(preview.plan_total)):
        content["plan"] = {"completed": min(_count(preview.plan_done), total), "total": total}
    is_secure = bool(
        preview.attention
        and status in ATTENTION
        and preview.attention["primary"]["category"] == "HERMEX_SECURE_INPUT_V1"
    )
    if not final and not is_secure:
        raw_alert_cat = preview.alert_category.strip().lower() if isinstance(preview.alert_category, str) else ""
        if raw_alert_cat in BLOCKING_ALERT_CATEGORIES:
            content["alertCategory"] = raw_alert_cat
    ask_text = ""
    if previews:
        if title := preview_text(preview.title, 80):
            content["sessionTitle"] = title
        if status in ATTENTION and (ask := preview_text(preview.ask, 64)):
            ask_text = ask
            content["currentActivity"] = ask
        elif not final and (step := preview_text(preview.step, 40)):
            content["currentActivity"] = step
        if not final and not is_secure:
            if stage := preview_text(preview.stage_label or preview.step, 64):
                content["stageLabel"] = stage
            if "alertCategory" in content:
                summary_src = preview.alert_summary or (preview.ask if content["alertCategory"] == "approval" else "")
                if summary := preview_text(summary_src, 64):
                    content["alertSummary"] = summary
            if last_step := preview_text(preview.last_step, 48):
                content["lastStep"] = last_step
            if crew := _sanitize_crew(preview.crew):
                content["crew"] = crew
            if resolved_on := preview_text(preview.resolved_on, 32):
                content["resolvedOn"] = resolved_on
        if status in ATTENTION and not is_secure:
            if ask_detail := _sanitize_ask_detail(preview.ask_detail):
                content["ask"] = ask_detail
            if choices := _sanitize_choices(preview.choices):
                content["choices"] = choices
        if status == "complete":
            content["responseExcerpt"] = first_line(preview.reply, 140)
    if preview.attention and status in ATTENTION:
        shown_ask = content.get("ask")
        has_readable_text = bool(
            previews
            and not is_secure
            and not run.get("activity_expired")
            and run.get("closed_reason") not in CLOSED_LINES
            and (
                (isinstance(shown_ask, dict) and (_nonempty_text(shown_ask.get("title")) or _nonempty_text(shown_ask.get("command"))))
                or _nonempty_text(content.get("alertSummary"))
                or bool(ask_text)
            )
        )
        content["pendingCount"] = preview.attention["count"]
        content["pendingInput"] = _offered_input(preview, shown_ask, has_readable_text=has_readable_text)
        content["nearestExpiresAt"] = preview.attention["nearest_expires_at"]
        if is_secure:
            for field in ("stageLabel", "alertCategory", "alertSummary", "lastStep", "crew", "ask", "choices", "resolvedOn"):
                content.pop(field, None)
            content.update(sessionTitle=GENERIC_TITLE, currentActivity=generic_activity_line(status, scope.profile),
                           responseExcerpt="", previewsEnabled=False)
    if status == "failed":
        content["errorSummary"] = "Open the chat for details."
    if run.get("activity_expired"):
        content["activityExpired"] = True
        content["currentActivity"] = "Open the chat for the latest"
    if run.get("closed_reason") in CLOSED_LINES:
        content["closedReason"] = run["closed_reason"]
        content["currentActivity"] = CLOSED_LINES[run["closed_reason"]]
    return content


def redact_content_state(content, profile):
    """Dispatch-time privacy: a device that turned previews off gets no title, step, crew, ask or excerpt."""
    if not isinstance(content, dict):
        return
    if isinstance(content.get("pendingInput"), dict):
        content["pendingInput"] = _strip_once(content["pendingInput"])
    if not content.get("previewsEnabled"):
        return
    status = content.get("status")
    content.update(sessionTitle=GENERIC_TITLE, responseExcerpt="", previewsEnabled=False)
    for field in ("stageLabel", "alertSummary", "lastStep", "crew", "ask", "choices", "resolvedOn"):
        content.pop(field, None)
    if status in LABELS and content.get("currentActivity") not in CLOSED_LINES.values():
        content["currentActivity"] = generic_activity_line(status, profile)


def activity_payload(run, scope, now, *, preview=None, previews=False, dismissal_after=120):
    final = run["status"] in TERMINAL
    aps = {"timestamp": int(run["updated_at"]), "event": "end" if final else "update",
           "content-state": content_state(run, scope, preview=preview, previews=previews),
           "relevance-score": 100 if run["status"] in ATTENTION else 0 if final else 10}
    from .mobile_push_attention import freshness
    aps["dismissal-date" if final else "stale-date"] = int(run["updated_at"] + dismissal_after) if final else freshness(aps, now)
    return enforce_apns_budget({"aps": aps}, status=run["status"], profile=scope.profile)


def _start_alert(run, scope, preview, *, previews=False):
    """Silent push-to-start alert (required by Apple ActivityKit docs); strictly no sound key."""
    name = agent_name(scope.profile)
    status = run["status"]
    is_secure = bool(
        preview and preview.attention and status in ATTENTION
        and preview.attention["primary"]["category"] == "HERMEX_SECURE_INPUT_V1"
    )
    if not previews or is_secure or preview is None:
        return {"title": name, "body": generic_activity_line(status, scope.profile)}
    if status in ATTENTION:
        ask = preview_text(preview.ask, 120)
        return {"title": name, "body": ask or generic_activity_line(status, scope.profile)}
    chat_title = preview_text(preview.title, 60)
    body = f"Working on {chat_title}" if chat_title else generic_activity_line(status, scope.profile)
    return {"title": name, "body": body}


def start_payload(subscription, run, scope, now, *, preview=None, previews=False):
    """Push-to-start (iOS 17.2+): attributes decode as AgentRunActivityAttributes.

    Includes ``input-push-token: 1`` and a silent ``alert`` (no ``sound`` key) per Apple's
    ActivityKit push-to-start requirements so server-started cards wake reliably and return
    their rotating per-activity update token.
    """
    preview = preview or AlertPreview()
    title = (preview_text(preview.title, 80) if previews else "") or GENERIC_TITLE
    attributes = {"sessionID": scope.session_id, "sessionTitle": title,
                  "startedAt": run["started_at"] - SWIFT_EPOCH}
    attributes["nativeDestination" if scope.surface == "native" else "chatsDestination"] = destination(
        subscription, scope, run["run_id"])
    state = content_state(run, scope, preview=preview, previews=previews)
    aps = {"timestamp": int(now), "event": "start",
           "input-push-token": 1,
           "alert": _start_alert(run, scope, preview, previews=previews),
           "content-state": state,
           "attributes-type": "AgentRunActivityAttributes", "attributes": attributes,
           "relevance-score": 100 if run["status"] in ATTENTION else 10}
    from .mobile_push_attention import freshness
    aps["stale-date"] = freshness(aps, now)
    return enforce_apns_budget({"aps": aps}, status=run["status"], profile=scope.profile)


def redact_start(aps, profile):
    if not isinstance(aps, dict):
        return
    content = aps.get("content-state")
    if not isinstance(content, dict):
        return
    if not content.get("previewsEnabled"):
        redact_content_state(content, profile)
        return
    status = content.get("status", "starting")
    redact_content_state(content, profile)
    if isinstance(aps.get("attributes"), dict):
        aps["attributes"]["sessionTitle"] = GENERIC_TITLE
    if isinstance(aps.get("alert"), dict):
        aps["alert"] = {"title": agent_name(profile), "body": generic_activity_line(status if status in LABELS else "starting", profile)}
