"""Weekly pricing refresh: catalog parsing, sentinel rejection, drift detection, and read-only audit."""
from __future__ import annotations

import json
import sqlite3

import pytest

from agent.api_value_pricing import PRICING_SNAPSHOT_FILENAME, get_api_value_rates, invalidate_pricing_overlay_cache
from agent.pricing_refresh import (
    PricingRefreshError,
    _open_readonly_state_db,
    detect_bundled_drift,
    format_refresh_report,
    main,
    merge_catalog_rates,
    parse_models_dev_rates,
    parse_openrouter_rates,
    refresh_pricing_snapshot,
    scan_unpriced_usage,
)
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session, seed_usage


def test_openrouter_parser_rejects_sentinels_and_non_standard_variants_and_keeps_tiers():
    payload = {
        "data": [
            # Variable-pricing -1 sentinel must be rejected
            {"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
            # Sentinel request fee must reject the whole entry
            {"id": "openai/bad-req", "pricing": {"prompt": "0.000001", "completion": "0.000002", "request": "-1"}},
            # NaN / Infinity / implausible >$10k per 1M must be rejected
            {"id": "openai/nan-model", "pricing": {"prompt": "NaN", "completion": "0.000002"}},
            {"id": "openai/inf-model", "pricing": {"prompt": "0.000001", "completion": "Infinity"}},
            {"id": "openai/huge-model", "pricing": {"prompt": "1e400", "completion": "0.000002"}},
            {"id": "openai/overcap-model", "pricing": {"prompt": "0.02", "completion": "0.000002"}},
            # Discounted batch / contributor variants must not pollute canonical tables
            {"id": "openai/gpt-7-test:batch", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
            {"id": "meta/muse-spark-2-contributor", "pricing": {"prompt": "0.0000001", "completion": "0.0000002"}},
            # Valid Anthropic model with 5m + 1h cache writes and context tier override
            {
                "id": "anthropic/claude-haiku-6.0",
                "pricing": {
                    "prompt": "0.0000002",
                    "completion": "0.000001",
                    "input_cache_read": "0.00000002",
                    "input_cache_write": "0.00000025",
                    "input_cache_write_1h": "0.0000004",
                    "overrides": [{
                        "min_prompt_tokens": 100000,
                        "prompt": "0.000001",
                        "completion": "0.000005",
                        "input_cache_read": "0.0000001",
                        "input_cache_write": "0.00000125",
                        "input_cache_write_1h": "0.000002",
                    }],
                },
            },
        ]
    }
    parsed = parse_openrouter_rates(payload, pricing_date="2026-12-22")
    assert set(parsed.get("openrouter", {})) == {"anthropic/claude-haiku-6.0"}
    assert "claude-haiku-6-0" in parsed["anthropic"]
    row = parsed["anthropic"]["claude-haiku-6-0"]
    assert (row["input"], row["output"], row["cache_write"], row["cache_write_1h"]) == ("0.2", "1", "0.25", "0.4")
    assert len(row["tiers"]) == 1
    assert row["tiers"][0]["threshold_tokens"] == 100000
    assert row["tiers"][0]["cache_write_1h"] == "2"


def test_merge_prefers_models_dev_first_party_and_enriches_1h_cache_write_from_openrouter():
    md_payload = {
        "anthropic": {
            "models": {
                "claude-opus-6-0": {
                    "cost": {"input": 5, "output": 25, "cache_read": 0.25, "cache_write": 6.25},
                },
            },
        },
        "openai": {
            "models": {
                "gpt-6.4-astra": {
                    "cost": {
                        "input": 8,
                        "output": 40,
                        "cache_read": 0.4,
                        "cache_write": 10,
                        "tiers": [{
                            "tier": {"type": "context", "size": 272000},
                            "input": 16,
                            "output": 60,
                            "cache_read": 0.8,
                            "cache_write": 20,
                        }],
                    },
                },
                "gpt-6.4-astra-healthcare": {
                    "cost": {"input": 8, "output": 40},
                },
            },
        },
    }
    or_payload = {
        "data": [
            {
                "id": "anthropic/claude-opus-6.0",
                "pricing": {
                    "prompt": "0.0000055",  # reseller markup must NOT replace models.dev base
                    "completion": "0.000027",
                    "input_cache_read": "0.00000025",
                    "input_cache_write": "0.00000625",
                    "input_cache_write_1h": "0.00001",
                },
            },
            {
                "id": "x-ai/grok-5.0",
                "pricing": {
                    "prompt": "0.000003",
                    "completion": "0.000009",
                    "input_cache_read": "0.00000075",
                },
            },
        ]
    }
    merged = merge_catalog_rates(
        parse_models_dev_rates(md_payload, pricing_date="2026-12-22"),
        parse_openrouter_rates(or_payload, pricing_date="2026-12-22"),
    )
    opus = merged["anthropic"]["claude-opus-6-0"]
    assert opus["input"] == "5"
    assert opus["source_kind"] == "models_dev"
    assert opus["cache_write_1h"] == "10"  # enriched from OpenRouter
    assert "gpt-6.4-astra-healthcare" not in merged["openai"]
    assert merged["openai"]["gpt-6.4-astra"]["tiers"][0]["threshold_tokens"] == 272000
    assert merged["xai"]["grok-5.0"]["input"] == "3"  # gap-filled from OpenRouter


def test_refresh_preserves_reference_overrides_flags_unpriced_and_exits_2_on_alert(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    invalidate_pricing_overlay_cache()

    # Seed existing human-reviewed reference override to prove refresh preserves it.
    (home / PRICING_SNAPSHOT_FILENAME).write_text(json.dumps({
        "schema_version": 1,
        "pricing_date": "2026-12-15",
        "providers": {},
        "reference_overrides": {
            "openai/gpt-secret-preview": {
                "input": "8",
                "output": "40",
                "cache_read": "0.4",
                "pricing_date": "2026-12-15",
                "source_url": "https://developers.openai.com/api/docs/pricing",
                "source_kind": "reference_sibling",
                "reference_model": "gpt-6.3-astra",
            },
        },
    }), encoding="utf-8")

    with open_persistence(profile_scope(home=home), eager=True) as db:
        seed_session(db, "s1", "desktop")
        # 1. Newly launched model that appears in models.dev
        seed_usage(db, "s1", model="gpt-6.4-astra", billing_provider="openai-codex",
                   input_tokens=500_000, output_tokens=50_000, api_call_count=1, turn_id="t1")
        # 2. Truly unlisted model with no price anywhere -> must trigger alert
        seed_usage(db, "s1", model="mystery-preview-1", billing_provider="openai-codex",
                   input_tokens=200_000, output_tokens=10_000, api_call_count=1, turn_id="t2")
        # 3. Covered by preserved reference_overrides
        seed_usage(db, "s1", model="gpt-secret-preview", billing_provider="openai-codex",
                   input_tokens=100_000, output_tokens=5_000, api_call_count=1, turn_id="t3")

    md_payload = {
        "openai": {
            "models": {
                "gpt-6.4-astra": {"cost": {"input": 8, "output": 40, "cache_read": 0.4, "cache_write": 10}},
                # Deliberate drift vs bundled gpt-6.3-astra ($8 -> $7) to verify drift reporting without overwrite
                "gpt-6.3-astra": {"cost": {"input": 7, "output": 35, "cache_read": 0.35, "cache_write": 8.75}},
                # Implausible rate (> $10,000/M) must be ignored by models.dev parser too
                "gpt-bogus-huge": {"cost": {"input": "1e400", "output": 10}},
            },
        },
    }
    or_payload = {
        "data": [
            {"id": "openai/gpt-6.4-astra", "pricing": {"prompt": "0.000008", "completion": "0.00004"}},
        ]
    }
    report = refresh_pricing_snapshot(
        home=home,
        models_dev_payload=md_payload,
        openrouter_payload=or_payload,
    )
    assert len(report.newly_priced_used_models) == 1
    assert report.newly_priced_used_models[0].model == "gpt-6.4-astra"
    assert len(report.unpriced_used_models) == 1
    assert report.unpriced_used_models[0].model == "mystery-preview-1"
    assert report.unpriced_used_models[0].total_tokens == 210_000
    assert any(d.vendor == "openai" and d.model == "gpt-6.3-astra" for d in report.bundled_drift)
    assert "ALERT" in format_refresh_report(report)

    # Verify reference_overrides survived refresh, bogus huge model was dropped, and bundled gpt-6.3-astra stayed intact
    written = json.loads((home / PRICING_SNAPSHOT_FILENAME).read_text(encoding="utf-8"))
    assert "openai/gpt-secret-preview" in written["reference_overrides"]
    assert "gpt-bogus-huge" not in written["providers"]["openai"]
    assert get_api_value_rates("gpt-6.3-astra", provider="openai-codex")["input_usd_per_million"] == 8.0
    assert get_api_value_rates("gpt-6.4-astra", provider="openai-codex")["input_usd_per_million"] == 8.0

    # CLI exits 2 with --alert-on-unpriced when mystery-preview-1 is still unpriced
    (home / "models_dev_cache.json").write_text(json.dumps(md_payload), encoding="utf-8")
    (home / "cache").mkdir(exist_ok=True)
    (home / "cache" / "openrouter_model_metadata.json").write_text(
        json.dumps({"openai/gpt-6.4-astra": {"pricing": {"prompt": "0.000008", "completion": "0.00004"}}}),
        encoding="utf-8",
    )
    assert main(["--home", str(home), "--local-cache-only", "--alert-on-unpriced"]) == 2

    # Once mystery-preview-1 lands in models.dev, --alert-on-unpriced exits 0 while --alert-on-drift exits 3
    md_payload["openai"]["models"]["mystery-preview-1"] = {"cost": {"input": 2, "output": 10}}
    (home / "models_dev_cache.json").write_text(json.dumps(md_payload), encoding="utf-8")
    assert main(["--home", str(home), "--local-cache-only", "--alert-on-unpriced"]) == 0
    assert main(["--home", str(home), "--local-cache-only", "--alert-on-drift"]) == 3

    # Clearing drift returns exit 0 with --alert-on-drift
    md_payload["openai"]["models"]["gpt-6.3-astra"] = {"cost": {"input": 8, "output": 40, "cache_read": 0.4, "cache_write": 10}}
    (home / "models_dev_cache.json").write_text(json.dumps(md_payload), encoding="utf-8")
    assert main(["--home", str(home), "--local-cache-only", "--alert-on-drift"]) == 0


def test_refresh_refuses_degenerate_catalogs_and_corrupt_existing_snapshots(tmp_path, monkeypatch):
    home = tmp_path / "guard"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    invalidate_pricing_overlay_cache()
    snap = home / PRICING_SNAPSHOT_FILENAME

    # Seed valid prior snapshot with 10 models per source and a human reference_override.
    initial_doc = {
        "schema_version": 1,
        "pricing_date": "2026-12-15",
        "sources": {
            "models_dev": {"model_count": 10},
            "openrouter": {"model_count": 10},
        },
        "providers": {"openai": {"gpt-6.4-astra": {"input": "8", "output": "40"}}},
        "reference_overrides": {"openai/keep-me": {"input": "5", "output": "25"}},
    }
    snap.write_text(json.dumps(initial_doc), encoding="utf-8")
    before_bytes = snap.read_bytes()

    # 1. Empty models.dev or OpenRouter refuses to write and preserves existing snapshot.
    with pytest.raises(PricingRefreshError, match="degenerate"):
        refresh_pricing_snapshot(home=home, models_dev_payload={}, openrouter_payload={"data": []})
    assert snap.read_bytes() == before_bytes

    # 2. >50% count collapse (10 -> 2) refuses to write and preserves existing snapshot.
    small_md = {"openai": {"models": {f"m{i}": {"cost": {"input": 1, "output": 2}} for i in range(2)}}}
    small_or = {"data": [{"id": f"openai/m{i}", "pricing": {"prompt": "0.000001", "completion": "0.000002"}} for i in range(10)]}
    with pytest.raises(PricingRefreshError, match="dropped from 10 to 2"):
        refresh_pricing_snapshot(home=home, models_dev_payload=small_md, openrouter_payload=small_or)
    assert snap.read_bytes() == before_bytes

    # 3. Corrupt existing snapshot aborts rather than silently dropping reference_overrides.
    snap.write_text("{corrupt json", encoding="utf-8")
    corrupt_bytes = snap.read_bytes()
    good_md = {"openai": {"models": {"m0": {"cost": {"input": 1, "output": 2}}}}}
    good_or = {"data": [{"id": "openai/m0", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]}
    with pytest.raises(PricingRefreshError, match="failed to parse"):
        refresh_pricing_snapshot(home=home, models_dev_payload=good_md, openrouter_payload=good_or)
    assert snap.read_bytes() == corrupt_bytes


def test_scan_unpriced_usage_catches_unpriced_token_buckets_and_enforces_allowlist_authorizer(tmp_path, monkeypatch):
    # Path contains '#' to prove Path.as_uri() encoding works cleanly.
    home = tmp_path / "ro#profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    invalidate_pricing_overlay_cache()
    with open_persistence(profile_scope(home=home), eager=True) as db:
        seed_session(db, "s1", "desktop")
        # 1. Completely unknown model
        seed_usage(db, "s1", model="unpriced-ro", billing_provider="openai-codex",
                   input_tokens=1234, api_call_count=1, turn_id="t1")
        # 2. Known model (gemini-4-neon, cache_write=None) with non-zero cache_write_tokens -> MUST flag!
        seed_usage(db, "s1", model="gemini-4-neon", billing_provider="google-ai-ultra",
                   input_tokens=1000, output_tokens=100, cache_write_tokens=500, api_call_count=1, turn_id="t2")
        # 3. Known model with priced buckets only -> must NOT flag
        seed_usage(db, "s1", model="gemini-4-hydrogen", billing_provider="google-ai-ultra",
                   input_tokens=1000, output_tokens=100, cache_read_tokens=500, api_call_count=1, turn_id="t3")
    db_path = home / "state.db"
    before = db_path.read_bytes()
    rows = scan_unpriced_usage(db_path, profile="ro")
    flagged = {r.model: r for r in rows}
    assert set(flagged) == {"unpriced-ro", "gemini-4-neon"}
    assert flagged["unpriced-ro"].total_tokens == 1234
    assert "cache_write" in flagged["gemini-4-neon"].reason.lower()
    assert db_path.read_bytes() == before

    # Allowlist authorizer denies ATTACH, writes, and reading messages.
    conn = _open_readonly_state_db(db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("ATTACH DATABASE ':memory:' AS extra")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("SELECT COUNT(*) FROM messages")
    finally:
        conn.close()

    assert detect_bundled_drift({"openai": {"gpt-6.3-astra": {"input": "8", "output": "40", "cache_read": "0.4", "cache_write": "10"}}}) == []
