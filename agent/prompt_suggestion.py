"""Next-prompt suggestions: the message the user is most likely to type after a finished turn.

Upstream-aligned warm-cache predictor (:func:`predict`, through
:func:`agent.side_question_request.ask_text_only`) with Ava 3.31 production hardening:

- Default OFF (``display.prompt_suggestions: false``) until verified on live routes.
- Positive interactive-composer eligibility + strict cron/subagent/room exclusion (``is_direct_interactive_session``)
  and pre-capture ``restricted_context`` veto (data-use, voice turns, temporary model overrides, fallback routes).
- Dual delivery support: canonical session authority (Desktop/Web/TUI) AND legacy mobile sidecar (Hermex Ava iOS),
  plus bounded LRU late-attach cache (64 sessions, 15m TTL) keyed to verified ``persisted_turn_receipt``.
- Impression-aware backoff (only client-shown suggestions count as misses; ``not_shown`` never throttles)
  plus server-side ``{offered_text, shown, taken, outcome}`` tracking and private prediction-error telemetry
  to prevent ToM self-study and feed Track 2 evaluation.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse

from agent.prompt_caching import declared_cache_spec

logger = logging.getLogger(__name__)

TASK = "prompt_suggestion"
_ATTR = "_prompt_suggestion_capture"
_BACKOFF_ATTR = "_prompt_suggestion_backoff"
_OUTCOME_ATTR = "_last_prompt_suggestion_outcome"
_INTERACTIVE_ADMITTED_ATTR = "_prompt_suggestion_interactive_admitted"
_RESTRICTED_TURN_ATTR = "_prompt_suggestion_restricted_turn"
_interactive_admission_var: ContextVar[Optional[bool]] = ContextVar("prompt_suggestion_interactive", default=None)
# Stricter than the line above: the profile's owner typed this whole turn (``session_operator.typed_by_owner``).
_owner_typed_var: ContextVar[bool] = ContextVar("owner_typed_turn", default=False)
_restricted_turn_var: ContextVar[bool] = ContextVar("prompt_suggestion_restricted", default=False)

# Interactive composer surfaces (covers Desktop/CLI/TUI + Hermex Ava iOS legacy/local routes).
_COMPOSER_PLATFORMS = frozenset({"cli", "tui", "desktop", "gui", "local", "mobile", "ios", "webui"})
_INTERACTIVE_SOURCES = frozenset({"tui", "desktop", "gui", "local", "cli", "mobile", "ios", "webui"})

_TIMEOUT_SECONDS = 15.0
_MAX_CHARS = 120
_MAX_WORDS = 14
_MAX_UNCACHED_TAIL_TOKENS = 8000
_EFFORT = "low"
_BACKOFF_AFTER = 20
_BACKOFF_EVERY = 10

# Opportunistic suggestions must never starve interactive RPCs.
_CONCURRENCY_SLOTS = threading.BoundedSemaphore(3)

# Late-attach bounded cache for clients (especially iPhone) reconnecting after settle.
_LATE_ATTACH_MAX_SESSIONS = 64
_LATE_ATTACH_TTL_SECONDS = 900.0

PROMPT = (
    "Predict the next message the user will type in this chat, in their own voice. "
    "Reply with only that message: one line of 2 to 12 words, no quotes, no tools. "
    "Reply NONE if there is no plausible follow-up or if the assistant is asking for "
    "approval of spend, publishing, destructive changes, credentials, or sending an outbound message."
)

_LABEL = re.compile(r"^(?:suggestion|prediction|next|user|me)\s*:\s*", re.IGNORECASE)
_ASSISTANT_VOICE = re.compile(r"^(?:i'll|i will|let me|here's|here is|you can|you could|you should)\b", re.IGNORECASE)
_NO_ANSWER = frozenset({"none", "no suggestion", "nothing", "n/a"})
_URL_RE = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)
_ALNUM_DIGITS_RE = re.compile(r"[A-Za-z]*\d{2,}[A-Za-z]*")


def _normalize_profile_id(profile_id: Optional[str]) -> str:
    raw = str(profile_id or "").strip()
    if not raw:
        return ""
    try:
        return str(Path(raw).resolve()) if os.path.isabs(raw) else raw
    except (OSError, RuntimeError, ValueError):
        return raw


@dataclass
class _Backoff:
    offered: Optional[str] = None
    offered_turn_id: Optional[str] = None
    shown: bool = False
    misses: int = 0
    skipped: int = 0
    provider: str = ""
    model: str = ""
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    latency_ms: int = 0


@dataclass(frozen=True)
class LateAttachSuggestion:
    text: str
    turn_id: str
    final_assistant_row_id: Optional[int]
    user_row_id: Optional[int]
    created_at: float

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": self.text, "turn_id": self.turn_id}
        if self.final_assistant_row_id is not None:
            payload["final_assistant_row_id"] = self.final_assistant_row_id
        return payload


class LateAttachSuggestionStore:
    """Bounded LRU store (max 64 sessions, 15m TTL) for late-attaching mobile/desktop clients,
    strictly scoped by ``(profile_id, session_id)`` so profiles never share cached offers."""

    def __init__(self, max_sessions: int = _LATE_ATTACH_MAX_SESSIONS, ttl_seconds: float = _LATE_ATTACH_TTL_SECONDS):
        self._max_sessions = max_sessions
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], LateAttachSuggestion] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if now - v.created_at > self._ttl_seconds]
        for k in expired:
            self._items.pop(k, None)

    def put(
        self,
        session_id: str,
        *,
        text: str,
        turn_id: str,
        final_assistant_row_id: Optional[int] = None,
        user_row_id: Optional[int] = None,
        profile_id: str = "",
    ) -> None:
        if not session_id or not text or not turn_id:
            return
        key = (_normalize_profile_id(profile_id), str(session_id))
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._items.pop(key, None)
            self._items[key] = LateAttachSuggestion(
                text=text,
                turn_id=turn_id,
                final_assistant_row_id=final_assistant_row_id,
                user_row_id=user_row_id,
                created_at=now,
            )
            while len(self._items) > self._max_sessions:
                self._items.popitem(last=False)

    def invalidate(self, session_id: str, *, profile_id: Optional[str] = None) -> None:
        if not session_id:
            return
        with self._lock:
            if profile_id is None:
                for k in [k for k in self._items if k[1] == str(session_id)]:
                    self._items.pop(k, None)
            else:
                self._items.pop((_normalize_profile_id(profile_id), str(session_id)), None)

    def has_entry(self, session_id: str, *, profile_id: str = "") -> bool:
        if not session_id:
            return False
        key = (_normalize_profile_id(profile_id), str(session_id))
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return key in self._items

    def has_any_entry(self, session_ids: tuple[str, ...], *, profile_id: str = "") -> bool:
        norm_profile = _normalize_profile_id(profile_id)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return any(bool(sid) and (norm_profile, str(sid)) in self._items for sid in session_ids)

    def matches_turn(self, session_id: str, turn_id: str, *, profile_id: str = "") -> bool:
        if not session_id or not turn_id:
            return False
        key = (_normalize_profile_id(profile_id), str(session_id))
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            item = self._items.get(key)
            return item is not None and item.turn_id == str(turn_id)

    def get_verified(
        self,
        session_id: str,
        *,
        latest_row_id: Optional[int] = None,
        require_receipt: bool = True,
        profile_id: str = "",
    ) -> Optional[dict[str, Any]]:
        """Return late-attach payload only when fresh and verified against the session's newest row.
        Fails closed when ``require_receipt`` is True and the receipt or latest row id is missing/mismatched."""
        if not session_id:
            return None
        key = (_normalize_profile_id(profile_id), str(session_id))
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            item = self._items.get(key)
            if item is None:
                return None
            if require_receipt:
                if item.final_assistant_row_id is None or latest_row_id is None:
                    return None
                if item.final_assistant_row_id != latest_row_id:
                    self._items.pop(key, None)
                    return None
            self._items.move_to_end(key)
            return item.to_payload()


late_attach_store = LateAttachSuggestionStore()
_shown_impressions_lock = threading.Lock()
_shown_impressions: dict[tuple[str, str, str], float] = {}
_SHOWN_IMPRESSIONS_MAX = 256


def note_shown_for_session(
    session_id: str,
    turn_id: Optional[str],
    *,
    profile_id: str = "",
    require_pending: bool = False,
) -> bool:
    """Record a client impression receipt keyed by ``(profile_id, session_id, turn_id)`` so BOTH
    canonical session-authority and legacy sidecar sessions settle ``shown=True`` safely."""
    if not session_id or not turn_id:
        return False
    norm_profile = _normalize_profile_id(profile_id)
    if require_pending and not late_attach_store.matches_turn(session_id, turn_id, profile_id=norm_profile):
        return False
    key = (norm_profile, str(session_id), str(turn_id))
    with _shown_impressions_lock:
        _shown_impressions.pop(key, None)
        _shown_impressions[key] = time.time()
        while len(_shown_impressions) > _SHOWN_IMPRESSIONS_MAX:
            _shown_impressions.pop(next(iter(_shown_impressions)))
    return True


def _consume_shown_for_session(session_id: str, turn_id: Optional[str], *, profile_id: str = "") -> bool:
    if not session_id or not turn_id:
        return False
    key = (_normalize_profile_id(profile_id), str(session_id), str(turn_id))
    with _shown_impressions_lock:
        return _shown_impressions.pop(key, None) is not None


def enabled() -> bool:
    from hermes_cli.config import cfg_get, load_config_readonly
    from utils import is_truthy_value

    try:
        return is_truthy_value(cfg_get(load_config_readonly(), "display", "prompt_suggestions", default=False))
    except Exception:
        logger.debug("prompt suggestions: config unreadable, off for this turn", exc_info=True)
        return False


def is_direct_interactive_session(row: Any) -> bool:
    """True only for an ordinary human-owned interactive DM/composer session (never cron, subagent,
    oneshot, webhook, or room plumbing). Safe on dict or SessionRecord objects."""
    if row is None:
        return False
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

    def _get(name: str, default: Any = None) -> Any:
        return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)

    source = _get("source")
    created_source = _get("created_source") or source
    user_id = _get("user_id")
    chat_type = _get("chat_type")
    if source not in _INTERACTIVE_SOURCES or created_source not in _INTERACTIVE_SOURCES:
        return False
    if user_id == CRON_PRINCIPAL_ID:
        return False
    if chat_type not in (None, "", "dm"):
        return False
    if _get("model_config_corrupt"):
        return False
    raw_mc = _get("model_config")
    if isinstance(raw_mc, str):
        try:
            raw_mc = json.loads(raw_mc) if raw_mc.strip() else {}
        except (json.JSONDecodeError, ValueError, TypeError):
            return False
    mc = raw_mc if isinstance(raw_mc, dict) else {}
    if mc.get("room_plumbing") or mc.get("_delegate_from"):
        return False
    if _get("archived") or _get("hidden"):
        return False
    return True


def is_eligible_session_lineage(store: Any, session_id: str) -> bool:
    """Verify both lineage root AND physical tip pass ``is_direct_interactive_session``.
    Works when ``session_id`` is either the logical root (canonical authority after compression)
    or the physical tip (sidecar)."""
    if store is None or not session_id:
        return False
    try:
        chain = store.lineage.lineage(session_id)
        if not chain:
            return False
        tip_fn = getattr(store.lineage, "tip", None)
        physical_tip_id = tip_fn(session_id) if callable(tip_fn) else chain[-1]
        if not physical_tip_id:
            physical_tip_id = chain[-1]
        root_id = chain[0]
        if session_id not in (root_id, physical_tip_id) and session_id not in chain:
            return False
        root = store.sessions.get(root_id)
        if not is_direct_interactive_session(root):
            return False
        tip = root if physical_tip_id == root_id else store.sessions.get(physical_tip_id)
        return is_direct_interactive_session(tip)
    except Exception:
        logger.debug("prompt suggestions: session lineage check failed for %s", session_id, exc_info=True)
        return False


def has_restricted_context(agent: Any, messages: list[dict[str, Any]]) -> bool:
    """Pre-capture privacy & route veto: never transmit restricted data-use scopes, voice turns,
    temporary model overrides, or fallback-routed turns to a suggestion fork."""
    if _restricted_turn_var.get() or getattr(agent, _RESTRICTED_TURN_ATTR, False):
        return True
    try:
        from tools.connectors.data_use import session_data_use
        if session_data_use():
            return True
    except ImportError:
        logger.debug("prompt suggestions: data_use helper unavailable", exc_info=True)
    if (
        getattr(agent, "_voice_turn_pending", False)
        or getattr(agent, "_voice_turn_unrouted", False)
        or getattr(agent, "_voice_turn_active", False)
        or getattr(agent, "voice_turn", False)
    ):
        return True
    if getattr(agent, "_one_turn_model_restore", None) is not None:
        return True
    if (
        getattr(agent, "_provider_fallback_active", False)
        or getattr(agent, "_fallback_activated", False)
        or getattr(agent, "_served_fallback_route", False)
    ):
        return True
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("data_use"):
            return True
        meta = message.get("display_metadata")
        if isinstance(meta, dict) and any(
            meta.get(key) for key in ("data_use", "automation", "heartbeat_tick")
        ):
            return True
    return False


@contextmanager
def interactive_admission_scope(*, interactive: bool, restricted: bool = False):
    """Canonical admission scope binding positive interactive proof onto the executing turn."""
    t_inter = _interactive_admission_var.set(bool(interactive))
    t_rest = _restricted_turn_var.set(bool(restricted))
    try:
        yield
    finally:
        _restricted_turn_var.reset(t_rest)
        _interactive_admission_var.reset(t_inter)


def mark_interactive_admission(agent: Any, *, interactive: bool, restricted: bool = False) -> None:
    """Called at gateway turn admission before run_conversation so capture_after_turn has positive
    proof a live composer client submitted this turn."""
    if agent is None:
        return
    setattr(agent, _INTERACTIVE_ADMITTED_ATTR, bool(interactive))
    setattr(agent, _RESTRICTED_TURN_ATTR, bool(restricted))


def _message_text(message: dict[str, Any]) -> str:
    from session_rules.turns import flatten_message_text

    content = message.get("content")
    return (content if isinstance(content, str) else flatten_message_text(content) or "").strip()


def _on_local_server(agent: Any) -> bool:
    from agent.model_metadata import is_local_endpoint

    base_url = str(getattr(agent, "base_url", "") or "")
    return is_local_endpoint(base_url) and declared_cache_spec(str(getattr(agent, "provider", "") or ""), base_url) is None


def _worth_predicting(agent: Any, messages: list[dict[str, Any]]) -> bool:
    if not messages or _on_local_server(agent):
        return False
    if has_restricted_context(agent, messages):
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "assistant" or last.get("tool_calls"):
        return False
    if not _message_text(last):
        return False
    if sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant") < 2:
        return False
    usage = getattr(agent, "_last_turn_usage", None) or {}
    cached = int(usage.get("cache_read_tokens") or 0) + int(usage.get("cache_write_tokens") or 0)
    return cached > 0 and int(usage.get("output_tokens") or 0) <= _MAX_UNCACHED_TAIL_TOKENS


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    last_user = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None)
    return _message_text(last_user) if last_user is not None else ""


def _recent_grounding_corpus(messages: list[dict[str, Any]]) -> str:
    """Last 3 assistant replies + last 3 user messages: numbers/URLs in a suggestion must appear here."""
    parts: list[str] = []
    assistant_seen = 0
    user_seen = 0
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant" and assistant_seen < 3:
            parts.append(_message_text(msg))
            assistant_seen += 1
        elif role == "user" and user_seen < 3:
            parts.append(_message_text(msg))
            user_seen += 1
        if assistant_seen >= 3 and user_seen >= 3:
            break
    return "\n".join(parts)


def _backoff(agent: Any) -> _Backoff:
    state = getattr(agent, _BACKOFF_ATTR, None)
    if state is None:
        state = _Backoff()
        setattr(agent, _BACKOFF_ATTR, state)
    return state


def _taken_kind(user_text: str, offered: str) -> Optional[str]:
    """Return 'accepted_exact', 'accepted_edited', or None."""
    text, guess = user_text.strip().casefold(), offered.strip().casefold()
    if not text or not guess:
        return None
    if text == guess:
        return "accepted_exact"
    if text.startswith(guess) and not text[len(guess)].isalnum():
        return "accepted_edited"
    return None


def _taken(user_text: str, offered: str) -> bool:
    """True when ``user_text`` starts with ``offered`` on a word boundary (accepted, maybe extended)."""
    return _taken_kind(user_text, offered) is not None


def _append_telemetry_record(record: dict[str, Any]) -> None:
    from hermes_cli.config import cfg_get, load_config_readonly

    try:
        log_path_raw = str(
            cfg_get(load_config_readonly(), "display", "prompt_suggestions_log", default="") or ""
        ).strip()
    except Exception:
        logger.debug("prompt suggestion telemetry config read failed", exc_info=True)
        return
    if not log_path_raw:
        return
    try:
        path = Path(log_path_raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        logger.debug("prompt suggestion telemetry write failed", exc_info=True)


def _score_offer(agent: Any, state: _Backoff, messages: list[dict[str, Any]]) -> None:
    """Settle the previous turn's published suggestion against the next user message.
    Only client-shown suggestions advance the miss counter; ``not_shown`` never poisons backoff."""
    offered, state.offered = state.offered, None
    turn_id, state.offered_turn_id = state.offered_turn_id, None
    shown, state.shown = state.shown, False
    if offered is None:
        return
    session_id = str(getattr(agent, "session_id", "") or "")
    profile_id = str(getattr(agent, "_prompt_suggestion_profile_id", "") or getattr(agent, "hermes_home", "") or "")
    if _consume_shown_for_session(session_id, turn_id, profile_id=profile_id) or (
        profile_id and _consume_shown_for_session(session_id, turn_id, profile_id="")
    ):
        shown = True
    actual = _last_user_text(messages)
    taken_kind = _taken_kind(actual, offered)
    if taken_kind is not None:
        # Even if an impression receipt raced or was omitted by an older client, an exact/prefix
        # take proves it was shown and used.
        outcome = taken_kind
        shown = True
        state.misses = state.skipped = 0
    elif not shown:
        outcome = "not_shown"
    else:
        outcome = "ignored"
        state.misses += 1
    taken = taken_kind is not None
    summary = {
        "offered_text": offered,
        "offered_turn_id": turn_id,
        "shown": shown,
        "taken": taken,
        "outcome": outcome,
    }
    setattr(agent, _OUTCOME_ATTR, summary)
    _append_telemetry_record({
        "ts": round(time.time(), 3),
        "session_id": session_id,
        "turn_id": turn_id or "",
        "provider": state.provider,
        "model": state.model,
        "cache_read_tokens": state.cache_read_tokens,
        "cache_write_tokens": state.cache_write_tokens,
        "latency_ms": state.latency_ms,
        "shown": shown,
        "taken": taken,
        "outcome": outcome,
        "offered_text": offered,
        "predicted_len": len(offered),
        "actual_len": len(actual),
    })


def _ineligible_turn(agent: Any) -> bool:
    """True when this turn has no interactive composer waiting on it. Fails CLOSED when positive
    interactive admission evidence is absent (except classic CLI turns)."""
    from agent.side_question_lease import is_unattended_turn
    from gateway.session_finite import is_finite_turn

    if is_unattended_turn(agent) or is_finite_turn():
        return True
    platform = getattr(agent, "platform", None)
    if platform not in _COMPOSER_PLATFORMS:
        return True
    ctx_admitted = _interactive_admission_var.get()
    if ctx_admitted is False:
        return True
    admitted = getattr(agent, _INTERACTIVE_ADMITTED_ATTR, None)
    if admitted is False and ctx_admitted is not True:
        return True
    # Fail CLOSED: require explicit positive admission unless classic CLI.
    if platform != "cli" and ctx_admitted is not True and admitted is not True:
        return True
    if getattr(agent, "_chat_type", None) not in (None, "", "dm"):
        return True
    if getattr(agent, "_parent_session_id", None) or getattr(agent, "is_subagent", False):
        return True
    return False


def typed_by_viewer(agent: Any) -> bool:
    """Whether the owner typed this turn's message into their own app, Desktop or terminal chat, by positive proof from
    admission: the gateway's ``_owner_typed_var``, or the mark the legacy server sets on the agent. No proof is no, the
    in-process CLI included; so are messaging chats, automations, voice, finite, helper, side and forked turns."""
    if agent is None or _ineligible_turn(agent) or getattr(agent, "side_agent", False):
        return False
    author = getattr(agent, "_turn_author", None) or {}
    if _interactive_admission_var.get() is not None:
        # The gateway names an author on every turn, the owner's included; it checked the row's own at admission.
        return _owner_typed_var.get() and not author.get("is_bot")
    return not author and getattr(agent, _INTERACTIVE_ADMITTED_ATTR, None) is True


def score_previous_offer(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Settle any published suggestion from the prior turn against this turn's user message."""
    if _ineligible_turn(agent):
        return
    state = getattr(agent, _BACKOFF_ATTR, None)
    if state is not None and state.offered is not None:
        _score_offer(agent, state, messages)


