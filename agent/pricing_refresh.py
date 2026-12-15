"""Weekly pricing snapshot refresh and unpriced-model audit.

Fetches OpenRouter's models API and models.dev's registry, validates rates with strict Decimal
and sentinel filtering, merges context tiers and 5m/1h cache-write rates, atomically writes
``<HERMES_HOME>/pricing_snapshot.json`` (preserving human-reviewed ``reference_overrides``),
detects bundled-rate drift, and audits ``state.db`` read-only for any used model still lacking
a list price.

Run via Hermes cron (or manually):
    python -m agent.pricing_refresh --all-profiles --alert-on-unpriced
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from agent.api_value_pricing import (
    PRICING_SNAPSHOT_FILENAME,
    bundled_rate_cards,
    estimate_aggregate_api_value_decimal,
    invalidate_pricing_overlay_cache,
)
from agent.runtime_scope import bind_profile_scope
from agent.usage_pricing import CanonicalUsage
from hermes_constants import get_hermes_home
from utils import atomic_json_write

MODELS_DEV_URL = "https://models.dev/api.json"
MODELS_DEV_SOURCE = "https://models.dev"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_SOURCE = "https://openrouter.ai/api/v1/models"
SCHEMA_VERSION = 1

_ONE_MILLION = Decimal(1_000_000)
_MAX_RATE_PER_MILLION = Decimal(10_000)
_FIRST_PARTY_VENDORS = ("openai", "anthropic", "google", "xai", "meta", "deepseek")
_OPENROUTER_VENDOR_MAP = {
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "google",
    "x-ai": "xai",
    "meta": "meta",
    "deepseek": "deepseek",
}
_EXCLUDED_VARIANT_SUFFIXES = (":batch", ":free", ":exacto", ":extended", "-contributor", "-healthcare")
_DOTTED_VERSION_RE = re.compile(r"(\d+)\.(\d+)")


class PricingRefreshError(RuntimeError):
    """Raised when catalog input or an existing snapshot fails safety validation."""


@dataclass(frozen=True)
class UnpricedModelRow:
    """Content-free aggregate of an unpriced (provider, model) pair observed in state.db."""

    profile: str
    provider: str
    model: str
    events: int
    calls: int
    total_tokens: int
    reason: str = ""


@dataclass(frozen=True)
class BundledDriftRow:
    """A bundled curated rate whose live catalog base price differs (for human review)."""

    vendor: str
    model: str
    bundled: dict[str, Optional[str]]
    catalog: dict[str, Optional[str]]
    catalog_source: str


@dataclass(frozen=True)
class RefreshReport:
    """Structured outcome of a pricing refresh and usage-gap audit."""

    pricing_date: str
    generated_at: str
    dry_run: bool
    profiles: tuple[str, ...]
    models_dev_count: int
    openrouter_count: int
    overlay_model_count: int
    newly_priced_used_models: tuple[UnpricedModelRow, ...]
    unpriced_used_models: tuple[UnpricedModelRow, ...]
    bundled_drift: tuple[BundledDriftRow, ...]
    written_paths: tuple[str, ...]


def _parse_nonneg_decimal(value: Any, *, max_value: Optional[Decimal] = _MAX_RATE_PER_MILLION) -> Optional[Decimal]:
    """Non-negative finite Decimal within plausibility ceiling, or None for sentinel/invalid values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    if max_value is not None and parsed > max_value:
        return None
    return parsed


