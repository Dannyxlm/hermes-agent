"""API-list-price value contracts: multi-vendor rates, context tiers, cache TTLs, and offline overlays."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from agent.api_value_pricing import (
    PRICING_SNAPSHOT_FILENAME,
    estimate_aggregate_api_value_decimal,
    estimate_api_value,
    estimate_api_value_decimal,
    get_api_value_rates,
    invalidate_pricing_overlay_cache,
)
from agent.usage_pricing import CanonicalUsage, estimate_usage_cost
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session, seed_usage
from tui_gateway import server


@pytest.mark.parametrize("model,provider,usage,expected", [
    # GPT-6.3 Astra short (<=272K) and long (>272K) via Codex subscription route
    ("gpt-6.3-astra", "openai-codex",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=50_000, cache_write_tokens=20_000),
     Decimal("1.42")),
    ("gpt-6.3-astra", "openai-codex",
     CanonicalUsage(input_tokens=300_000, output_tokens=10_000, cache_read_tokens=50_000, cache_write_tokens=20_000),
     Decimal("5.84")),
    # GPT-6.1 Terra short and long
    ("gpt-6.1-terra", "openai-codex",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=100_000, cache_write_tokens=10_000),
     Decimal("0.1675")),
    ("gpt-6.1-terra", "openai-codex",
     CanonicalUsage(input_tokens=300_000, output_tokens=10_000),
     Decimal("0.675")),
    # Claude Fable 5.2 (flat 1M, 0.025x cache read, 5m write)
    ("claude-fable-5-2", "anthropic",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=500_000, cache_write_tokens=50_000),
     Decimal("1.80")),
    # Claude Haiku 5.5 via custom claude-api alias: <=100K vs >100K (5x tier)
    ("claude-haiku-5-5", "claude-api",
     CanonicalUsage(input_tokens=50_000, output_tokens=10_000, cache_read_tokens=50_000),
     Decimal("0.0105")),
    ("claude-haiku-5-5", "claude-api",
     CanonicalUsage(input_tokens=50_001, output_tokens=10_000, cache_read_tokens=50_000),
     Decimal("0.0525005")),
    # Gemini 4 Neon via Google AI Ultra subscription route
    ("gemini-4-neon", "google-ai-ultra",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000, cache_read_tokens=200_000),
     Decimal("0.48")),
    # Grok 4.7 via xAI OAuth: <200K vs >=200K inclusive boundary
    ("grok-4.7", "xai-oauth",
     CanonicalUsage(input_tokens=199_999, output_tokens=10_000),
     Decimal("0.459998")),
    ("grok-4.7", "xai-oauth",
     CanonicalUsage(input_tokens=200_000, output_tokens=10_000),
     Decimal("0.92")),
    # Meta Muse Spark 1.3 via OpenRouter
    ("meta/muse-spark-1.3", "openrouter",
     CanonicalUsage(input_tokens=100_000, output_tokens=20_000, cache_read_tokens=100_000),
     Decimal("0.225")),
    # OpenRouter vendor-prefixed first-party models (including Anthropic dotted slug)
    ("anthropic/claude-fable-5.2", "openrouter",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000),
     Decimal("1.20")),
    ("google/gemini-4-neon", "openrouter",
     CanonicalUsage(input_tokens=100_000, output_tokens=10_000),
     Decimal("0.45")),
])
def test_bundled_rates_and_context_tiers_match_published_cards(model, provider, usage, expected):
    result = estimate_api_value_decimal(model, usage, provider=provider)
    assert result["status"] == "est", result
    assert result["estimated_cost_usd"] == expected
    assert result["source_url"] and result["source_url"].startswith("https://")
    rates = get_api_value_rates(model, provider=provider)
    assert rates is not None and rates["source_url"] == result["source_url"]


def test_claude_cache_write_respects_5m_vs_1h_tiers_including_haiku_long_context():
    # Opus 5.5: 5m=$5/M, 1h=$8/M
    usage_split = CanonicalUsage(
        cache_write_tokens=100_000,
        cache_write_by_ttl=(("5m", 40_000), ("1h", 60_000)),
    )
    opus = estimate_api_value_decimal("claude-opus-5-5", usage_split, provider="anthropic")
    assert opus["estimated_cost_usd"] == Decimal("0.20") + Decimal("0.48")

    # Haiku 5.5 >100K prompt: 5m=$0.625/M, 1h=$1.00/M
    haiku_long = CanonicalUsage(
        input_tokens=10_000,
        cache_write_tokens=100_000,
        cache_write_by_ttl=(("1h", 100_000),),
    )
    haiku = estimate_api_value_decimal("claude-haiku-5-5", haiku_long, provider="anthropic")
    assert haiku["estimated_cost_usd"] == Decimal("0.005") + Decimal("0.10")


@pytest.mark.parametrize("model,provider,prompt_tokens,expected_min", [
    ("gpt-6.3-astra", "openai-codex", 300_000, Decimal("2.40")),
    ("claude-haiku-5-5", "anthropic", 150_000, Decimal("0.015")),
    ("grok-4.7", "xai-oauth", 200_000, Decimal("0.40")),
])
def test_aggregate_multi_call_crossing_tier_returns_minimum_floor(model, provider, prompt_tokens, expected_min):
    usage = CanonicalUsage(input_tokens=prompt_tokens)
    agg = estimate_aggregate_api_value_decimal(model, usage, provider=provider, api_call_count=3)
    assert agg["status"] == "minimum"
    assert agg["estimated_cost_usd"] is None
    assert agg["minimum_estimated_cost_usd"] == expected_min
    single = estimate_aggregate_api_value_decimal(model, usage, provider=provider, api_call_count=1)
    assert single["status"] == "est"
    assert single["estimated_cost_usd"] > expected_min


def test_missing_provider_resolves_unambiguous_exact_model_but_local_and_mismatch_stay_unknown():
    assert estimate_api_value("gpt-6.3-astra", CanonicalUsage(input_tokens=100_000), provider="")["status"] == "est"
    assert estimate_api_value("claude-opus-5-5", CanonicalUsage(input_tokens=100_000), provider="unknown")["status"] == "est"
    assert estimate_api_value("gpt-6.3-astra", CanonicalUsage(input_tokens=100_000), provider="local")["status"] == "unknown"
    assert estimate_api_value("gemini-4-neon", CanonicalUsage(input_tokens=100_000), provider="anthropic")["status"] == "unknown"


def test_usage_pricing_direct_routes_reflect_new_models_and_post_intro_gemini():
    haiku_short = estimate_usage_cost("claude-haiku-5-5", CanonicalUsage(input_tokens=50_000, output_tokens=10_000),
                                      provider="anthropic")
    haiku_long = estimate_usage_cost("claude-haiku-5-5", CanonicalUsage(input_tokens=150_000, output_tokens=10_000),
                                     provider="anthropic")
    assert haiku_short.status == "estimated" and haiku_short.amount_usd == Decimal("0.01")
    assert haiku_long.status == "estimated" and haiku_long.amount_usd == Decimal("0.10")

    astra = estimate_usage_cost("gpt-6.3-astra", CanonicalUsage(input_tokens=100_000, output_tokens=10_000),
                                provider="openai-api")
    assert astra.status == "estimated" and astra.amount_usd == Decimal("1.20")

    carbon = estimate_usage_cost("gemini-4-carbon", CanonicalUsage(input_tokens=1_000_000, output_tokens=1_000_000),
                                 provider="gemini")
    assert carbon.status == "estimated" and carbon.amount_usd == Decimal("24.00")


def test_overlay_prices_new_models_reprices_historical_nulls_and_isolates_profiles(tmp_path, monkeypatch):
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    monkeypatch.setattr(server, "_hermes_home", home_a)
    monkeypatch.setattr(server, "_current_profile_name", lambda: "default")
    invalidate_pricing_overlay_cache()

    # Seed historical usage for a future model with NULL cost before any overlay exists.
    with open_persistence(profile_scope(home=home_a), eager=True) as db:
        seed_session(db, "future-chat", "desktop")
        seed_usage(db, "future-chat", model="gpt-7.0-nova", billing_provider="openai-codex",
                   input_tokens=100_000, output_tokens=10_000, api_call_count=1, turn_id="t1")
        stored_cost = raw_holder(db)._read_one("SELECT estimated_cost_usd FROM usage_events")[0]
        assert stored_cost is None

        before = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "usage.rollup",
                                        "params": {"window": "7d"}})["result"]
        assert before["totals"]["cost_status"] == "unknown"
        assert before["models"][0]["rates"] is None

        # Write dated overlay for home_a; bundled rows must stay protected even if overlay tries to override them.
        snapshot = {
            "schema_version": 1,
            "pricing_date": "2026-12-22",
            "providers": {
                "openai": {
                    "gpt-7.0-nova": {
                        "input": "12",
                        "output": "60",
                        "cache_read": "0.6",
                        "cache_write": "15",
                        "pricing_date": "2026-12-22",
                        "source_url": "https://models.dev",
                        "source_kind": "models_dev",
                    },
                    "gpt-6.3-astra": {
                        "input": "999",
                        "output": "999",
                        "pricing_date": "2026-12-22",
                        "source_url": "https://models.dev",
                    },
                },
            },
            "reference_overrides": {
                "google/gemini-5-preview-sub": {
                    "input": "3",
                    "output": "15",
                    "cache_read": "0.15",
                    "pricing_date": "2026-12-22",
                    "source_url": "https://ai.google.dev/gemini-api/docs/pricing",
                    "source_kind": "reference_sibling",
                    "reference_model": "gemini-4-neon",
                },
            },
        }
        (home_a / PRICING_SNAPSHOT_FILENAME).write_text(json.dumps(snapshot), encoding="utf-8")
        invalidate_pricing_overlay_cache()

        # Re-read usage.rollup (read-only): historical NULL event reprices cleanly!
        after = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "usage.rollup",
                                       "params": {"window": "7d"}})["result"]
        assert after["totals"]["cost_status"] == "est"
        assert after["totals"]["estimated_cost_usd"] == pytest.approx(1.80)
        assert after["models"][0]["rates"]["pricing_date"] == "2026-12-22"
        assert after["models"][0]["rates"]["source_url"] == "https://models.dev"
        # Bundled curated rate card beats overlay attempt to overwrite gpt-6.3-astra.
        assert get_api_value_rates("gpt-6.3-astra", provider="openai-codex")["input_usd_per_million"] == 8.0
        # Explicit reference override works for subscription-only preview models.
        sub_rates = get_api_value_rates("gemini-5-preview-sub", provider="google-ai-ultra")
        assert sub_rates is not None and sub_rates["input_usd_per_million"] == 3.0

        # Profile isolation: home_b has no overlay, so gpt-7.0-nova remains unknown there.
        monkeypatch.setenv("HERMES_HOME", str(home_b))
        invalidate_pricing_overlay_cache()
        assert get_api_value_rates("gpt-7.0-nova", provider="openai-codex") is None