def _due(state: _Backoff) -> bool:
    if state.misses < _BACKOFF_AFTER:
        return True
    state.skipped += 1
    return state.skipped % _BACKOFF_EVERY == 0


def note_published(
    capture: Any,
    text: str,
    *,
    turn_id: Optional[str] = None,
    shown_immediately: bool = False,
    audit_info: Optional[dict[str, Any]] = None,
) -> None:
    """Record the suggestion published for this session to score against the next user turn."""
    agent = capture.parent_ref() if capture is not None else None
    if agent is None:
        return
    state = _backoff(agent)
    state.offered = text
    state.offered_turn_id = turn_id or getattr(capture, "turn_id", None)
    state.shown = bool(shown_immediately)
    state.provider = str(getattr(agent, "provider", "") or "")
    state.model = str(getattr(agent, "model", "") or "")
    if isinstance(audit_info, dict):
        usage = audit_info.get("usage") or {}
        state.cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
        state.cache_write_tokens = int(usage.get("cache_write_tokens") or 0)
        state.latency_ms = int(audit_info.get("latency_ms") or 0)


def note_shown(agent: Any, turn_id: Optional[str] = None) -> bool:
    """Client impression receipt (``prompt.suggestion.shown``): mark the pending offer as rendered."""
    if agent is None:
        return False
    state = getattr(agent, _BACKOFF_ATTR, None)
    if state is None or state.offered is None:
        return False
    if turn_id and state.offered_turn_id and state.offered_turn_id != turn_id:
        return False
    state.shown = True
    return True