def _is_sentinel(value: Any) -> bool:
    """True when a present value is negative or non-finite (e.g. OpenRouter '-1' variable sentinel)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str) and not value.strip():
        return False
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return True
    return (not parsed.is_finite()) or parsed < 0


def _dec_str(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _is_excluded_variant(model_id: str) -> bool:
    low = model_id.lower()
    return any(low.endswith(suffix) for suffix in _EXCLUDED_VARIANT_SUFFIXES)


def _canonical_vendor_model(vendor: str, model_id: str) -> str:
    cleaned = model_id.strip().lower()
    if vendor == "anthropic":
        cleaned = _DOTTED_VERSION_RE.sub(r"\1-\2", cleaned)
    return cleaned


def _parse_models_dev_tiers(vendor: str, cost: dict[str, Any]) -> list[dict[str, Any]]:
    tiers: list[dict[str, Any]] = []
    raw_tiers = cost.get("tiers")
    if not isinstance(raw_tiers, list):
        return tiers
    for item in raw_tiers:
        if not isinstance(item, dict):
            continue
        meta = item.get("tier")
        if not isinstance(meta, dict) or meta.get("type") != "context":
            continue
        size = meta.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            continue
        t_in = _parse_nonneg_decimal(item.get("input"))
        t_out = _parse_nonneg_decimal(item.get("output"))
        if t_in is None or t_out is None:
            continue
        tiers.append({
            "threshold_tokens": size,
            "inclusive": vendor == "xai",
            "input": _dec_str(t_in),
            "output": _dec_str(t_out),
            "cache_read": _dec_str(_parse_nonneg_decimal(item.get("cache_read"))),
            "cache_write": _dec_str(_parse_nonneg_decimal(item.get("cache_write"))),
            "cache_write_1h": _dec_str(_parse_nonneg_decimal(item.get("cache_write_1h"))),
        })
    tiers.sort(key=lambda t: t["threshold_tokens"], reverse=True)
    return tiers


def parse_models_dev_rates(payload: Any, *, pricing_date: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Extract validated per-million USD rate records from a models.dev api.json payload."""
    if not isinstance(payload, dict):
        return {}
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for vendor in (*_FIRST_PARTY_VENDORS, "openrouter"):
        provider_obj = payload.get(vendor)
        if not isinstance(provider_obj, dict):
            continue
        models = provider_obj.get("models")
        if not isinstance(models, dict):
            continue
        bucket = result.setdefault(vendor, {})
        for raw_id, mdata in models.items():
            if not isinstance(raw_id, str) or not isinstance(mdata, dict):
                continue
            if _is_excluded_variant(raw_id):
                continue
            cost = mdata.get("cost")
            if not isinstance(cost, dict):
                continue
            c_in = _parse_nonneg_decimal(cost.get("input"))
            c_out = _parse_nonneg_decimal(cost.get("output"))
            if c_in is None or c_out is None or (c_in == 0 and c_out == 0):
                continue
            model_key = raw_id.strip().lower() if vendor == "openrouter" else _canonical_vendor_model(vendor, raw_id)
            if not model_key:
                continue
            bucket[model_key] = {
                "input": _dec_str(c_in),
                "output": _dec_str(c_out),
                "cache_read": _dec_str(_parse_nonneg_decimal(cost.get("cache_read"))),
                "cache_write": _dec_str(_parse_nonneg_decimal(cost.get("cache_write"))),
                "cache_write_1h": _dec_str(_parse_nonneg_decimal(cost.get("cache_write_1h"))),
                "tiers": _parse_models_dev_tiers(vendor, cost),
                "pricing_date": pricing_date,
                "source_url": MODELS_DEV_SOURCE,
                "source_kind": "models_dev",
            }
    return result


def _per_million_from_token_rate(pricing: dict[str, Any], *keys: str) -> tuple[Optional[Decimal], bool]:
    """Parse first present per-token key and multiply by 1M. Returns (value, rejected_sentinel)."""
    for key in keys:
        if key in pricing and pricing[key] not in (None, ""):
            raw = pricing[key]
            if _is_sentinel(raw):
                return None, True
            parsed = _parse_nonneg_decimal(raw, max_value=None)
            if parsed is None:
                return None, True
            per_million = parsed * _ONE_MILLION
            if not per_million.is_finite() or per_million > _MAX_RATE_PER_MILLION:
                return None, True
            return per_million, False
    return None, False


def _parse_openrouter_tiers(vendor: str, pricing: dict[str, Any]) -> list[dict[str, Any]]:
    overrides = pricing.get("overrides")
    if not isinstance(overrides, list):
        return []
    tiers: list[dict[str, Any]] = []
    for item in overrides:
        if not isinstance(item, dict):
            continue
        threshold = item.get("min_prompt_tokens")
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
            continue
        t_in, bad_in = _per_million_from_token_rate(item, "prompt")
        t_out, bad_out = _per_million_from_token_rate(item, "completion")
        if bad_in or bad_out or t_in is None or t_out is None:
            continue
        t_read, _ = _per_million_from_token_rate(item, "input_cache_read", "cache_read")
        t_write, _ = _per_million_from_token_rate(item, "input_cache_write", "cache_write")
        t_write_1h, _ = _per_million_from_token_rate(item, "input_cache_write_1h", "cache_write_1h")
        tiers.append({
            "threshold_tokens": threshold,
            "inclusive": vendor == "xai",
            "input": _dec_str(t_in),
            "output": _dec_str(t_out),
            "cache_read": _dec_str(t_read),
            "cache_write": _dec_str(t_write),
            "cache_write_1h": _dec_str(t_write_1h),
        })
    tiers.sort(key=lambda t: t["threshold_tokens"], reverse=True)
    return tiers


