"""Safe attention projection, never an answer authority or a credential-bearing queue.

Descriptors are selectors for a fresh owner-authenticated read. The canonical registry and
compute mirrors own srqs; only connector sequence tombstones are retained between events.
"""
import math
import re
import unicodedata
from pathlib import PurePath

from agent.redact import REDACTION_UNAVAILABLE, redact_for_egress

from .human_input import HUMAN_METHODS, SECURE_METHODS, approval_quick_once
from .mobile_push_payloads import preview_text

CATEGORIES = {"approval": "HERMEX_APPROVAL_V1", "clarify": "HERMEX_QUESTION_V1",
              "connection.request": "HERMEX_SETUP_V1"}
SECURE_CATEGORY = "HERMEX_SECURE_INPUT_V1"
# Producer text that asks for or discusses a credential never reaches a Lock Screen.
_CREDENTIAL_WORDS = re.compile(
    r"(?<![a-z])(?:pass(?:word|wd|code|phrase)|credential|secret|token|otp|pin|cvv|cvc|(?:api|private)[ _-]?key"
    r"|(?:verification|one[ _-]?time|security|2fa|mfa)[ _-]?code)s?(?![a-z])", re.IGNORECASE)
_APPROVAL_LABELS = {"access": "Open a folder", "network": "Connect to a site",
                    "mcp_trust": "Use a connected tool", "mcp_elicitation": "Answer a connected tool"}
_RISK_CLASSES = frozenset({"read_only", "destructive", "sensitive", "unknown"})


