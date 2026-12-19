"""Bounded fast-mode windows (``/fast auto`` and ``/fast cold``).

``agent.service_tier``: ``None`` (normal), ``"priority"`` / ``"ultrafast"`` (static tiers,
pinned into ``agent.request_overrides`` at build time), ``"auto"`` (every user turn opens a
window of ``agent.fast_auto_seconds``) or ``"cold"`` (only a session's first turn,
no prior history, opens it). The provider's fast override is layered onto request
kwargs only while the window is open; only per-request params (``service_tier`` /
``speed``) vary, so the request body stays byte-identical. Anthropic keeps a separate
prompt cache per speed, so each Anthropic window boundary re-writes the prefix at the
new speed.
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any

BOUNDED_MODES = frozenset({"auto", "cold"})
DEFAULT_WINDOW_SECONDS = 60
# Documented fast-mode rate-limit headers; a limit of 0 means the organization has no fast
# capacity for the model (https://platform.claude.com/docs/en/build-with-claude/fast-mode).
_FAST_LIMIT_HEADERS = ("anthropic-fast-input-tokens-limit", "anthropic-fast-output-tokens-limit")
#: Tiers sent on every request of the session (OpenAI ``service_tier`` values; ``priority`` also
#: selects Anthropic/xAI fast mode). Ultrafast is OpenAI-only and gated per model.
STATIC_TIERS = frozenset({"priority", "ultrafast"})
# Codex app-server names for wire tiers it accepts (turn/start.serviceTier); a tier missing here is not sent.
CODEX_TIER_WORDS: dict[str, str] = {"priority": "fast"}
NORMAL_TIER_WORDS = frozenset({"", "normal", "default", "standard", "off", "none"})
# User/config word -> agent.service_tier. The single table every surface (config loaders, /fast
# on CLI / gateway / TUI) parses through, so a new tier is one edit.
SERVICE_TIER_WORDS: dict[str, str] = {
    "fast": "priority", "priority": "priority", "on": "priority",
    "ultrafast": "ultrafast", "ultra": "ultrafast", "auto": "auto", "cold": "cold",
}
# Typed /fast shorthands -> canonical /fast word (pickers always send the canonical value).
FAST_ARG_ALIASES: dict[str, str] = {"ultra": "ultrafast"}


def parse_service_tier(raw: Any) -> str | None:
    """``agent.service_tier`` for a user/config word; None for normal and for unknown words."""
    value = str(raw or "").strip().lower()
    return None if value in NORMAL_TIER_WORDS else SERVICE_TIER_WORDS.get(value)


def parse_exact_service_tier(raw: Any) -> str:
    """Strict :func:`parse_service_tier` for an explicit client pick: ``""`` pins normal, an unknown
    word raises ``ValueError`` instead of silently reading as normal."""
    value = str(raw or "").strip().lower()
    if value not in NORMAL_TIER_WORDS and value not in SERVICE_TIER_WORDS:
        raise ValueError(f"unknown service tier: {value}")
    return parse_service_tier(value) or ""


def service_tier_word(tier: Any) -> str:
    """The user-facing word for a stored tier (``priority`` -> ``fast``, None/"" -> ``normal``)."""
    return {"priority": "fast", None: "normal", "": "normal"}.get(tier, tier)


def begin_turn(agent: Any, conversation_history: Any) -> None:
    """Open (or refuse) the fast window at a user-turn boundary."""
    mode = getattr(agent, "service_tier", None)
    agent._fast_until = 0.0
    if mode not in BOUNDED_MODES:
        return
    if mode == "cold" and any(
        isinstance(m, dict) and m.get("role") in ("user", "assistant", "tool")
        for m in (conversation_history or ())
    ):
        return
    try:
        window = float(getattr(agent, "fast_auto_seconds", DEFAULT_WINDOW_SECONDS))
    except (TypeError, ValueError):
        window = DEFAULT_WINDOW_SECONDS
    agent._fast_until = time.monotonic() + max(window, 0.0)


def effective_request_overrides(agent: Any) -> dict[str, Any]:
    """``agent.request_overrides`` plus the fast override while the window is open, minus
    ``speed`` for a model this session learned has no fast capacity."""
    overrides = dict(getattr(agent, "request_overrides", None) or {})
    if getattr(agent, "service_tier", None) in BOUNDED_MODES and time.monotonic() < getattr(agent, "_fast_until", 0.0):
        from hermes_cli.models import resolve_fast_mode_overrides
        base_url = getattr(agent, "base_url", None)
        if getattr(agent, "api_mode", None) == "anthropic_messages":
            base_url = getattr(agent, "_anthropic_base_url", None) or base_url
        overrides.update(
            resolve_fast_mode_overrides(getattr(agent, "model", None), provider=getattr(agent, "provider", None), base_url=base_url) or {}
        )
    if "speed" in overrides and (
        getattr(agent, "model", None) in (getattr(agent, "_fast_mode_unavailable_models", None) or ())
        or fast_mode_credits_refused_cached(agent)
    ):
        overrides.pop("speed", None)
    from agent.codex_service_tiers import apply_daybreak, negotiate_request_tier
    negotiate_request_tier(agent, overrides)
    apply_daybreak(agent, overrides)
    return overrides


# The only values a fast override ever pins (see ``hermes_cli.models.resolve_fast_mode_overrides``).
_FAST_OVERRIDE_VALUES = {"speed": "fast", "service_tier": "priority"}


def rescope_fast_mode_after_fallback(agent: Any) -> None:
    """Re-resolve pinned fast overrides for the route a fallback just switched to.

    Static ``/fast`` pins the PRIMARY route's override (``speed: fast`` for Anthropic,
    ``service_tier: priority`` for OpenAI/xAI) into ``agent.request_overrides``. Carried
    across a fallback, that key reaches a provider that rejects it outright (Codex Responses
    "unsupported field(s): speed", OpenAI SDK "unexpected keyword argument 'speed'"), so a
    fast-mode rate limit kills every hop instead of degrading. Drop only fast values the new
    route does not produce; keep any other caller value of the same key (e.g. ``flex``), and
    re-pin the new route's own override while static fast mode is on. Bounded auto/cold windows
    need no pinning: ``effective_request_overrides`` resolves them per request.
    ``restore_primary_runtime`` restores the primary snapshot, so no reverse step is needed.
    """
    overrides = dict(getattr(agent, "request_overrides", None) or {})
    new_fast: dict[str, Any] = {}
    try:
        from hermes_cli.models import resolve_fast_mode_overrides

        base_url = getattr(agent, "base_url", None)
        if getattr(agent, "api_mode", None) == "anthropic_messages":
            base_url = getattr(agent, "_anthropic_base_url", None) or base_url
        new_fast = resolve_fast_mode_overrides(
            getattr(agent, "model", None), provider=getattr(agent, "provider", None), base_url=base_url
        ) or {}
    except Exception:
        new_fast = {}
    had_pinned_fast = False
    for key, fast_value in _FAST_OVERRIDE_VALUES.items():
        if overrides.get(key) == fast_value:
            had_pinned_fast = True
            if new_fast.get(key) != fast_value:
                overrides.pop(key, None)
    if had_pinned_fast and getattr(agent, "service_tier", None) == "priority":
        overrides.update(new_fast)
    agent.request_overrides = overrides


def fast_mode_unprovisioned(api_error: Any, api_kwargs: Any) -> bool:
    """True for a 429 on a ``speed: "fast"`` request whose fast-mode limit header is 0. The
    organization has no fast capacity for the model, so waiting or rotating keys cannot help."""
    if getattr(api_error, "status_code", None) != 429 or not isinstance(api_kwargs, dict):
        return False
    if (api_kwargs.get("extra_body") or {}).get("speed") != "fast":
        return False
    headers = getattr(getattr(api_error, "response", None), "headers", None)
    if headers is None:
        return False
    return any(str(headers.get(name, "")).strip() == "0" for name in _FAST_LIMIT_HEADERS)


# Anthropic bills fast mode only from usage credits, never from a Pro/Max plan's included
# allowance, and refuses an uncredited account with a plain 429 ``rate_limit_error`` that
# carries no fast-limit headers. Wordings: Messages API, then Claude Code's.
_FAST_CREDITS_REQUIRED_MARKERS = (
    "usage credits are required for fast mode",
    "fast mode requires usage credits",
)


def _api_error_text(api_error: Any) -> str:
    parts = [str(api_error)]
    body = getattr(api_error, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        parts.append(str(error.get("message", "")) if isinstance(error, dict) else str(body.get("message", "")))
    elif body is not None:
        parts.append(str(body))
    parts.append(str(getattr(api_error, "message", "") or ""))
    return " ".join(parts).lower()


def fast_mode_requires_credits(api_error: Any, api_kwargs: Any) -> bool:
    """True when a ``speed: "fast"`` request was refused because the account has no usage
    credits. An entitlement refusal, not a rate limit: retrying, waiting or benching the key
    cannot help, while the same request at standard speed is covered by the plan."""
    if not isinstance(api_kwargs, dict) or (api_kwargs.get("extra_body") or {}).get("speed") != "fast":
        return False
    status = getattr(api_error, "status_code", None)
    if status is not None and not 400 <= int(status) < 500:
        return False
    text = _api_error_text(api_error)
    return any(marker in text for marker in _FAST_CREDITS_REQUIRED_MARKERS)


def mark_fast_mode_unavailable(agent: Any) -> bool:
    """Stop sending ``speed`` for the current model for the rest of the session. False when the
    model was already marked, so the caller retries at most once per model."""
    model = getattr(agent, "model", None)
    unavailable = getattr(agent, "_fast_mode_unavailable_models", None)
    if not isinstance(unavailable, set):
        unavailable = agent._fast_mode_unavailable_models = set()
    if not model or model in unavailable:
        return False
    unavailable.add(model)
    return True
# Bounded process-level cache of Anthropic fast-mode credit refusals, scoped by
# (profile home, provider, credential identity/hash, base_url, model) so new sessions on the same
# uncredited account avoid repeating 429s while still re-probing after the TTL expires (e.g. after
# topping up credits) or when switching credentials/profiles.
FAST_MODE_CREDIT_REFUSAL_TTL_SECONDS = 30 * 60.0
_MAX_CREDIT_REFUSAL_ENTRIES = 256
_credit_refusal_lock = threading.Lock()
_credit_refusal_until: dict[tuple[str, str, str, str, str], float] = {}


def _fast_mode_credit_scope_key(agent: Any) -> tuple[str, str, str, str, str] | None:
    """Non-secret scope key for caching Anthropic fast-mode credit refusals across sessions."""
    model = str(getattr(agent, "model", None) or "").strip()
    if not model:
        return None
    from hermes_constants import hermes_home_key
    provider = str(getattr(agent, "provider", None) or "").strip().lower()
    base_url = getattr(agent, "base_url", None)
    if getattr(agent, "api_mode", None) == "anthropic_messages":
        base_url = getattr(agent, "_anthropic_base_url", None) or base_url
    norm_url = str(base_url or "").strip().rstrip("/")
    cred_id = str(getattr(agent, "_active_credential_id", None) or "").strip()
    if cred_id:
        cred_scope = f"cred:{cred_id}"
    else:
        raw_key = str(getattr(agent, "api_key", None) or "").strip()
        cred_scope = (
            f"fp:{hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:16]}"
            if raw_key else ""
        )
    return (hermes_home_key(), provider, cred_scope, norm_url, model)


def fast_mode_credits_refused_cached(agent: Any) -> bool:
    """True while a scoped Anthropic fast-mode credit refusal TTL is active for *agent*."""
    key = _fast_mode_credit_scope_key(agent)
    if key is None:
        return False
    now = time.monotonic()
    with _credit_refusal_lock:
        deadline = _credit_refusal_until.get(key)
        if deadline is None:
            return False
        if now >= deadline:
            _credit_refusal_until.pop(key, None)
            return False
        return True


def mark_fast_mode_credits_refused(agent: Any, *, ttl_seconds: float | None = None) -> bool:
    """Record a scoped TTL credit refusal AND keep the per-agent session fallback intact."""
    ttl = FAST_MODE_CREDIT_REFUSAL_TTL_SECONDS if ttl_seconds is None else max(float(ttl_seconds), 0.0)
    key = _fast_mode_credit_scope_key(agent)
    if key is not None and ttl > 0:
        now = time.monotonic()
        with _credit_refusal_lock:
            if len(_credit_refusal_until) >= _MAX_CREDIT_REFUSAL_ENTRIES:
                expired = [k for k, exp in _credit_refusal_until.items() if now >= exp]
                for k in expired:
                    _credit_refusal_until.pop(k, None)
                if len(_credit_refusal_until) >= _MAX_CREDIT_REFUSAL_ENTRIES:
                    oldest = min(_credit_refusal_until, key=_credit_refusal_until.__getitem__)
                    _credit_refusal_until.pop(oldest, None)
            _credit_refusal_until[key] = now + ttl
    return mark_fast_mode_unavailable(agent)


def clear_fast_mode_credit_refusal_cache() -> None:
    """Clear cached fast-mode credit refusals (for tests and credential resets)."""
    with _credit_refusal_lock:
        _credit_refusal_until.clear()