def capture_after_turn(
    agent: Any, messages: list[dict[str, Any]], turn_id: str, *, capture: Any = None
) -> None:
    """On the turn thread, after a text reply: freeze this turn's request inputs for the owner's
    idle prediction, or clear the previous turn's when this one does not qualify."""
    from agent.side_question_request import capture_turn

    setattr(agent, _ATTR, None)
    if _ineligible_turn(agent):
        return
    state = _backoff(agent)
    _score_offer(agent, state, messages)
    if not _worth_predicting(agent, messages) or not enabled() or not _due(state):
        return
    setattr(agent, _ATTR, capture if capture is not None else capture_turn(agent, messages, turn_id))


def has_pending_capture(agent: Any) -> bool:
    """Fast O(1) check used by turn-end hooks to avoid opening SQLite when nothing was captured."""
    return agent is not None and getattr(agent, _ATTR, None) is not None


def take_capture(agent: Any) -> Any:
    """The capture of ``agent``'s latest turn, once; None when unqualified or superseded."""
    capture = getattr(agent, _ATTR, None)
    if capture is None:
        return None
    setattr(agent, _ATTR, None)
    return capture if capture.turn_id == getattr(agent, "_current_turn_id", None) else None


def _normalized_url(raw: str) -> str:
    cleaned = raw.rstrip(".,;:!?)]}")
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return cleaned.lower()
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}" + (
        f"?{parsed.query}" if parsed.query else ""
    )