def _time(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def descriptor(frame):
    """Explicit metadata allowlist; never copy a producer's dict into a persisted payload."""
    method, params = frame.get("method"), frame.get("params", {})
    if method not in HUMAN_METHODS or not isinstance(params, dict):
        return None
    ident, epoch, revision = frame.get("id"), params.get("request_epoch"), params.get("request_revision")
    canonical = isinstance(ident, str) and isinstance(epoch, str) and isinstance(revision, int)
    category = SECURE_CATEGORY if method in SECURE_METHODS else CATEGORIES[method]
    target = {"version": 1, "request_id": ident, "method": method,
              "session_id": params.get("session_id", ""), "request_epoch": epoch,
              "request_revision": revision, "created_at": _time(params.get("created_at")),
              "expires_at": _time(params.get("expires_at")), "category": category,
              "allowed_actions": ["open_securely"] if method in SECURE_METHODS else ["open"]}
    if not canonical:
        target.pop("request_epoch")
        target.pop("request_revision")
        return target  # generic attention/open only for legacy producers
    if method == "approval":
        choices = params.get("choices") or []
        if "deny" in choices:
            target["allowed_actions"] += ["deny", "suggest"]
        if approval_quick_once(params):
            target["allowed_actions"].append("once")
    elif method == "clarify":
        remaining = [q for q in params.get("questions", []) if q.get("qid") not in (params.get("answers") or {})]
        if remaining:
            target["question_id"] = remaining[0]["qid"]
        if len(remaining) == 1 and not remaining[0].get("multi_select"):
            target["allowed_actions"] += ["reply", "skip"]
    return target


def note_connection(session, event, payload, now):
    """Monotonic per-operation metadata, including tombstones; never targets, env or URLs."""
    if event not in {"connection.request", "connection.update"}:
        return
    ident, seq = payload.get("op_id"), payload.get("seq")
    if not isinstance(ident, str) or not isinstance(seq, int):
        return
    operations = session.setdefault("_mobile_push_operations", {})
    previous = operations.get(ident)
    if previous is not None and previous["request_revision"] >= seq:
        return
    from .server_requests import inbox_epoch
    secure = any(t.get("required_env") for t in payload.get("targets", []) if isinstance(t, dict))
    operations[ident] = {"version": 1, "operation_id": ident, "method": "connection.request",
        "request_epoch": inbox_epoch(), "request_revision": seq,
        "created_at": previous["created_at"] if previous else now,
        "expires_at": _time(payload.get("deadline_at")),
        "category": SECURE_CATEGORY if secure else CATEGORIES["connection.request"],
        "allowed_actions": ["open_securely"] if secure else ["open"],
        "settled": bool(payload.get("settled") or payload.get("settled_at"))}


def request_frames(session, sid):
    from .server_requests import open_requests
    frames = {frame["id"]: frame for frame in open_requests(sid)}
    frames.update(session.get("_compute_host_open_requests") or {})
    legacy = session.get("_compute_host_open_request")
    if legacy:
        frames.setdefault(legacy["id"], legacy)
    retired = session.get("_mobile_push_retired_requests", set())
    return {ident: frame for ident, frame in frames.items()
            if ident not in retired and frame.get("replayable", True)}


def pending_projection(session, sid, now):
    frames = request_frames(session, sid)
    targets = [target for frame in frames.values() if (target := descriptor(updated_frame(session, frame))) is not None]
    targets += [{k: v for k, v in target.items() if k != "settled"} | {"session_id": sid}
                for target in session.get("_mobile_push_operations", {}).values() if not target["settled"]]
    targets = [t for t in targets if t["expires_at"] is None or t["expires_at"] > now]
    targets.sort(key=lambda t: (t["created_at"] or 0, t.get("request_id", t.get("operation_id", ""))))
    return targets


def note_update(session, event, payload):
    updates = session.setdefault("_mobile_push_request_updates", {})
    if event == "request.cancel" and payload.get("method") in HUMAN_METHODS:
        updates.pop(payload.get("id"), None)
        session.setdefault("_mobile_push_retired_requests", set()).add(payload.get("id"))
    elif event == "request.updated":
        ident = payload.get("id")
        mirrors = session.get("_compute_host_open_requests", {})
        if ident not in mirrors and (session.get("_compute_host_open_request") or {}).get("id") != ident:
            return
        previous = updates.get(ident, {})
        if payload.get("request_revision", 0) > previous.get("request_revision", 0):
            updates[ident] = {key: payload[key] for key in (
                "request_epoch", "request_revision", "remaining_question_ids")}


def updated_frame(session, frame):
    update = session.get("_mobile_push_request_updates", {}).get(frame["id"])
    params = frame["params"]
    if (update and update["request_epoch"] == params.get("request_epoch")
            and update["request_revision"] > params.get("request_revision", 0)):
        locked = {q["qid"]: None for q in params.get("questions", [])
                  if q["qid"] not in update["remaining_question_ids"]}
        return {**frame, "params": {**params, "answers": locked, "request_revision": update["request_revision"]}}
    return frame


def payment_preview(payment):
    """Only non-secret Pay display fields; delivery still requires preview consent."""
    from urllib.parse import urlsplit
    host = urlsplit(str(payment.get("origin") or "")).hostname or "this site"
    total = payment.get("total") if isinstance(payment.get("total"), dict) else None
    head = f"Approve {total.get('display')} at {host}?" if total and total.get("display") else \
        f"Approve card fill at {host}?"
    card = payment.get("card") if isinstance(payment.get("card"), dict) else {}
    tail = str(card.get("label") or "card")
    if card.get("last4"):
        tail += f" ••{card['last4']}"
    lines = payment.get("lines") if isinstance(payment.get("lines"), list) else []
    if lines:
        tail += f" · {len(lines)} item{'s' if len(lines) != 1 else ''}"
    return f"{head} {tail}"


def target_id(target):
    """Canonical selector identifier for an attention descriptor (request_id or operation_id)."""
    if not isinstance(target, dict):
        return ""
    ident = target.get("request_id") or target.get("operation_id")
    return ident if isinstance(ident, str) else ""


def display_text(value, limit):
    """Scrubbed, bounded display copy: the only form of request text a run may persist.

    The WHOLE value is redacted before any cut, so a secret straddling the limit cannot survive in
    part. Hidden characters go first and the flattened copy is redacted again: either could split a
    credential's name from its value.
    """
    if not isinstance(value, str) or not value.strip():
        return ""
    visible = "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cf"} or c.isspace())
    clean = redact_for_egress(preview_text(redact_for_egress(visible, urls=True), 8192), urls=True)
    return "" if REDACTION_UNAVAILABLE in clean else preview_text(clean, limit)


