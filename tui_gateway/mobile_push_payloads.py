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


def alert_payload(subscription, run, scope, preview=None):
    alert = preview.alert(run["status"]) if subscription["preview_enabled"] and preview else generic_alert(run["status"])
    if long_completion(run):
        alert["subtitle"] = "Done · " + completion_summary(run, preview)
    # thread-id is the opaque scope digest, so one chat stacks as one thread without naming it.
    aps = {"alert": alert, "sound": "default", "mutable-content": 1, "thread-id": scope.key}
    dest = destination(subscription, scope, run["run_id"])
    if run["status"] == "complete" and scope.surface != "connection":
        aps["content-available"] = 1
        reply_row_id = preview.reply_row_id if preview is not None else None
        if type(reply_row_id) is int and reply_row_id > 0:
            dest["reply_row_id"] = reply_row_id
    payload = {"aps": aps, "hermex.destination": dest,
               "hermex.status": run["status"], "hermex.run_started_at": run["started_at"],
               "hermex.updated_at": run["updated_at"]}
    if preview and preview.attention and run["status"] in ATTENTION:
        attention = preview.attention
        target = attention["primary"]
        aps["category"] = target["category"]
        payload["hermex.destination"]["human_input"] = target
        payload["hermex.pending_count"] = attention["count"]
        payload["hermex.nearest_expires_at"] = attention["nearest_expires_at"]
        if target["category"] == "HERMEX_SECURE_INPUT_V1":
            aps["alert"] = generic_alert(run["status"])
    if (ident := agent_id(scope.profile)) is not None:
        payload["hermex.agent_id"] = ident
    if run["status"] in INPUT_KINDS:
        payload["hermex.input_kind"] = INPUT_KINDS[run["status"]]
    return payload


def content_state(run, scope, *, preview=None, previews=False):
    """Content-state v1 keys (decodable by every shipped app) plus optional v2 keys.

    The app's U1 decoder (AgentRunActivityAttributes.ContentState) reads ``agentCount`` and
    ``plan`` {completed, total}; title and step ride the v1 ``sessionTitle``/``currentActivity``.
    ``contentVersion``, ``previewsEnabled``, ``agentID`` and ``inputKind`` are additive extras
    that decoder ignores; ``previewsEnabled`` also marks a payload dispatch must redact.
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
    if previews:
        if title := preview_text(preview.title, 80):
            content["sessionTitle"] = title
        if status in ATTENTION and (ask := preview_text(preview.ask, 64)):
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
        if status == "complete":
            content["responseExcerpt"] = first_line(preview.reply, 140)
    if preview.attention and status in ATTENTION:
        content["pendingCount"] = preview.attention["count"]
        content["pendingInput"] = preview.attention["primary"]
        content["nearestExpiresAt"] = preview.attention["nearest_expires_at"]
        if is_secure:
            content.pop("stageLabel", None)
            content.pop("alertCategory", None)
            content.pop("alertSummary", None)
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
    """Dispatch-time privacy: a device that turned previews off gets no title, step or excerpt."""
    if not isinstance(content, dict) or not content.get("previewsEnabled"):
        return
    status = content.get("status")
    content.update(sessionTitle=GENERIC_TITLE, responseExcerpt="", previewsEnabled=False)
    content.pop("stageLabel", None)
    content.pop("alertSummary", None)
    if status in LABELS and content.get("currentActivity") not in CLOSED_LINES.values():
        content["currentActivity"] = generic_activity_line(status, profile)


def activity_payload(run, scope, now, *, preview=None, previews=False):
    final = run["status"] in TERMINAL
    aps = {"timestamp": int(run["updated_at"]), "event": "end" if final else "update",
           "content-state": content_state(run, scope, preview=preview, previews=previews),
           "relevance-score": 100 if run["status"] in ATTENTION else 0 if final else 10}
    from .mobile_push_attention import freshness
    aps["dismissal-date" if final else "stale-date"] = int(run["updated_at"] + 120) if final else freshness(aps, now)
    return {"aps": aps}


def start_payload(subscription, run, scope, now, *, preview=None, previews=False):
    """Push-to-start (iOS 17.2+): attributes decode as AgentRunActivityAttributes."""
    preview = preview or AlertPreview()
    title = (preview_text(preview.title, 80) if previews else "") or GENERIC_TITLE
    attributes = {"sessionID": scope.session_id, "sessionTitle": title,
                  "startedAt": run["started_at"] - SWIFT_EPOCH}
    attributes["nativeDestination" if scope.surface == "native" else "chatsDestination"] = destination(
        subscription, scope, run["run_id"])
    # No ``alert``: the activity appears silently. A run the user did not start is not worth a banner,
    # and the "Done" alert follows when it finishes.
    aps = {"timestamp": int(now), "event": "start",
           "content-state": content_state(run, scope, preview=preview, previews=previews),
           "attributes-type": "AgentRunActivityAttributes", "attributes": attributes,
           "relevance-score": 10, "stale-date": int(now + 120)}
    return {"aps": aps}


def redact_start(aps, profile):
    if not isinstance(aps, dict) or not (aps.get("content-state") or {}).get("previewsEnabled"):
        return
    redact_content_state(aps["content-state"], profile)
    if isinstance(aps.get("attributes"), dict):
        aps["attributes"]["sessionTitle"] = GENERIC_TITLE
