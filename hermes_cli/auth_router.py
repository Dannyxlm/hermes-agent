"""``hermes auth router``: read-only quota probes, shared decisions and safe status."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

from agent.account_router.router import load_policy, manual_only_ids, ordered_ids
from agent.account_router.scorer import rank
from agent.account_router.snapshot import decode_meters, merge_meters, read_snapshot, snapshot_path

PROVIDERS = ("anthropic", "openai-codex", "xai-oauth")


def _entries(provider):
    from agent.credential_pool import PooledCredential, _normalize_pool_priorities
    from hermes_cli.auth import read_credential_pool
    entries = [PooledCredential.from_dict(provider, raw) for raw in read_credential_pool(provider)]
    _normalize_pool_priorities(provider, entries)
    return sorted(entries, key=lambda e: e.priority)


def _claude_code_meter_entry(entry):
    """Resolve only the saved reference, without seeding, rotating or persisting a login."""
    from dataclasses import replace

    from agent.anthropic_credentials import read_claude_code_credentials
    from agent.credential_persistence import fingerprint_secret_value
    from agent.credential_pool import anthropic_api_key_only
    from hermes_cli.auth import is_provider_explicitly_configured, is_source_suppressed

    if (not entry.secret_fingerprint or entry.auth_type != "oauth"
            or not is_provider_explicitly_configured("anthropic")
            or is_source_suppressed("anthropic", "claude_code") or anthropic_api_key_only()):
        raise ValueError("Claude Code meter unavailable")
    # The reader honours auth.adopt_external_logins. A different CLI login must
    # never receive this saved row's ID or affect its ranking.
    token = (read_claude_code_credentials() or {}).get("accessToken")
    if not token or fingerprint_secret_value(token) != entry.secret_fingerprint:
        raise ValueError("Claude Code meter reference no longer matches")
    return replace(entry, access_token=token)


def _fetch(entry):
    # Late imports keep status usable without provider-specific dependencies.
    from agent.account_router import meters_anthropic, meters_codex, meters_xai
    fetchers = {"anthropic": meters_anthropic.fetch, "openai-codex": meters_codex.fetch,
                "xai-oauth": meters_xai.fetch}
    if entry.provider not in fetchers:
        raise ValueError("No meter fetcher for this provider")
    if entry.provider == "anthropic" and entry.source == "claude_code":
        entry = _claude_code_meter_entry(entry)
    return fetchers[entry.provider](entry)


def refresh(providers):
    from agent.memory_provider import ctx_bound
    policy = load_policy()
    result = []
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="account-router-refresh") as executor:
        jobs = [(provider, entries, [executor.submit(ctx_bound(_fetch), e) for e in entries])
                for provider in providers for entries in [_entries(provider)]]
        for provider, entries, futures in jobs:
            meters, unknown = [], 0
            for entry, future in zip(entries, futures):
                try:
                    meters.append(future.result())
                except Exception:  # health: allow BLE001 -- transport bodies/bearers must never enter logs; record unknown instead
                    unknown += 1  # Never print a transport exception: it may contain a body/token.
                    # Retain last-known windows and their original age on a failed probe.
            merge_meters(snapshot_path(provider), meters, policy=policy,
                         entry_ids={provider: [e.id for e in entries]},
                         labels={provider: {e.id: e.label for e in entries}})
            result.append({"provider": provider, "updated": len(meters), "unknown": unknown})
    return result


def status(providers):
    policy, now = load_policy(), time.time()
    result = []
    for provider in providers:
        entries = _entries(provider)
        state = read_snapshot(snapshot_path(provider))
        meters = decode_meters(state, provider)
        ids = [e.id for e in entries]
        manual = manual_only_ids(provider, policy, {e.id: e.label for e in entries})
        scopes = ("all", "fable", "opus", "sonnet") if provider == "anthropic" else ("all",)
        pin = state.get("pins", {}).get(provider, {})
        for scope in scopes:
            model = None if scope == "all" else "claude-" + scope + "-router"
            # Scored over every row so a manual-only account's meter still reads.
            scores = {id: (score, reason) for id, score, reason in rank(provider, model, ids, meters, now, policy)}
            order = ordered_ids(provider, model, ids, meters, state, now, policy, manual=manual)
            # Manual-only rows the router skips are listed after the selectable order.
            order += [id for id in ids if id in manual and id not in order]
            rows = [{"entry_id": id, "score": scores[id][0], "reason": scores[id][1],
                     "meter_age_seconds": max(0, now - meters[id].fetched_at) if id in meters else None,
                     "pinned": pin.get("entry_id") == id and pin.get("until", 0) > now,
                     "manual_only": id in manual}
                    for id in order]
            decision = state.get("decisions", {}).get(provider, {}).get(scope, {})
            result.append({"provider": provider, "scope": scope, "order": rows,
                           "decided_at": decision.get("decided_at"),
                           "pin": pin if pin.get("until", 0) > now else None})
    return result


def auth_router_command(args):
    providers = [args.provider] if args.provider else PROVIDERS
    action = args.router_action
    if action == "refresh":
        for row in refresh(providers):
            print(f"{row['provider']}: updated={row['updated']} unknown={row['unknown']}")
    else:
        rows = status(providers)
        if args.json:
            print(json.dumps(rows, allow_nan=False))
            return
        for row in rows:
            print(f"{row['provider']}/{row['scope']}:")
            for entry in row["order"]:
                manual = " manual-only" if entry["manual_only"] else ""
                print(f"  {entry['entry_id']} score={entry['score']} age={entry['meter_age_seconds']}s "
                      f"pin={entry['pinned']}{manual} ({entry['reason']})")