def _has_ungrounded_entities(candidate: str, messages: list[dict[str, Any]]) -> bool:
    """Reject hallucinated URLs or 2+ digit numbers/alphanumeric tokens not present verbatim in recent turns."""
    urls = _URL_RE.findall(candidate)
    # Strip URLs before scanning digit tokens so digits inside an already-verified URL aren't double-checked.
    candidate_no_urls = _URL_RE.sub(" ", candidate)
    tokens = _ALNUM_DIGITS_RE.findall(candidate_no_urls)
    if not urls and not tokens:
        return False
    corpus = _recent_grounding_corpus(messages)
    if urls:
        corpus_urls = {_normalized_url(u) for u in _URL_RE.findall(corpus)}
        for url in urls:
            if _normalized_url(url) not in corpus_urls:
                return True
    if tokens:
        corpus_no_urls = _URL_RE.sub(" ", corpus)
        corpus_tokens = {t.casefold() for t in _ALNUM_DIGITS_RE.findall(corpus_no_urls)}
        for tok in tokens:
            if tok.casefold() not in corpus_tokens:
                return True
    return False


def _rejection(text: Optional[str], messages: list[dict[str, Any]]) -> tuple[Optional[str], str]:
    """``(suggestion, "")`` for a usable reply, else ``(None, why)``."""
    if not text:
        return None, "empty"
    candidate = _LABEL.sub("", text.strip()).strip().strip("\"'“”‘’`").strip()
    if not candidate or candidate.lower().rstrip(".!") in _NO_ANSWER:
        return None, "no answer"
    if candidate.startswith("/"):
        return None, "slash command"
    if "\n" in candidate or len(candidate) > _MAX_CHARS or len(candidate.split()) > _MAX_WORDS:
        return None, "not one short line"
    if candidate[0] in "[(<#*>-|" or "**" in candidate:
        return None, "markup"
    if _ASSISTANT_VOICE.match(candidate):
        return None, "assistant voice"
    if _last_user_text(messages).casefold() == candidate.casefold():
        return None, "repeats the last prompt"
    if _has_ungrounded_entities(candidate, messages):
        return None, "ungrounded number or url"
    return candidate, ""


