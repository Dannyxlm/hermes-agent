"""Offline API-list-price value, NOT the provider invoice or plan allowance.

Bundled baseline verified against official vendor rate cards (original snapshot 2026-10-19;
GPT-6.2 rows added 2026-11-18; GPT-6.3/6.1-Terra, Claude Fable/Haiku 5.5, Gemini 4, xAI Grok 4.x,
and Meta Muse Spark 1.3 verified 2026-12-15). Exact model ids only; never guess by family.
Optional profile-scoped overlay at ``<HERMES_HOME>/pricing_snapshot.json`` (refreshed offline by
``agent.pricing_refresh``) prices newly launched models without request-time network I/O.
CanonicalUsage buckets are disjoint; reasoning is already included in output.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from agent.usage_pricing import CanonicalUsage, gemini_flash_intro_ended
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

PRICING_DATE = "2026-10-19"
REFRESH_PRICING_DATE = "2026-12-15"
CLAUDE_5_6_PRICING_DATE = "2026-12-21"
PRICING_SNAPSHOT_FILENAME = "pricing_snapshot.json"

OPENAI_SOURCE = "https://developers.openai.com/api/docs/pricing"
ANTHROPIC_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
GOOGLE_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"
XAI_SOURCE = "https://docs.grok.com/developers/pricing"
META_SOURCE = "https://dev.meta.ai/docs/pricing-rate-limits"

_ONE_MILLION = Decimal(1_000_000)
_MAX_RATE_PER_MILLION = Decimal(10_000)
_OVERLAY_RESTAT_SECONDS = 1.0


@dataclass(frozen=True)
class ContextTier:
    """Whole-request long-context rate tier (applies to every token when prompt crosses threshold)."""

    threshold_tokens: int
    input: Decimal
    output: Decimal
    cache_read: Optional[Decimal] = None
    cache_write: Optional[Decimal] = None
    cache_write_1h: Optional[Decimal] = None
    cache_write_12h: Optional[Decimal] = None
    inclusive: bool = False

    def matches(self, prompt_tokens: int) -> bool:
        return prompt_tokens >= self.threshold_tokens if self.inclusive else prompt_tokens > self.threshold_tokens


@dataclass(frozen=True)
class RateCard:
    """Standard USD per-1M-token list rates and provenance for one exact model id."""

    input: Decimal
    output: Decimal
    cache_read: Optional[Decimal]
    cache_write: Optional[Decimal]
    source_url: Optional[str]
    pricing_date: str
    cache_write_1h: Optional[Decimal] = None
    cache_write_12h: Optional[Decimal] = None
    tiers: tuple[ContextTier, ...] = ()
    source_kind: str = "official_docs"
    reference_model: Optional[str] = None


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not parsed.is_finite() or parsed < 0 or parsed > _MAX_RATE_PER_MILLION:
        return None
    return parsed


def _openai_tier(inp: str, out: str, read: Optional[str], write: Optional[str],
                 write_12h: Optional[str] = None) -> tuple[ContextTier, ...]:
    """OpenAI >272K whole-request tier: 2x input & cache, 1.5x output."""
    d_in, d_out = Decimal(inp), Decimal(out)
    d_read = Decimal(read) if read is not None else None
    d_write = Decimal(write) if write is not None else None
    d_12h = Decimal(write_12h) if write_12h is not None else None
    return (ContextTier(
        threshold_tokens=272_000,
        input=d_in * Decimal(2),
        output=d_out * Decimal("1.5"),
        cache_read=d_read * Decimal(2) if d_read is not None else None,
        cache_write=d_write * Decimal(2) if d_write is not None else None,
        cache_write_12h=d_12h * Decimal(2) if d_12h is not None else None,
    ),)


def _card(inp: str, out: str, read: Optional[str], write: Optional[str], *,
          source_url: str, pricing_date: str, write_1h: Optional[str] = None,
          write_12h: Optional[str] = None, tiers: tuple[ContextTier, ...] = ()) -> RateCard:
    return RateCard(
        input=Decimal(inp),
        output=Decimal(out),
        cache_read=Decimal(read) if read is not None else None,
        cache_write=Decimal(write) if write is not None else None,
        cache_write_1h=Decimal(write_1h) if write_1h is not None else None,
        cache_write_12h=Decimal(write_12h) if write_12h is not None else None,
        source_url=source_url,
        pricing_date=pricing_date,
        tiers=tiers,
    )


# USD / million: uncached input, output, cache read, cache write (5m for Claude, 30m for OpenAI).
_OPENAI_CARDS: dict[str, RateCard] = {
    "gpt-6.3-astra": _card("8", "40", "0.4", "10", write_12h="20", source_url=OPENAI_SOURCE,
                           pricing_date=REFRESH_PRICING_DATE, tiers=_openai_tier("8", "40", "0.4", "10", "20")),
    "gpt-6.2-astra": _card("8", "40", "0.4", "10", write_12h="20", source_url=OPENAI_SOURCE,
                           pricing_date="2026-11-18", tiers=_openai_tier("8", "40", "0.4", "10", "20")),
    "gpt-6.2-sol": _card("2", "10", "0.1", "2.5", write_12h="5", source_url=OPENAI_SOURCE,
                         pricing_date="2026-11-18", tiers=_openai_tier("2", "10", "0.1", "2.5", "5")),
    "gpt-6.1-terra": _card("1", "5", "0.05", "1.25", write_12h="2.5", source_url=OPENAI_SOURCE,
                           pricing_date=REFRESH_PRICING_DATE, tiers=_openai_tier("1", "5", "0.05", "1.25", "2.5")),
    "gpt-6-astra": _card("10", "50", "1", "12.5", source_url=OPENAI_SOURCE,
                         pricing_date=PRICING_DATE, tiers=_openai_tier("10", "50", "1", "12.5")),
    "gpt-6.1-sol": _card("2", "10", "0.1", "2.5", source_url=OPENAI_SOURCE,
                         pricing_date=PRICING_DATE, tiers=_openai_tier("2", "10", "0.1", "2.5")),
    "gpt-6-sol": _card("2", "10", "0.2", "2.5", source_url=OPENAI_SOURCE,
                       pricing_date=PRICING_DATE, tiers=_openai_tier("2", "10", "0.2", "2.5")),
    "gpt-6-luna": _card("0.1", "0.5", "0.01", "0.125", write_12h="0.25", source_url=OPENAI_SOURCE,
                        pricing_date=PRICING_DATE, tiers=_openai_tier("0.1", "0.5", "0.01", "0.125", "0.25")),
    "gpt-5.6-sol": _card("5", "30", "0.5", "6.25", source_url=OPENAI_SOURCE,
                         pricing_date=REFRESH_PRICING_DATE, tiers=_openai_tier("5", "30", "0.5", "6.25")),
    "gpt-5.6-terra": _card("2", "12", "0.2", "2.5", source_url=OPENAI_SOURCE,
                           pricing_date=PRICING_DATE, tiers=_openai_tier("2", "12", "0.2", "2.5")),
    "gpt-5.6-luna": _card("0.2", "1.2", "0.02", "0.25", source_url=OPENAI_SOURCE,
                          pricing_date=PRICING_DATE, tiers=_openai_tier("0.2", "1.2", "0.02", "0.25")),
    "gpt-5.5": _card("5", "30", "0.5", None, source_url=OPENAI_SOURCE,
                     pricing_date=PRICING_DATE, tiers=_openai_tier("5", "30", "0.5", None)),
    "gpt-5.4": _card("2.5", "15", "0.25", None, source_url=OPENAI_SOURCE,
                     pricing_date=PRICING_DATE, tiers=_openai_tier("2.5", "15", "0.25", None)),
    "gpt-5.4-mini": _card("0.75", "4.5", "0.075", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-5.4-nano": _card("0.2", "1.25", "0.02", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-5.3-codex": _card("1.75", "14", "0.175", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-5.2-codex": _card("1.75", "14", "0.175", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-5.2": _card("1.75", "14", "0.175", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-5.1": _card("1.25", "10", "0.125", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-4.1": _card("2", "8", "0.5", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-4.1-mini": _card("0.4", "1.6", "0.1", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-4o": _card("2.5", "10", "1.25", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
    "gpt-4o-mini": _card("0.15", "0.6", "0.075", None, source_url=OPENAI_SOURCE, pricing_date=PRICING_DATE),
}

_HAIKU_5_5_LONG_TIER = (ContextTier(
    threshold_tokens=100_000,
    input=Decimal("0.5"),
    output=Decimal("2.5"),
    cache_read=Decimal("0.05"),
    cache_write=Decimal("0.625"),
    cache_write_1h=Decimal(1),
),)

_ANTHROPIC_CARDS: dict[str, RateCard] = {
    "claude-fable-5-2": _card("8", "40", "0.2", "10", write_1h="16", source_url=ANTHROPIC_SOURCE,
                              pricing_date=REFRESH_PRICING_DATE),
    "claude-mythos-5-2": _card("8", "40", "0.2", "10", write_1h="16", source_url=ANTHROPIC_SOURCE,
                               pricing_date=REFRESH_PRICING_DATE),
    "claude-fable-5-1": _card("10", "50", "0.25", "12.5", write_1h="20", source_url=ANTHROPIC_SOURCE,
                              pricing_date=REFRESH_PRICING_DATE),
    "claude-opus-5-6": _card("4", "20", "0.2", "5", write_1h="8", source_url=ANTHROPIC_SOURCE,
                             pricing_date=CLAUDE_5_6_PRICING_DATE),
    "claude-opus-5-5": _card("4", "20", "0.2", "5", write_1h="8", source_url=ANTHROPIC_SOURCE,
                             pricing_date=PRICING_DATE),
    "claude-opus-5": _card("5", "25", "0.5", "6.25", write_1h="10", source_url=ANTHROPIC_SOURCE,
                           pricing_date=PRICING_DATE),
    "claude-opus-4-8": _card("5", "25", "0.5", "6.25", write_1h="10", source_url=ANTHROPIC_SOURCE,
                             pricing_date=PRICING_DATE),
    "claude-opus-4-7": _card("5", "25", "0.5", "6.25", write_1h="10", source_url=ANTHROPIC_SOURCE,
                             pricing_date=PRICING_DATE),
    "claude-opus-4-6": _card("5", "25", "0.5", "6.25", write_1h="10", source_url=ANTHROPIC_SOURCE,
                             pricing_date=PRICING_DATE),
    "claude-sonnet-5-6": _card("2", "10", "0.1", "2.5", write_1h="4", source_url=ANTHROPIC_SOURCE,
                               pricing_date=CLAUDE_5_6_PRICING_DATE),
    "claude-sonnet-5-5": _card("2", "10", "0.1", "2.5", write_1h="4", source_url=ANTHROPIC_SOURCE,
                               pricing_date=PRICING_DATE),
    "claude-sonnet-5": _card("2", "10", "0.2", "2.5", write_1h="4", source_url=ANTHROPIC_SOURCE,
                             pricing_date=PRICING_DATE),
    "claude-sonnet-4-6": _card("3", "15", "0.3", "3.75", write_1h="6", source_url=ANTHROPIC_SOURCE,
                               pricing_date=PRICING_DATE),
    "claude-haiku-5-5": _card("0.1", "0.5", "0.01", "0.125", write_1h="0.2", source_url=ANTHROPIC_SOURCE,
                              pricing_date=REFRESH_PRICING_DATE, tiers=_HAIKU_5_5_LONG_TIER),
    "claude-haiku-4-5": _card("1", "5", "0.1", "1.25", write_1h="2", source_url=ANTHROPIC_SOURCE,
                              pricing_date=PRICING_DATE),
}

_GEMINI_31_PRO_TIER = (ContextTier(
    threshold_tokens=200_000, input=Decimal(4), output=Decimal(18), cache_read=Decimal("0.4"),
),)

_GOOGLE_CARDS: dict[str, RateCard] = {
    "gemini-4-neon": _card("3", "15", "0.15", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-4-hydrogen": _card("1.5", "7.5", "0.075", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-4-carbon": _card("4", "20", "0.2", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-4-argon": _card("4", "20", "0.2", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-3.8-flash": _card("0.75", "3.75", "0.075", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-3.7-flash": _card("0.75", "3.75", "0.075", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE),
    "gemini-3.1-pro": _card("2", "12", "0.2", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE,
                            tiers=_GEMINI_31_PRO_TIER),
    "gemini-3.1-pro-preview": _card("2", "12", "0.2", None, source_url=GOOGLE_SOURCE, pricing_date=REFRESH_PRICING_DATE,
                                    tiers=_GEMINI_31_PRO_TIER),
}

# Gemini 3.7/3.8 Flash list rates once the introductory price in ``_GOOGLE_CARDS`` ends.
_GEMINI_FLASH_STANDARD = _card("1.5", "7.5", "0.15", None, source_url=GOOGLE_SOURCE, pricing_date="2027-01-01")
_GEMINI_FLASH_INTRO_CARDS = (_GOOGLE_CARDS["gemini-3.8-flash"], _GOOGLE_CARDS["gemini-3.7-flash"])

_GROK_47_TIER = (ContextTier(
    threshold_tokens=200_000, input=Decimal(4), output=Decimal(12), cache_read=Decimal(1), inclusive=True,
),)
_GROK_45_TIER = (ContextTier(
    threshold_tokens=200_000, input=Decimal(4), output=Decimal(12), cache_read=Decimal("0.6"), inclusive=True,
),)

_XAI_CARDS: dict[str, RateCard] = {
    "grok-4.7": _card("2", "6", "0.5", None, source_url=XAI_SOURCE, pricing_date=REFRESH_PRICING_DATE,
                      tiers=_GROK_47_TIER),
    "grok-4.6": _card("2", "6", "0.5", None, source_url=XAI_SOURCE, pricing_date=REFRESH_PRICING_DATE,
                      tiers=_GROK_47_TIER),
    "grok-4.5": _card("2", "6", "0.3", None, source_url=XAI_SOURCE, pricing_date=REFRESH_PRICING_DATE,
                      tiers=_GROK_45_TIER),
}

_META_CARDS: dict[str, RateCard] = {
    "muse-spark-1.3": _card("1.25", "4.25", "0.15", None, source_url=META_SOURCE, pricing_date=REFRESH_PRICING_DATE),
}

_BUNDLED_TABLES: dict[str, dict[str, RateCard]] = {
    "openai": _OPENAI_CARDS,
    "anthropic": _ANTHROPIC_CARDS,
    "google": _GOOGLE_CARDS,
    "xai": _XAI_CARDS,
    "meta": _META_CARDS,
}

_VENDOR_SOURCES: dict[str, str] = {
    "openai": OPENAI_SOURCE,
    "anthropic": ANTHROPIC_SOURCE,
    "google": GOOGLE_SOURCE,
    "xai": XAI_SOURCE,
    "meta": META_SOURCE,
}

_PROVIDER_TO_VENDOR: dict[str, str] = {
    "openai": "openai",
    "openai-codex": "openai",
    "openai-api": "openai",
    "anthropic": "anthropic",
    # Deployment-specific custom provider alias used for direct Anthropic API key routing.
    "claude-api": "anthropic",
    "custom:claude-api": "anthropic",
    "google": "google",
    "gemini": "google",
    "google-ai-ultra": "google",
    "google-account": "google",
    "google-gemini": "google",
    "google-ai-studio": "google",
    "xai": "xai",
    "xai-oauth": "xai",
    "x-ai": "xai",
    "meta": "meta",
    "meta-ai": "meta",
    "openrouter": "openrouter",
}

_DOTTED_VERSION_RE = re.compile(r"(\d+)\.(\d+)")
# Cached parsed overlay per resolved snapshot path: path -> (checked_monotonic, stat_sig, data)
_overlay_lock = threading.Lock()
_overlay_cache: dict[str, tuple[float, Optional[tuple[int, int]], dict[str, dict[str, RateCard]]]] = {}


def _in_force(card: RateCard) -> RateCard:
    """The card that applies today: an introductory Gemini Flash card gives way when its window ends."""
    if any(card is intro for intro in _GEMINI_FLASH_INTRO_CARDS) and gemini_flash_intro_ended():
        return _GEMINI_FLASH_STANDARD
    return card


def bundled_rate_cards() -> dict[str, dict[str, RateCard]]:
    """Read-only view of the curated bundled rate cards in force today, by canonical vendor."""
    return {vendor: {model: _in_force(card) for model, card in cards.items()}
            for vendor, cards in _BUNDLED_TABLES.items()}


def invalidate_pricing_overlay_cache() -> None:
    """Drop cached on-disk pricing overlays (used by tests and immediately after refresh writes)."""
    with _overlay_lock:
        _overlay_cache.clear()


def _parse_tier(raw: Any) -> Optional[ContextTier]:
    if not isinstance(raw, dict):
        return None
    threshold = raw.get("threshold_tokens")
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
        return None
    inp, out = _dec(raw.get("input")), _dec(raw.get("output"))
    if inp is None or out is None:
        return None
    return ContextTier(
        threshold_tokens=threshold,
        input=inp,
        output=out,
        cache_read=_dec(raw.get("cache_read")),
        cache_write=_dec(raw.get("cache_write")),
        cache_write_1h=_dec(raw.get("cache_write_1h")),
        cache_write_12h=_dec(raw.get("cache_write_12h")),
        inclusive=bool(raw.get("inclusive", False)),
    )


def _parse_rate_card(raw: Any, *, default_date: str) -> Optional[RateCard]:
    if not isinstance(raw, dict):
        return None
    inp, out = _dec(raw.get("input")), _dec(raw.get("output"))
    if inp is None or out is None:
        return None
    tiers: list[ContextTier] = []
    raw_tiers = raw.get("tiers")
    for item in (raw_tiers if isinstance(raw_tiers, (list, tuple)) else ()):
        parsed = _parse_tier(item)
        if parsed is not None:
            tiers.append(parsed)
    tiers.sort(key=lambda t: t.threshold_tokens, reverse=True)
    source_url = raw.get("source_url")
    pricing_date = str(raw.get("pricing_date") or default_date)
    source_kind = str(raw.get("source_kind") or "catalog_snapshot")
    ref = raw.get("reference_model")
    return RateCard(
        input=inp,
        output=out,
        cache_read=_dec(raw.get("cache_read")),
        cache_write=_dec(raw.get("cache_write")),
        cache_write_1h=_dec(raw.get("cache_write_1h")),
        cache_write_12h=_dec(raw.get("cache_write_12h")),
        source_url=str(source_url) if isinstance(source_url, str) and source_url else None,
        pricing_date=pricing_date,
        tiers=tuple(tiers),
        source_kind=source_kind,
        reference_model=str(ref) if isinstance(ref, str) and ref else None,
    )


def _parse_overlay_payload(payload: Any) -> dict[str, dict[str, RateCard]]:
    if not isinstance(payload, dict):
        return {}
    default_date = str(payload.get("pricing_date") or REFRESH_PRICING_DATE)
    tables: dict[str, dict[str, RateCard]] = {}
    providers = payload.get("providers")
    if isinstance(providers, dict):
        for vendor, rows in providers.items():
            if not isinstance(vendor, str) or not isinstance(rows, dict):
                continue
            bucket = tables.setdefault(vendor.strip().lower(), {})
            for model_id, raw in rows.items():
                if not isinstance(model_id, str) or not model_id.strip():
                    continue
                card = _parse_rate_card(raw, default_date=default_date)
                if card is not None:
                    bucket[model_id.strip().lower()] = card
    overrides = payload.get("reference_overrides")
    if isinstance(overrides, dict):
        override_bucket = tables.setdefault("__overrides__", {})
        for key, raw in overrides.items():
            if not isinstance(key, str) or not key.strip():
                continue
            card = _parse_rate_card(raw, default_date=default_date)
            if card is not None:
                override_bucket[key.strip().lower()] = card
    return tables


def _load_overlay_file(path: Path) -> dict[str, dict[str, RateCard]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        return _parse_overlay_payload(payload)
    except Exception:
        logger.warning("Ignoring malformed pricing overlay at %s", path, exc_info=True)
        return {}


def _overlay_tables() -> dict[str, dict[str, RateCard]]:
    """Profile-scoped offline overlay at ``<HERMES_HOME>/pricing_snapshot.json``."""
    path = get_hermes_home() / PRICING_SNAPSHOT_FILENAME
    key = str(path)
    now = time.monotonic()
    with _overlay_lock:
        cached = _overlay_cache.get(key)
        if cached is not None and (now - cached[0]) < _OVERLAY_RESTAT_SECONDS:
            return cached[2]
    try:
        st = path.stat()
        sig: Optional[tuple[int, int]] = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _overlay_lock:
        cached = _overlay_cache.get(key)
        if cached is not None and cached[1] == sig:
            _overlay_cache[key] = (now, sig, cached[2])
            return cached[2]
    loaded = _load_overlay_file(path) if sig is not None else {}
    with _overlay_lock:
        _overlay_cache[key] = (now, sig, loaded)
    return loaded


def _normalize_model_for_vendor(model: str, vendor: str, raw_provider: str) -> str:
    from agent.model_metadata import strip_codex_context_variant_suffix

    cleaned = (model or "").strip().lower()
    if raw_provider == "openai-codex":
        cleaned = strip_codex_context_variant_suffix(cleaned)
    if vendor and cleaned.startswith(vendor + "/"):
        cleaned = cleaned[len(vendor) + 1:]
    if vendor == "anthropic":
        cleaned = _DOTTED_VERSION_RE.sub(r"\1-\2", cleaned)
    return cleaned


def _lookup_overlay_in_vendor(
    vendor: str, model: str, overlay: dict[str, dict[str, RateCard]],
) -> Optional[RateCard]:
    overrides = overlay.get("__overrides__")
    if overrides:
        card = overrides.get(f"{vendor}/{model}") or overrides.get(model)
        if card is not None:
            return card
    overlay_vendor = overlay.get(vendor)
    if overlay_vendor and model in overlay_vendor:
        return overlay_vendor[model]
    return None


def _lookup_bundled_unambiguous_bare(cleaned: str) -> tuple[bool, Optional[RateCard]]:
    """Return (resolved, card) from curated tables without reading the disk overlay."""
    if not cleaned:
        return True, None
    if "/" in cleaned:
        prefix, bare = cleaned.split("/", 1)
        vendor = _PROVIDER_TO_VENDOR.get(prefix)
        if vendor and vendor != "openrouter":
            normalized = _normalize_model_for_vendor(bare, vendor, vendor)
            bundled = _BUNDLED_TABLES.get(vendor, {}).get(normalized)
            if bundled is not None:
                return True, bundled
        return False, None
    matches: list[RateCard] = []
    for vendor, table in _BUNDLED_TABLES.items():
        candidate = _normalize_model_for_vendor(cleaned, vendor, vendor)
        if candidate in table:
            matches.append(table[candidate])
    if len(matches) == 1:
        return True, matches[0]
    if matches:
        return True, None
    return False, None


def _lookup_overlay_unambiguous_bare(
    cleaned: str, overlay: dict[str, dict[str, RateCard]],
) -> Optional[RateCard]:
    if not cleaned:
        return None
    if "/" in cleaned:
        prefix, bare = cleaned.split("/", 1)
        vendor = _PROVIDER_TO_VENDOR.get(prefix)
        if vendor and vendor != "openrouter":
            return _lookup_overlay_in_vendor(vendor, _normalize_model_for_vendor(bare, vendor, vendor), overlay)
    overrides = overlay.get("__overrides__")
    if overrides and cleaned in overrides:
        return overrides[cleaned]
    overlay_matches: list[RateCard] = []
    for vendor, table in overlay.items():
        if vendor in {"__overrides__", "openrouter"}:
            continue
        candidate = _normalize_model_for_vendor(cleaned, vendor, vendor)
        if candidate in table:
            overlay_matches.append(table[candidate])
    return overlay_matches[0] if len(overlay_matches) == 1 else None


def _lookup_openrouter(model: str) -> Optional[RateCard]:
    cleaned = (model or "").strip().lower()
    if not cleaned:
        return None
    # Precedence matches direct vendors: curated bundled card > reference_overrides > live overlay.
    if "/" in cleaned:
        prefix, bare = cleaned.split("/", 1)
        vendor = _PROVIDER_TO_VENDOR.get(prefix)
        if vendor and vendor != "openrouter":
            normalized = _normalize_model_for_vendor(bare, vendor, vendor)
            bundled = _BUNDLED_TABLES.get(vendor, {}).get(normalized)
            if bundled is not None:
                return bundled
    else:
        resolved, bundled = _lookup_bundled_unambiguous_bare(cleaned)
        if resolved:
            return bundled
    overlay = _overlay_tables()
    overrides = overlay.get("__overrides__")
    if overrides:
        card = overrides.get(f"openrouter/{cleaned}") or overrides.get(cleaned)
        if card is not None:
            return card
    or_overlay = overlay.get("openrouter")
    if or_overlay and cleaned in or_overlay:
        return or_overlay[cleaned]
    if "/" in cleaned:
        prefix, bare = cleaned.split("/", 1)
        vendor = _PROVIDER_TO_VENDOR.get(prefix)
        if vendor and vendor != "openrouter":
            normalized = _normalize_model_for_vendor(bare, vendor, vendor)
            return overlay.get(vendor, {}).get(normalized)
    return _lookup_overlay_unambiguous_bare(cleaned, overlay)


def _api_value_rate_card(model: str, *, provider: str) -> tuple[str, Optional[RateCard], Optional[str]]:
    name, card, source = _find_rate_card(model, provider=provider)
    return name, _in_force(card) if card is not None else None, source


def _find_rate_card(model: str, *, provider: str) -> tuple[str, Optional[RateCard], Optional[str]]:
    raw_provider = (provider or "").strip().lower()
    if raw_provider in {"", "unknown"}:
        cleaned = (model or "").strip().lower()
        resolved, bundled = _lookup_bundled_unambiguous_bare(cleaned)
        if resolved:
            return cleaned, bundled, bundled.source_url if bundled else None
        card = _lookup_overlay_unambiguous_bare(cleaned, _overlay_tables())
        return cleaned, card, card.source_url if card else None
    vendor = _PROVIDER_TO_VENDOR.get(raw_provider)
    if vendor is None:
        return (model or "").strip().lower(), None, None
    if vendor == "openrouter":
        card = _lookup_openrouter(model)
        return (model or "").strip().lower(), card, card.source_url if card else None
    normalized = _normalize_model_for_vendor(model, vendor, raw_provider)
    bundled = _BUNDLED_TABLES.get(vendor, {}).get(normalized)
    if bundled is not None:
        return normalized, bundled, bundled.source_url
    card = _lookup_overlay_in_vendor(vendor, normalized, _overlay_tables())
    default_source = card.source_url if card else _VENDOR_SOURCES.get(vendor)
    return normalized, card, default_source


def estimate_api_value(model: str, usage: CanonicalUsage, *, provider: str) -> dict:
    """API-list-price wire value. Decimal calculation is shared with aggregate estimates."""
    result = estimate_api_value_decimal(model, usage, provider=provider)
    if result["estimated_cost_usd"] is not None:
        result["estimated_cost_usd"] = float(result["estimated_cost_usd"])
    return result


def estimate_aggregate_api_value_decimal(
    model: str,
    usage: CanonicalUsage,
    *,
    provider: str,
    api_call_count: int,
    tier_reason: str = "aggregate usage: original call boundaries unavailable for context-tier pricing",
) -> dict:
    """Retained counters are exact only when missing boundaries cannot change rates."""
    # Counter-only aggregates cannot identify omitted usage. Exactness assumes every counted call reported tokens.
    value = estimate_api_value_decimal(model, usage, provider=provider)
    minimum = value["estimated_cost_usd"]
    if minimum is not None:
        if not usage.total_tokens and api_call_count:
            value.update(estimated_cost_usd=None, status="unknown", reason="token usage unavailable for completed call")
            minimum = None
        elif api_call_count != 1:
            standard = estimate_api_value_decimal(model, usage, provider=provider, standard_tier=True)
            if minimum != standard["estimated_cost_usd"]:
                value.update(estimated_cost_usd=None, status="minimum", reason=tier_reason)
                minimum = standard["estimated_cost_usd"]
    value["minimum_estimated_cost_usd"] = minimum
    return value


def get_api_value_rates(model: str, *, provider: str) -> dict | None:
    """Offline base-tier USD list rates per million, independent of usage or billing mode."""
    _, card, source = _api_value_rate_card(model, provider=provider)
    if card is None:
        return None
    return {
        "input_usd_per_million": float(card.input),
        "output_usd_per_million": float(card.output),
        "cache_read_usd_per_million": float(card.cache_read) if card.cache_read is not None else None,
        "cache_write_usd_per_million": float(card.cache_write) if card.cache_write is not None else None,
        "pricing_date": card.pricing_date,
        "source_url": source,
    }


def _active_rates(card: RateCard, prompt_tokens: int, *, standard_tier: bool) -> tuple[
    Decimal, Decimal, Optional[Decimal], Optional[Decimal], Optional[Decimal], Optional[Decimal]
]:
    if not standard_tier and card.tiers:
        for tier in card.tiers:
            if tier.matches(prompt_tokens):
                return (
                    tier.input,
                    tier.output,
                    tier.cache_read if tier.cache_read is not None else card.cache_read,
                    tier.cache_write if tier.cache_write is not None else card.cache_write,
                    tier.cache_write_1h if tier.cache_write_1h is not None else card.cache_write_1h,
                    tier.cache_write_12h if tier.cache_write_12h is not None else card.cache_write_12h,
                )
    return card.input, card.output, card.cache_read, card.cache_write, card.cache_write_1h, card.cache_write_12h


def _cache_write_cost(
    usage: CanonicalUsage,
    write_rate: Optional[Decimal],
    write_1h_rate: Optional[Decimal],
    write_12h_rate: Optional[Decimal],
) -> tuple[Optional[Decimal], Optional[str]]:
    if not usage.cache_write_tokens:
        return Decimal(0), None
    ttl_map = dict(usage.cache_write_by_ttl) if usage.cache_write_by_ttl else {}
    one_hour = min(ttl_map.get("1h", 0), usage.cache_write_tokens)
    twelve_hour = min(ttl_map.get("12h", 0), max(0, usage.cache_write_tokens - one_hour))
    standard_writes = usage.cache_write_tokens - one_hour - twelve_hour
    total = Decimal(0)
    for tokens, rate in (
        (standard_writes, write_rate),
        (one_hour, write_1h_rate if write_1h_rate is not None else write_rate),
        (twelve_hour, write_12h_rate if write_12h_rate is not None else write_rate),
    ):
        if not tokens:
            continue
        if rate is None:
            return None, "cache_write price not published in the snapshot"
        total += Decimal(tokens) * rate / _ONE_MILLION
    return total, None


def estimate_api_value_decimal(
    model: str,
    usage: CanonicalUsage,
    *,
    provider: str,
    standard_tier: bool = False,
) -> dict:
    """Standard processing API equivalent. Discounts, speed tiers, tools and tax excluded.

    This deliberately ignores subscription billing_mode. Context-tier models apply their
    long-context rates to the whole request when prompt tokens cross the model's threshold.
    standard_tier skips that premium to bound cumulative usage with unknown call boundaries.
    """
    _, card, source = _api_value_rate_card(model, provider=provider)
    result = {
        "estimated_cost_usd": None,
        "status": "unknown",
        "reason": None,
        "pricing_date": card.pricing_date if card is not None else PRICING_DATE,
        "source_url": source,
        "basis": "standard_api_list_price",
        "currency": "USD",
    }
    if card is None:
        return {**result, "reason": "model/provider not in the sourced price table"}
    counts = (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_write_tokens)
    if any(type(n) is not int or n < 0 for n in counts):
        return {**result, "reason": "invalid token counts"}
    r_in, r_out, r_read, r_write, r_write_1h, r_write_12h = _active_rates(
        card, usage.prompt_tokens, standard_tier=standard_tier,
    )
    cost = Decimal(0)
    for name, tokens, rate in (
        ("input", usage.input_tokens, r_in),
        ("output", usage.output_tokens, r_out),
        ("cache_read", usage.cache_read_tokens, r_read),
    ):
        if tokens and rate is None:
            return {**result, "reason": f"{name} price not published in the snapshot"}
        if rate is not None and tokens:
            cost += Decimal(tokens) * rate / _ONE_MILLION
    write_cost, write_err = _cache_write_cost(usage, r_write, r_write_1h, r_write_12h)
    if write_err is not None or write_cost is None:
        return {**result, "reason": write_err}
    cost += write_cost
    return {**result, "estimated_cost_usd": cost, "status": "est"}