def _mentions_credential(*values):
    return any(isinstance(value, str) and _CREDENTIAL_WORDS.search(value) for value in values)


# A path that starts at a root, home or drive (its folders may hold spaces), or any other run of text.
_ROOTED = r"(?:~[\w.-]*|\.{1,2}|[A-Za-z]:)?[\\/]"
_PATH_OR_WORD = re.compile(rf"(?:{_ROOTED}[^\s\"'`<>(),;=]*(?: (?:[^\s\"'`<>(),;=/\\~]+ ){{0,2}}[^\s\"'`<>(),;=/\\~]+[\\/][^\s\"'`<>(),;=]*)*"
                           r"|[^\s\"'`<>(),;=]+)")


def _file_names_only(text, *, relative=True):
    """Each path becomes its last part: a Lock Screen may say what is changed, not where it is kept."""
    def name(match):
        word = match[0]
        parts = [part for part in re.split(r"[\\/]", word) if part]
        if not parts or "://" in word:
            return word
        is_path = re.search(rf"(?:^|:){_ROOTED}", word) or relative and (
            len(parts) > 2 or len(parts) == 2 and "." in parts[-1].rstrip(".:"))
        return parts[-1] if is_path else word
    return _PATH_OR_WORD.sub(name, text)


def _approval_text(params, value, limit):
    """Producer-written approval text for display, or "" when it repeats the command verbatim."""
    if not isinstance(value, str):
        return ""
    text, command = " ".join(value.split()), " ".join(str(params.get("command") or "").split())
    if command and re.search(rf"(?<!\w){re.escape(command)}(?!\w)", text):
        return ""
    # The scanner's own copy lists words with slashes ("credential/SSH/shell-rc path").
    return display_text(_file_names_only(value, relative=not _is_scanner_copy(params, value)), limit)


def _is_scanner_copy(params, description):
    """The command scanner's own fixed words name a risk; its keys ARE its description."""
    return bool(description) and description == "; ".join(map(str, params.get("pattern_keys") or ()))


def _is_private_approval(params):
    """Flagged sensitive, or worded like a credential prompt: only the generic copy may leave."""
    if bool(params.get("sensitive")) or params.get("risk") == "sensitive":
        return True
    description = params.get("description")
    # Any other wording than the scanner's is a tool's or a connected server's.
    if _is_scanner_copy(params, description):
        description = None
    # An elicitation's "command" is the question a connected server asks.
    elicitation = params.get("kind") == "mcp_elicitation" or str(params.get("surface") or "").startswith("mcp-elicitation")
    return _mentions_credential(description, params.get("tool_name"), params.get("command") if elicitation else None)