def _iter_openrouter_models(payload: Any) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return [
            (str(m.get("id") or ""), m.get("pricing") or {})
            for m in payload["data"]
            if isinstance(m, dict) and isinstance(m.get("id"), str)
        ]
    if isinstance(payload, dict):
        # Local ~/.hermes/cache/openrouter_model_metadata.json shape: {model_id: {"pricing": {...}}}
        return [
            (mid, m.get("pricing") or {})
            for mid, m in payload.items()
            if isinstance(mid, str) and isinstance(m, dict) and "/" in mid
        ]
    return []


def parse_openrouter_rates(payload: Any, *, pricing_date: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Extract validated per-million USD rate records from an OpenRouter /models payload."""
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_id, pricing in _iter_openrouter_models(payload):
        model_id = raw_id.strip().lower()
        if not model_id or _is_excluded_variant(model_id) or not isinstance(pricing, dict):
            continue
        if _is_sentinel(pricing.get("request")):
            continue
        c_in, bad_in = _per_million_from_token_rate(pricing, "prompt")
        c_out, bad_out = _per_million_from_token_rate(pricing, "completion")
        if bad_in or bad_out or c_in is None or c_out is None or (c_in == 0 and c_out == 0):
            continue
        c_read, bad_read = _per_million_from_token_rate(pricing, "input_cache_read", "cache_read", "cached_prompt")
        c_write, bad_write = _per_million_from_token_rate(pricing, "input_cache_write", "cache_write", "cache_creation")
        c_write_1h, bad_1h = _per_million_from_token_rate(pricing, "input_cache_write_1h", "cache_write_1h")
        if bad_read or bad_write or bad_1h:
            continue
        prefix, bare = model_id.split("/", 1) if "/" in model_id else ("", model_id)
        mapped_vendor = _OPENROUTER_VENDOR_MAP.get(prefix, "")
        record = {
            "input": _dec_str(c_in),
            "output": _dec_str(c_out),
            "cache_read": _dec_str(c_read),
            "cache_write": _dec_str(c_write),
            "cache_write_1h": _dec_str(c_write_1h),
            "tiers": _parse_openrouter_tiers(mapped_vendor, pricing),
            "pricing_date": pricing_date,
            "source_url": OPENROUTER_SOURCE,
            "source_kind": "openrouter",
        }
        result.setdefault("openrouter", {})[model_id] = record
        if mapped_vendor and bare and not _is_excluded_variant(bare):
            canonical = _canonical_vendor_model(mapped_vendor, bare)
            result.setdefault(mapped_vendor, {}).setdefault(canonical, dict(record))
    return result


def _enrich_cache_write_1h(target: dict[str, Any], donor: dict[str, Any]) -> dict[str, Any]:
    """Copy 1h cache-write rates from OpenRouter onto a models.dev record when absent."""
    merged = dict(target)
    if merged.get("cache_write_1h") is None and donor.get("cache_write_1h") is not None:
        merged["cache_write_1h"] = donor["cache_write_1h"]
    donor_tiers = {t["threshold_tokens"]: t for t in donor.get("tiers") or ()}
    if merged.get("tiers") and donor_tiers:
        updated_tiers = []
        for tier in merged["tiers"]:
            t_copy = dict(tier)
            match = donor_tiers.get(t_copy["threshold_tokens"])
            if match and t_copy.get("cache_write_1h") is None and match.get("cache_write_1h") is not None:
                t_copy["cache_write_1h"] = match["cache_write_1h"]
            updated_tiers.append(t_copy)
        merged["tiers"] = updated_tiers
    return merged


def merge_catalog_rates(
    models_dev_providers: dict[str, dict[str, dict[str, Any]]],
    openrouter_providers: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Merge models.dev (first-party priority) with OpenRouter (gap-fill + 1h cache write)."""
    merged: dict[str, dict[str, dict[str, Any]]] = {}
    all_vendors = sorted(set(models_dev_providers) | set(openrouter_providers))
    for vendor in all_vendors:
        md_rows = models_dev_providers.get(vendor) or {}
        or_rows = openrouter_providers.get(vendor) or {}
        bucket: dict[str, dict[str, dict[str, Any]]] = {}
        if vendor == "openrouter":
            # OpenRouter's own live API is authoritative for the openrouter provider bucket.
            for mid, row in md_rows.items():
                bucket[mid] = dict(row)
            for mid, row in or_rows.items():
                bucket[mid] = dict(row)
        else:
            for mid, row in or_rows.items():
                bucket[mid] = dict(row)
            for mid, row in md_rows.items():
                donor = or_rows.get(mid)
                bucket[mid] = _enrich_cache_write_1h(row, donor) if donor else dict(row)
        if bucket:
            merged[vendor] = bucket
    return merged


def detect_bundled_drift(catalog_providers: dict[str, dict[str, dict[str, Any]]]) -> list[BundledDriftRow]:
    """Compare bundled first-party base rates against live catalog rows (report only; never overwrite)."""
    drifted: list[BundledDriftRow] = []
    for vendor, cards in sorted(bundled_rate_cards().items()):
        live_vendor = catalog_providers.get(vendor) or {}
        for model_id, card in sorted(cards.items()):
            live = live_vendor.get(model_id)
            if not live:
                continue
            bundled_base = {
                "input": _dec_str(card.input),
                "output": _dec_str(card.output),
                "cache_read": _dec_str(card.cache_read),
                "cache_write": _dec_str(card.cache_write),
            }
            live_base = {
                "input": _dec_str(_parse_nonneg_decimal(live.get("input"))),
                "output": _dec_str(_parse_nonneg_decimal(live.get("output"))),
                "cache_read": _dec_str(_parse_nonneg_decimal(live.get("cache_read"))),
                "cache_write": _dec_str(_parse_nonneg_decimal(live.get("cache_write"))),
            }
            # Ignore absent cache_write on Google/OpenRouter storage-fee quirks when bundled is None.
            diffs = {
                k for k in ("input", "output", "cache_read", "cache_write")
                if bundled_base[k] != live_base[k] and not (k == "cache_write" and bundled_base[k] is None)
            }
            if diffs:
                drifted.append(BundledDriftRow(
                    vendor=vendor,
                    model=model_id,
                    bundled=bundled_base,
                    catalog=live_base,
                    catalog_source=str(live.get("source_url") or live.get("source_kind") or "catalog"),
                ))
    return drifted


def _fetch_json(url: str, *, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "hermes-pricing-refresh/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _read_local_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _open_readonly_state_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only=ON")

    def _authorize(action: int, arg1: Optional[str], *_rest: Any) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_DENY if (arg1 or "").lower() == "messages" else sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(_authorize)
    return conn


def _read_used_models(
    db_path: Path, *, days: int, now: float,
) -> list[tuple[str, str, int, int, int, int, int, int]]:
    """Return content-free (provider, model, events, calls, input, output, cache_read, cache_write)."""
    if not db_path.is_file():
        return []
    since = now - days * 86400
    conn = _open_readonly_state_db(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "usage_events" in tables:
            rows = conn.execute(
                """
                SELECT COALESCE(provider, ''), COALESCE(model, ''),
                       COUNT(*),
                       SUM(COALESCE(api_call_count, 0)),
                       SUM(COALESCE(input_tokens, 0)),
                       SUM(COALESCE(output_tokens, 0)),
                       SUM(COALESCE(cache_read_tokens, 0)),
                       SUM(COALESCE(cache_write_tokens, 0))
                FROM usage_events
                WHERE occurred_at >= ?
                GROUP BY COALESCE(provider, ''), COALESCE(model, '')
                HAVING SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                           + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) > 0
                ORDER BY SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                             + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) DESC
                """,
                (since,),
            ).fetchall()
            if rows:
                return [
                    (str(r[0]), str(r[1]), int(r[2]), int(r[3]), int(r[4]), int(r[5]), int(r[6]), int(r[7]))
                    for r in rows
                ]
        if "sessions" in tables:
            rows = conn.execute(
                """
                SELECT COALESCE(billing_provider, ''), COALESCE(model, ''),
                       COUNT(*),
                       SUM(COALESCE(api_call_count, 0)),
                       SUM(COALESCE(input_tokens, 0)),
                       SUM(COALESCE(output_tokens, 0)),
                       SUM(COALESCE(cache_read_tokens, 0)),
                       SUM(COALESCE(cache_write_tokens, 0))
                FROM sessions
                WHERE started_at >= ?
                GROUP BY COALESCE(billing_provider, ''), COALESCE(model, '')
                HAVING SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                           + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) > 0
                ORDER BY SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                             + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) DESC
                """,
                (since,),
            ).fetchall()
            return [
                (str(r[0]), str(r[1]), int(r[2]), int(r[3]), int(r[4]), int(r[5]), int(r[6]), int(r[7]))
                for r in rows
            ]
        return []
    finally:
        conn.close()


def scan_unpriced_usage(
    db_path: Path,
    *,
    profile: str = "default",
    days: int = 30,
    now: Optional[float] = None,
) -> list[UnpricedModelRow]:
    """Audit ``state.db`` read-only with the real estimator on summed token buckets."""
    used = _read_used_models(db_path, days=days, now=time.time() if now is None else now)
    unpriced: list[UnpricedModelRow] = []
    for provider, model, events, calls, inp, out, cache_read, cache_write in used:
        if not model:
            continue
        usage = CanonicalUsage(
            input_tokens=inp,
            output_tokens=out,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )
        estimate = estimate_aggregate_api_value_decimal(
            model, usage, provider=provider, api_call_count=max(1, calls),
        )
        if estimate["status"] == "unknown":
            unpriced.append(UnpricedModelRow(
                profile=profile,
                provider=provider or "unknown",
                model=model,
                events=events,
                calls=calls,
                total_tokens=usage.total_tokens,
                reason=str(estimate.get("reason") or ""),
            ))
    return unpriced


def _target_profiles(*, home: Optional[Path], all_profiles: bool) -> list[tuple[str, Path]]:
    if home is not None:
        return [(home.name or "default", home)]
    default_home = get_hermes_home()
    targets: list[tuple[str, Path]] = [("default", default_home)]
    if all_profiles:
        profiles_dir = default_home / "profiles"
        if profiles_dir.is_dir():
            for child in sorted(profiles_dir.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and (child / "state.db").is_file():
                    targets.append((child.name, child))
    return targets


def _load_existing_snapshot(snapshot_path: Path) -> dict[str, Any]:
    """Load an existing snapshot strictly; abort instead of silently dropping reference_overrides."""
    if not snapshot_path.is_file():
        return {}
    try:
        parsed = json.loads(snapshot_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise PricingRefreshError(
            f"Existing pricing snapshot at {snapshot_path} failed to parse ({exc}); aborting to preserve reference_overrides."
        ) from exc
    if not isinstance(parsed, dict):
        raise PricingRefreshError(
            f"Existing pricing snapshot at {snapshot_path} is not a JSON object; aborting to preserve reference_overrides."
        )
    return parsed


def _validate_catalog_counts(
    *, md_count: int, or_count: int, existing_snapshots: dict[str, dict[str, Any]],
) -> None:
    if md_count == 0 or or_count == 0:
        raise PricingRefreshError(
            f"Refusing to write degenerate pricing snapshot: models.dev={md_count}, openrouter={or_count} rows."
        )
    for profile_name, existing in existing_snapshots.items():
        sources = existing.get("sources")
        if not isinstance(sources, dict):
            continue
        for key, current_count in (("models_dev", md_count), ("openrouter", or_count)):
            meta = sources.get(key)
            if not isinstance(meta, dict):
                continue
            prev_count = meta.get("model_count")
            if isinstance(prev_count, int) and not isinstance(prev_count, bool) and prev_count >= 2:
                floor = (prev_count + 1) // 2
                if current_count < floor:
                    raise PricingRefreshError(
                        f"Refusing to write pricing snapshot for profile '{profile_name}': "
                        f"{key} row count dropped from {prev_count} to {current_count} (< {floor})."
                    )


def _build_snapshot_document(
    *,
    pricing_date: str,
    generated_at: str,
    providers: dict[str, dict[str, dict[str, Any]]],
    models_dev_count: int,
    openrouter_count: int,
    reference_overrides: dict[str, Any],
    bundled_drift: list[BundledDriftRow],
    unpriced_used: list[UnpricedModelRow],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "pricing_date": pricing_date,
        "sources": {
            "models_dev": {"url": MODELS_DEV_URL, "fetched_at": generated_at, "model_count": models_dev_count},
            "openrouter": {"url": OPENROUTER_MODELS_URL, "fetched_at": generated_at, "model_count": openrouter_count},
        },
        "providers": providers,
        "reference_overrides": reference_overrides,
        "bundled_drift": [asdict(item) for item in bundled_drift],
        "unpriced_used_models": [asdict(item) for item in unpriced_used],
    }


def refresh_pricing_snapshot(
    *,
    home: Optional[Path] = None,
    all_profiles: bool = False,
    models_dev_payload: Any = None,
    openrouter_payload: Any = None,
    local_cache_only: bool = False,
    scan_days: int = 30,
    dry_run: bool = False,
    now_dt: Optional[datetime] = None,
) -> RefreshReport:
    """Fetch, validate, merge, atomically write ``pricing_snapshot.json``, and audit 30d usage."""
    current = (now_dt or datetime.now(UTC)).astimezone(UTC)
    pricing_date = current.date().isoformat()
    generated_at = current.isoformat().replace("+00:00", "Z")
    targets = _target_profiles(home=home, all_profiles=all_profiles)
    primary_home = targets[0][1]

    if models_dev_payload is None:
        models_dev_payload = (
            _read_local_json(primary_home / "models_dev_cache.json")
            if local_cache_only
            else _fetch_json(MODELS_DEV_URL)
        )
    if openrouter_payload is None:
        openrouter_payload = (
            _read_local_json(primary_home / "cache" / "openrouter_model_metadata.json")
            if local_cache_only
            else _fetch_json(OPENROUTER_MODELS_URL)
        )

    md_providers = parse_models_dev_rates(models_dev_payload, pricing_date=pricing_date)
    or_providers = parse_openrouter_rates(openrouter_payload, pricing_date=pricing_date)
    merged = merge_catalog_rates(md_providers, or_providers)
    drift = detect_bundled_drift(merged)
    md_count = sum(len(rows) for rows in md_providers.values())
    or_count = len(or_providers.get("openrouter") or {})
    overlay_count = sum(len(rows) for rows in merged.values())

    existing_snapshots: dict[str, dict[str, Any]] = {
        profile_name: _load_existing_snapshot(profile_home / PRICING_SNAPSHOT_FILENAME)
        for profile_name, profile_home in targets
    }
    _validate_catalog_counts(md_count=md_count, or_count=or_count, existing_snapshots=existing_snapshots)

    # Capture which used models were unpriced BEFORE writing the new snapshot.
    before_unpriced: dict[tuple[str, str, str], UnpricedModelRow] = {}
    after_unpriced: list[UnpricedModelRow] = []
    written_paths: list[str] = []
    now_ts = current.timestamp()

    for profile_name, profile_home in targets:
        snapshot_path = profile_home / PRICING_SNAPSHOT_FILENAME
        db_path = profile_home / "state.db"
        with bind_profile_scope(profile_home, hydrate_secrets=False):
            try:
                invalidate_pricing_overlay_cache()
                for row in scan_unpriced_usage(db_path, profile=profile_name, days=scan_days, now=now_ts):
                    before_unpriced[(row.profile, row.provider, row.model)] = row

                raw_overrides = existing_snapshots[profile_name].get("reference_overrides")
                overrides = dict(raw_overrides) if isinstance(raw_overrides, dict) else {}
                doc = _build_snapshot_document(
                    pricing_date=pricing_date,
                    generated_at=generated_at,
                    providers=merged,
                    models_dev_count=md_count,
                    openrouter_count=or_count,
                    reference_overrides=overrides,
                    bundled_drift=drift,
                    unpriced_used=[],
                )
                if not dry_run:
                    atomic_json_write(snapshot_path, doc)
                    invalidate_pricing_overlay_cache()
                    still_unpriced = scan_unpriced_usage(db_path, profile=profile_name, days=scan_days, now=now_ts)
                    if still_unpriced:
                        doc["unpriced_used_models"] = [asdict(item) for item in still_unpriced]
                        atomic_json_write(snapshot_path, doc)
                        invalidate_pricing_overlay_cache()
                    written_paths.append(str(snapshot_path))
                    after_unpriced.extend(still_unpriced)
                else:
                    # Dry-run: check which used models would still be unpriced against the candidate doc.
                    still_unpriced = _dry_run_unpriced(db_path, profile_name, doc, scan_days, now_ts)
                    after_unpriced.extend(still_unpriced)
            finally:
                invalidate_pricing_overlay_cache()

    after_keys = {(r.profile, r.provider, r.model) for r in after_unpriced}
    newly_priced = tuple(
        row for key, row in before_unpriced.items() if key not in after_keys
    )
    return RefreshReport(
        pricing_date=pricing_date,
        generated_at=generated_at,
        dry_run=dry_run,
        profiles=tuple(name for name, _ in targets),
        models_dev_count=md_count,
        openrouter_count=or_count,
        overlay_model_count=overlay_count,
        newly_priced_used_models=newly_priced,
        unpriced_used_models=tuple(after_unpriced),
        bundled_drift=tuple(drift),
        written_paths=tuple(written_paths),
    )


def _dry_run_unpriced(
    db_path: Path, profile_name: str, candidate_doc: dict[str, Any], scan_days: int, now_ts: float,
) -> list[UnpricedModelRow]:
    """Evaluate unpriced usage against a candidate snapshot without touching the profile home."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="hermes-pricing-dryrun-") as tmp:
        tmp_home = Path(tmp)
        atomic_json_write(tmp_home / PRICING_SNAPSHOT_FILENAME, candidate_doc)
        with bind_profile_scope(tmp_home, hydrate_secrets=False):
            try:
                invalidate_pricing_overlay_cache()
                return scan_unpriced_usage(db_path, profile=profile_name, days=scan_days, now=now_ts)
            finally:
                invalidate_pricing_overlay_cache()


def format_refresh_report(report: RefreshReport) -> str:
    """Concise human/cron-deliverable summary of a pricing refresh run."""
    mode = "DRY RUN" if report.dry_run else "UPDATED"
    lines = [
        f"Model pricing refresh ({mode}) · {report.pricing_date}",
        f"Sources: models.dev ({report.models_dev_count} rows), OpenRouter ({report.openrouter_count} rows) → {report.overlay_model_count} overlay entries",
        f"Profiles audited: {', '.join(report.profiles)}",
    ]
    if report.newly_priced_used_models:
        lines.append(f"Newly priced used models ({len(report.newly_priced_used_models)}):")
        for row in report.newly_priced_used_models:
            lines.append(f"  + [{row.profile}] {row.provider}/{row.model} ({row.total_tokens:,} tokens)")
    if report.bundled_drift:
        lines.append(f"Bundled rate drift detected for review ({len(report.bundled_drift)}):")
        for item in report.bundled_drift:
            lines.append(
                f"  ~ {item.vendor}/{item.model}: bundled={item.bundled} vs catalog={item.catalog} ({item.catalog_source})"
            )
    if report.unpriced_used_models:
        lines.append(f"ALERT — Unpriced used models remaining ({len(report.unpriced_used_models)}):")
        for row in report.unpriced_used_models:
            reason_suffix = f" — {row.reason}" if row.reason else ""
            lines.append(
                f"  ! [{row.profile}] {row.provider}/{row.model}: "
                f"{row.total_tokens:,} tokens ({row.events} events){reason_suffix}"
            )
    else:
        lines.append("All used models in the audit window have list prices.")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent.pricing_refresh",
        description="Refresh <HERMES_HOME>/pricing_snapshot.json from models.dev + OpenRouter and audit unpriced usage.",
    )
    parser.add_argument("--home", type=Path, default=None, help="Explicit Hermes profile home to refresh")
    parser.add_argument("--all-profiles", action="store_true", help="Refresh default and every named profile with state.db")
    parser.add_argument("--days", type=int, default=30, help="Usage audit window in days (default: 30)")
    parser.add_argument("--dry-run", action="store_true", help="Compute report without writing pricing_snapshot.json")
    parser.add_argument("--local-cache-only", action="store_true", help="Read local cache files instead of hitting the network")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report")
    parser.add_argument(
        "--alert-on-unpriced",
        action="store_true",
        help="Exit with code 2 when any used model still has no list price",
    )
    parser.add_argument(
        "--alert-on-drift",
        action="store_true",
        help="Exit with code 3 when bundled curated rates differ from live catalog rates",
    )
    args = parser.parse_args(argv)
    try:
        report = refresh_pricing_snapshot(
            home=args.home,
            all_profiles=args.all_profiles,
            local_cache_only=args.local_cache_only,
            scan_days=max(1, args.days),
            dry_run=args.dry_run,
        )
    except PricingRefreshError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(asdict(report), indent=2))
    else:
        print(format_refresh_report(report))
    if args.alert_on_unpriced and report.unpriced_used_models:
        return 2
    if args.alert_on_drift and report.bundled_drift:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