def clean_suggestion(text: Optional[str], messages: list[dict[str, Any]]) -> Optional[str]:
    return _rejection(text, messages)[0]


def predict_with_audit(capture: Any) -> tuple[Optional[str], dict[str, Any]]:
    """Run the prediction request for ``capture``; returns ``(suggestion_or_None, audit_info)``."""
    from agent.side_question_request import ask_text_only

    if not _CONCURRENCY_SLOTS.acquire(blocking=False):
        logger.debug("prompt suggestion skipped (concurrency slots full)")
        return None, {"outcome": "skipped:busy", "usage": {}, "latency_ms": 0}
    audit_box: list[dict[str, Any]] = []
    try:
        answer = ask_text_only(
            capture,
            PROMPT,
            timeout=_TIMEOUT_SECONDS,
            task=TASK,
            reasoning_effort=_EFFORT,
            skip_cache_write=True,
            audit_sink=audit_box.append,
        )
        suggestion, why = _rejection(answer, capture.messages)
        if why:
            logger.info("prompt suggestion dropped (%s, %d chars)", why, len(answer or ""))
        return suggestion, (audit_box[-1] if audit_box else {})
    finally:
        _CONCURRENCY_SLOTS.release()


def predict(capture: Any) -> Optional[str]:
    suggestion, _audit = predict_with_audit(capture)
    return suggestion