def _approval_label(params):
    """What kind of thing an undescribed approval allows; never the command itself."""
    tool = params.get("tool_name")
    kind = params.get("kind") or ("tool" if tool and tool != "terminal" else "command")
    if kind == "network" and (host := _approval_text(params, params.get("label") or params.get("host"), 60)):
        return f"Connect to {host}"
    if kind == "tool" and isinstance(tool, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", tool):
        return f"Use {tool.split('__')[-1].replace('_', ' ')}"
    return _APPROVAL_LABELS.get(kind, "Run a command")


def _approval_summary(params, limit=240):
    """The approval's own description, a plain label without one, or "" to keep the generic copy."""
    if is_payment_approval(params):
        payment = params.get("payment")
        return display_text(payment_preview(payment), limit) if isinstance(payment, dict) else ""
    if _is_private_approval(params):
        return ""
    return _approval_text(params, params.get("description"), limit) or display_text(_approval_label(params), limit)


def _matched_frame(session, sid, target):
    """The open request *target* selects, at its current revision and unanswered question, or None.

    Secure prompts never match: nothing about them may be projected.
    """
    if not isinstance(target, dict) or target.get("category") == SECURE_CATEGORY:
        return None
    frame = request_frames(session, sid).get(target.get("request_id"))
    if frame is None:
        return None
    frame = updated_frame(session, frame)
    return frame if descriptor(frame) == target else None


def _current_question(frame, target):
    return next((q for q in frame["params"].get("questions", []) if q.get("qid") == target.get("question_id")), {})


def input_preview_for_target(session, sid, target):
    frame = _matched_frame(session, sid, target)
    if frame is None:
        return ""
    if frame["method"] == "approval":
        return _approval_summary(frame["params"])
    if frame["method"] != "clarify":
        return ""
    return display_text(_current_question(frame, target).get("question"), 240)


def ask_detail_for_target(session, sid, target):
    """Optional Live Activity ``ask`` context ``{title, where, why}`` for one approval, or None.

    ``command`` is deliberately left out. A run persists its preview, and an arbitrary command must
    never be stored there; the exact words are one tap away in the app. Shipped cards also drop
    Allow whenever ``ask`` names a command beside an ``approval`` alert category, so sending one
    would change which requests can be answered from the card.
    """
    frame = _matched_frame(session, sid, target)
    if frame is None or frame["method"] != "approval":
        return None
    params = frame["params"]
    if is_payment_approval(params) or not (title := _approval_summary(params, 80)):
        return None
    path, risk = params.get("path"), params.get("risk")
    where = params.get("mcp_server") or (PurePath(path).name if isinstance(path, str) else None)
    why = params.get("reason") or (None if (not isinstance(risk, str) or risk in _RISK_CLASSES) else risk)  # a sandbox card's one risk line
    where, why = (None if _mentions_credential(text) else text for text in (where, why))
    where, why = _approval_text(params, where, 64), _approval_text(params, why, 120)
    return {key: text for key, text in (("title", title), ("where", where), ("why", why)) if text}


def choices_for_target(session, sid, target):
    """Up to 2 short single-select clarify answers (<= 18 characters), or None."""
    frame = _matched_frame(session, sid, target)
    if frame is None or frame["method"] != "clarify":
        return None
    question = _current_question(frame, target)
    raw = question.get("choices")
    if question.get("multi_select") or not isinstance(raw, list):
        return None
    short = [t for c in raw if isinstance(c, str) and 0 < len(c.strip()) <= 18 and (t := display_text(c, 18))]
    return short[:2] or None


def input_preview(session, sid, attention):
    if not attention:
        return ""
    return input_preview_for_target(session, sid, attention["primary"])


def attention_state(targets):
    """Project ALL active open requests while keeping deterministic oldest primary + nearest expiry."""
    if not targets:
        return None
    deadlines = [t["expires_at"] for t in targets if t["expires_at"] is not None]
    return {
        "count": len(targets),
        "primary": targets[0],
        "targets": list(targets),
        "nearest_expires_at": min(deadlines) if deadlines else None,
    }


def external_attention(sids):
    """Inbox reads canonical connector owners and compute mirrors even with APNs disabled."""
    import sys
    import time
    from tools.connectors.live import current
    server = sys.modules.get("tui_gateway.server")
    if server is None:
        return {}
    result = {}
    for sid in sids:
        session = server._sessions.get(sid)
        if session is None:
            continue
        entries = []
        for frame in request_frames(session, sid).values():
            target = descriptor(frame)
            if target and (target["expires_at"] is None or target["expires_at"] > time.time()):
                kind = {"approval": "approval", "clarify": "clarify"}.get(target["method"], "input")
                entries.append((frame["id"], kind))
        op = current(session.get("session_key"), profile_home=session.get("profile_home") or server._hermes_home)
        if op is not None and op.remaining_seconds() > 0:
            entries.append((op.op_id, "input"))
        # Child connector operations exist only in the child; its monotonic event cut is the mirror.
        if op is None:
            entries.extend((target["operation_id"], "input") for target in pending_projection(session, sid, time.time())
                           if "operation_id" in target)
        if entries:
            result[sid] = entries
    return result


def project_connection_attention(service):
    """Sessionless sudo uses existing profile attention consent, never an arbitrary chat.

    Borrow an enrolled alert lease only for delivery (one per installation/connection).
    No derived subscription survives revocation; no Live Activity is created for host setup.
    """
    import hashlib
    import json
    from pathlib import Path
    from hermes_cli.profiles import list_profiles
    from .mobile_inbox_invalidation import note_profile
    from .mobile_push_payloads import AlertPreview, Scope
    from .server_requests import scoped_pending
    store = service.store
    # Serialize connection cuts with enqueue/cancel, including in-flight retry retirement.
    with store._lock:
        for profile in list_profiles():
            frames = scoped_pending("", profile_home=str(Path(profile.path).resolve()))
            targets = [target for frame in frames if (target := descriptor(frame)) is not None]
            attention = attention_state(targets)
            scope = Scope("connection", profile.name, "connection")
            current = store.current_run(scope)
            if not attention:
                if current and current["status"] not in {"complete", "failed", "cancelled"}:
                    with store.transaction() as db:
                        store._close(db, current, "resolved")
                    note_profile(profile.name)
                continue
            note_profile(profile.name)
            if not current or current["status"] in {"complete", "failed", "cancelled"}:
                current = service.start_run(scope)
            prior_preview = AlertPreview.from_json(current.get("presentation"))
            prior_targets = (prior_preview.attention or {}).get("targets") if prior_preview else None
            if not prior_targets and prior_preview and prior_preview.attention:
                prior_targets = [prior_preview.attention["primary"]]
            active_ids = {target_id(t) for t in targets if target_id(t)}
            resolved_reqs = [
                {"request_id": rid, "method": str(t.get("method") or ""), "reason": "resolved"}
                for t in (prior_targets or ())
                if (rid := target_id(t)) and rid not in active_ids
            ]
            preview = AlertPreview(attention=attention)
            event_id = "connection-input:" + hashlib.sha256(json.dumps(attention, sort_keys=True).encode()).hexdigest()
            if not service.record(scope, current["run_id"], event_id, status_for(attention),
                                  preview=preview, resolved_requests=resolved_reqs):
                continue
            run = store.current_run(scope)
            with store.transaction() as db:
                rows = db.execute("""SELECT * FROM subscriptions WHERE profile=? AND kind='alert'
                    AND expires_at>? AND EXISTS (SELECT 1 FROM json_each(categories) WHERE value='attention')
                    ORDER BY id""", (profile.name, store.clock())).fetchall()
                seen = set()
                for sub in rows:
                    identity = (sub["principal"], sub["installation_id"], sub["connection_id"])
                    if identity in seen:
                        continue
                    seen.add(identity)
                    for tgt in targets:
                        tgt_expires = tgt.get("expires_at")
                        tgt_att = {
                            "count": attention["count"],
                            "primary": tgt,
                            "nearest_expires_at": (
                                tgt_expires if tgt_expires is not None else attention["nearest_expires_at"]
                            ),
                        }
                        tgt_preview = AlertPreview(attention=tgt_att)
                        tgt_eid = (
                            f"{scope.key}:{run['run_id']}:connection-input:"
                            + hashlib.sha256(json.dumps(tgt_att, sort_keys=True).encode()).hexdigest()
                        )
                        tgt_run = {**dict(run), "status": status_for(tgt_att)}
                        store._enqueue(db, sub, tgt_run, scope, tgt_eid, preview=tgt_preview, category="attention")


def status_for(attention):
    return "waitingForApproval" if attention["primary"]["method"] == "approval" else "waitingForClarification"


def deadline(preview):
    return (preview.attention or {}).get("nearest_expires_at") if preview else None


_MAX_ATTENTION_FRESHNESS_S = 8 * 3600
_VALID_ALLOWED_ACTIONS = frozenset({"open", "open_securely", "once", "deny", "suggest", "reply", "skip"})


def is_payment_approval(params):
    """True when an approval request involves spending/money/payment (strictly in-app review only)."""
    if not isinstance(params, dict):
        return False
    surface = str(params.get("surface") or "").strip().lower()
    kind = str(params.get("kind") or "").strip().lower()
    return (
        params.get("payment") is not None
        or kind == "payment"
        or surface in {"payment", "vault-payment"}
    )


def approval_action_policy(target, *, now, activity_stale=False, params=None):
    """Server-side approval action policy aligned to the request's real deadline (no 120s cap).

    Preserves exact fresh selectors, excludes stale cards and expired requests, and keeps
    spending/money approvals strictly in-app only (never advertising quick ``once`` outside the app).
    """
    if activity_stale or not isinstance(target, dict) or not _time(now):
        return {"quick_actions": [], "in_app_only": True, "expired": False}
    expires_at = _time(target.get("expires_at"))
    if expires_at is not None and expires_at <= now:
        return {"quick_actions": [], "in_app_only": True, "expired": True}
    # Require fresh canonical selectors before permitting any quick action.
    request_id = target.get("request_id")
    epoch = target.get("request_epoch")
    revision = target.get("request_revision")
    actions = target.get("allowed_actions") or []
    canonical = (
        target.get("version") == 1
        and target.get("method") == "approval"
        and target.get("category") == CATEGORIES["approval"]
        and isinstance(request_id, str) and bool(request_id)
        and isinstance(epoch, str) and bool(epoch)
        and type(revision) is int and revision >= 1
        and expires_at is not None
        and isinstance(actions, list)
        and all(a in _VALID_ALLOWED_ACTIONS for a in actions)
        and "open_securely" not in actions
    )
    if not canonical:
        return {"quick_actions": [], "in_app_only": True, "expired": False}
    # Spending/money/payment approvals are strictly in-app only (never quick-approvable outside the app).
    if is_payment_approval(params):
        return {"quick_actions": [], "in_app_only": True, "expired": False}
    quick = [a for a in ("deny", "once") if a in actions]
    return {"quick_actions": quick, "in_app_only": not quick, "expired": False}


def freshness(aps, now):
    """Align waiting-state freshness with the server's real request lifetime (no 120s cap).

    Working phases retain the 120-second heartbeat freshness window. Waiting attention phases
    (approvals and clarifications) set ``stale-date`` directly from the request's real deadline
    (``nearestExpiresAt`` / ``pendingInput.expires_at``), bounded only by Apple's 8-hour
    Live Activity ceiling, and never extending past the request deadline.
    """
    content = aps.get("content-state") or {}
    pending = content.get("pendingInput") or {}
    status = content.get("status")
    deadlines = [
        d for d in (_time(content.get("nearestExpiresAt")), _time(pending.get("expires_at")))
        if d is not None
    ]
    expires = min(deadlines) if deadlines else None
    if status in {"waitingForApproval", "waitingForClarification"}:
        if expires is not None:
            return int(min(expires, now + _MAX_ATTENTION_FRESHNESS_S))
        from .human_input import human_timeout
        return int(now + min(_MAX_ATTENTION_FRESHNESS_S, max(120.0, human_timeout())))
    return int(min(now + 120, expires)) if expires is not None else int(now + 120)
