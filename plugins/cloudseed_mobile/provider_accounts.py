"""Provider-wide account preferences and read-only, identity-bound usage.

Never load_pool() on inventory/usage: that entry point seeds, heals and refreshes
credentials. Writes use native ordering under its canonical cross-process lock.
CloudGauge fields (plan, banked resets, router-metered windows, other profiles' pools,
Antigravity, API spend) are read-only projections; metadata reads never touch the network.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone, UTC
from pathlib import Path
from types import SimpleNamespace

from plugins.cloudseed_mobile import antigravity_usage, api_spend, router_meters

PROVIDERS = {"anthropic": "Anthropic", "openai-codex": "Codex", "xai-oauth": "Grok"}
_API_CREDIT_FAMILIES = {"https://api.openai.com/v1": "openai", "https://api.anthropic.com": "anthropic"}
CLOUDGAUGE_VERSION = 1
ANTIGRAVITY = "antigravity"
# Direct-probe window labels (native account_usage wording) -> CloudGauge window kind.
_PROBE_KINDS = {"Current session": "session", "Session": "session", "Current week": "weekly", "Weekly": "weekly",
                "Current period": "period", "Fable week": "fable", "Opus week": "opus", "Sonnet week": "sonnet"}
_USAGE_TTL = 60
_USAGE_STALE_TTL = 900
_USAGE_RETRY = 15
_USAGE_CAPACITY = 128
_USAGE_WORKERS = 4
_usage_lock = threading.RLock()
_usage_cache = {}
_usage_jobs = {}
_usage_epochs = {}
_usage_executor = ThreadPoolExecutor(max_workers=_USAGE_WORKERS, thread_name_prefix="account-usage")


class AccountControlError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _read_store(path):
    # The native loader repairs malformed JSON. Inventory must never repair it.
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise AccountControlError("Account inventory is temporarily unavailable.", 503) from None
    if not isinstance(data, dict):
        raise AccountControlError("Account inventory is temporarily unavailable.", 503)
    return data


@contextmanager
def _scope():
    from hermes_constants import get_hermes_home
    from hermes_cli import auth
    from plugins.cloudseed_mobile.scope import profile_id
    home = get_hermes_home().resolve()
    if auth._auth_file_path().resolve().parent != home:
        raise AccountControlError("Account profile could not be verified.", 403)
    yield profile_id(), home, auth


def _rows(store, provider):
    pools = store.get("credential_pool") or {}
    if not isinstance(pools, dict):
        raise AccountControlError("Account inventory needs repair before it can be changed.", 503)
    return pools.get(provider) or []


def _pool_state(provider, profile_id, home, auth):
    from agent.credential_pool import PooledCredential, _normalize_pool_priorities, get_pool_strategy
    own_path = home / "auth.json"
    owner = own_path
    store = _read_store(owner)
    rows = _rows(store, provider)
    if not rows:
        root = auth._global_auth_file_path()
        if root is not None:
            root_store = _read_store(root)
            root_rows = _rows(root_store, provider)
            if root_rows:
                owner, store, rows = root, root_store, root_rows
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("id"), str)
        or not row["id"] or len(row["id"]) > 200
        or not isinstance(row.get("priority", 0), int)
        for row in rows
    ) or len({row["id"] for row in rows}) != len(rows):
        raise AccountControlError("Account inventory needs repair before it can be changed.", 503)
    try:
        entries = [PooledCredential.from_dict(provider, row) for row in rows]
        _normalize_pool_priorities(provider, entries)
    except (TypeError, ValueError, AttributeError):
        raise AccountControlError("Account inventory needs repair before it can be changed.", 503) from None
    entries.sort(key=lambda entry: entry.priority)
    strategy = get_pool_strategy(provider)
    borrowed = owner.resolve() != own_path.resolve()
    reason = None
    if borrowed:
        reason = "These accounts are shared from the root profile. Open the root profile to change their order."
    elif strategy not in {"fill_first", "smart"}:
        reason = "This provider does not use fill first. Change its strategy in Hermes before choosing a primary account."
    elif not entries:
        reason = "No saved accounts. Add an account in Hermes first."
    revision = _digest({
        "profile": profile_id, "owner": str(owner.resolve()), "provider": provider,
        "generation": auth.read_pool_order_generation(provider, store), "strategy": strategy,
        "entries": [[e.id, e.priority, e.source] for e in entries],
    })
    return entries, rows, store, owner, strategy, reason, revision


def _can_move(provider, entries, account_id):
    from agent.credential_pool import _normalize_pool_priorities
    ordered = sorted(entries, key=lambda e: e.id != account_id)
    ordered = [replace(e, priority=i) for i, e in enumerate(ordered)]
    _normalize_pool_priorities(provider, ordered)
    return bool(ordered) and min(ordered, key=lambda e: e.priority).id == account_id


def _usage_key(home, provider, entry):
    # Tokens never leave the server. Include their digest so refresh/re-login
    # cannot reuse usage cached for a superseded credential with the same ID.
    return str(home), provider, entry.id, _digest([entry.access_token, entry.base_url])


def _cached_usage(home, provider, entry):
    key = _usage_key(home, provider, entry)
    with _usage_lock:
        cached = _usage_cache.get(key)
        job = _usage_jobs.get(key)
        loading = bool(job and job[0] == _usage_epochs.get(key[:2], 0))
        if cached:
            result = copy.deepcopy(cached[1])
            result["stale"] = bool(result.get("stale")) or time.monotonic() - cached[0] > _USAGE_TTL
            if loading:
                result["refreshing"] = True
            return result
    return {"status": "loading" if loading else "unknown", "fetched_at": None,
            "stale": False, "refreshing": loading, "windows": [],
            "message": "Usage has not been loaded."}


def _active_pin(provider, strategy, entries):
    """The router's live "Use now" override for this pool, read through the router's own snapshot
    reader at the path it reads (``snapshot_path``: a borrowed pool reads the root's state), or None.
    Advisory: unreadable router state is "no pin", never an error on the inventory route."""
    if strategy != "smart" or not entries:
        return None
    try:
        from agent.account_router.snapshot import read_snapshot, snapshot_path
        pin = read_snapshot(snapshot_path(provider)).get("pins", {}).get(provider) or {}
        entry_id, until = pin.get("entry_id"), pin.get("until")
        if (not isinstance(entry_id, str) or entry_id not in {e.id for e in entries}
                or isinstance(until, bool) or not isinstance(until, (int, float)) or until <= time.time()):
            return None
        # Whole seconds, as in the contract's example: plain ISO-8601 parsers on the phone read it.
        return {"account_id": entry_id,
                "until": datetime.fromtimestamp(int(until), UTC).isoformat().replace("+00:00", "Z")}
    except Exception:  # health: allow BLE001 -- advisory field: unreadable router state is "no pin", never a 5xx
        return None


def _manual_only(provider, strategy, entries):
    """Rows ``account_router.manual_only`` keeps out of automatic selection (``smart`` pools only).
    Advisory, like ``pin``: an unreadable policy is "none", never an error. "Use now" still works."""
    if strategy != "smart" or not entries:
        return frozenset()
    try:
        from agent.account_router.router import load_policy, manual_only_ids
        return manual_only_ids(provider, load_policy(), {e.id: e.label for e in entries})
    except Exception:  # health: allow BLE001 -- advisory field on the inventory route, never a 5xx
        return frozenset()


def _epoch(stamp):
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return float("-inf")


def _with_router_usage(cached, meter, now):
    """The live probe when it is the fresher reading, else the router's metered windows."""
    metered = router_meters.router_usage(meter, now)
    if metered is None:
        return cached
    usage, newest = metered
    if cached["status"] == "available" and _epoch(cached["fetched_at"]) >= newest:
        return cached
    usage["refreshing"] = cached["refreshing"]
    return usage


def _section(provider, profile_id, home, auth, now=None):
    from plugins.cloudseed_mobile.account_render import _entry_is_pool_exhausted, _entry_pool_retry_after, _safe_entry_label
    entries, _rows, _store, owner, strategy, reason, revision = _pool_state(provider, profile_id, home, auth)
    shared = owner.resolve() != (home / "auth.json").resolve() or auth._global_auth_file_path() is None
    manual = _manual_only(provider, strategy, entries)
    now = time.time() if now is None else now
    # The owning home's router meters these rows (a borrowed pool is metered by the root's).
    router = router_meters.read_snapshot(owner.parent.resolve() / "state" / "account_router.json", now=now)
    accounts = []
    for i, entry in enumerate(entries):
        status = "dead" if entry.last_status == "dead" else "cooldown" if _entry_is_pool_exhausted(entry) else "ready"
        label = _safe_entry_label(entry, i + 1)
        can_move = reason is None and status != "dead" and _can_move(provider, entries, entry.id)
        unavailable = reason
        if unavailable is None and status == "dead":
            unavailable = "Sign in to this account again before making it primary."
        if unavailable is None and not can_move:
            unavailable = "Hermes fixes this account's position behind manually added accounts."
        meter = router_meters.meter_for(router, provider, entry.id)
        accounts.append({"id": entry.id, "label": label, "priority": i,
                         "is_primary": i == 0, "status": status,
                         "retry_after": _entry_pool_retry_after(entry),
                         "can_set_primary": can_move, "read_only_reason": unavailable,
                         "manual_only": entry.id in manual,
                         "plan": router_meters.plan_label(meter),
                         "banked_resets": router_meters.banked_resets(provider, meter, now),
                         "usage": _with_router_usage(_cached_usage(owner.parent.resolve(), provider, entry), meter, now)})
    return {"id": provider, "display_name": PROVIDERS[provider], "strategy": strategy,
            "revision": revision, "scope": "shared_root" if shared else "profile",
            "scope_label": "Shared Ava accounts" if shared else "This Hermes profile",
            "can_set_primary": reason is None, "read_only_reason": reason,
            "primary_id": entries[0].id if entries else None, "pin": _active_pin(provider, strategy, entries),
            "accounts": accounts}


def _owner_config(profile_id):
    """The root profile's config, raw: opt-in CloudGauge settings are owner metadata, and the raw
    view never resolves key_env or ${...} references (a label must never expand a secret)."""
    if profile_id != "default":
        return {}
    from hermes_cli.config import read_user_config_raw
    try:
        cfg = read_user_config_raw()
    except Exception:  # health: allow BLE001 -- optional config inventory must not fail subscription reads or expose parse errors
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _mobile_settings(cfg):
    mobile = cfg.get("cloudseed_mobile")
    return mobile if isinstance(mobile, dict) else {}


def _api_credit_accounts(profile_id, cfg=None):
    # Unlike subscription accounts, these are opt-in root config metadata only.
    if profile_id != "default":
        return []
    from plugins.cloudseed_mobile.account_render import _valid_display_label

    cfg = _owner_config(profile_id) if cfg is None else cfg
    mobile = cfg.get("cloudseed_mobile")
    providers = cfg.get("providers")
    selections = mobile.get("api_credit_providers") if isinstance(mobile, dict) else None
    if not isinstance(selections, dict) or not isinstance(providers, dict):
        return []

    accounts = []
    for provider_id, label in selections.items():
        if (not isinstance(provider_id, str) or provider_id in PROVIDERS
                or not re.fullmatch(r"(?!sk-)[a-z][a-z0-9-]{0,39}", provider_id)
                or not _valid_display_label(label)):
            continue
        provider = providers.get(provider_id)
        family = _api_credit_family(provider) if isinstance(provider, dict) else None
        if family:
            accounts.append({"id": provider_id, "label": label.strip(), "family": family})
    return accounts


def _api_credit_family(provider):
    from hermes_cli.config import is_provider_enabled

    # Same URL precedence as the named provider resolver. A config reference is
    # not a credential, and this check makes no claim that its key is valid.
    url = provider.get("api") or provider.get("url") or provider.get("base_url")
    family = _API_CREDIT_FAMILIES.get(url.strip().rstrip("/")) if isinstance(url, str) else None
    if not family or not is_provider_enabled(provider) or provider.get("key_cmd"):
        return None
    key_env = provider.get("key_env") or provider.get("api_key_env")
    key_ref = provider.get("api_key", "")
    env_ref = isinstance(key_env, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env.strip())
    value_ref = isinstance(key_ref, str) and re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", key_ref.strip())
    return family if value_ref or (env_ref and not key_ref) else None


def _profile_pools(profile_id, home, sections, now):
    from plugins.cloudseed_mobile.account_render import display_label
    if profile_id != "default":
        return []
    seen = {(section["id"], account["id"]) for section in sections for account in section["accounts"]}
    return router_meters.profile_pools(home, seen, router_meters.MAX_ROWS - len(seen), now, display_label, PROVIDERS)


def _antigravity_enabled(profile_id, cfg):
    return profile_id == "default" and _mobile_settings(cfg).get("antigravity_usage") is True


def _inventory(profile_id, home, auth, cfg):
    """Fields shared by the metadata and usage routes: subscription sections, other profiles'
    pools and Antigravity, with identical labels made distinguishable across all of them."""
    now = time.time()
    sections = [_section(p, profile_id, home, auth, now) for p in PROVIDERS]
    pools = _profile_pools(profile_id, home, sections, now)
    router_meters.disambiguate(
        [(s["id"], router_meters.stable_id(s["id"], a["id"]), a) for s in sections for a in s["accounts"]]
        + [(p["id"], a["id"], a) for p in pools for a in p["accounts"]])
    return {"ok": True, "profile_id": profile_id, "generated_at": _now(), "cloudgauge_version": CLOUDGAUGE_VERSION,
            "providers": sections, "profile_pools": pools,
            "antigravity": antigravity_usage.view(home, _antigravity_enabled(profile_id, cfg))}


def _api_spend_scope(profile_id, cfg):
    """``(orgs, api_credit_accounts, cache key)`` when spend applies to this profile, else None."""
    if profile_id != "default":
        return None
    orgs = api_spend.parse_orgs(_mobile_settings(cfg).get("api_spend_orgs"))
    credit = _api_credit_accounts(profile_id, cfg)
    return (orgs, credit, api_spend.config_key(orgs, credit)) if orgs or credit else None


def get_accounts():
    with _scope() as (profile_id, home, auth):
        cfg = _owner_config(profile_id)
        result = _inventory(profile_id, home, auth, cfg)
        spend = _api_spend_scope(profile_id, cfg)
        # Metadata only shows a warm report; the api-spend route is the one that fetches.
        return {**result, "api_credit_accounts": _api_credit_accounts(profile_id, cfg),
                "api_spend": api_spend.cached(home, spend[2], time.time()) if spend else None}


def get_api_spend(*, refresh=False):
    from plugins.cloudseed_mobile import scope
    with _scope() as (profile_id, home, _auth):
        cfg = _owner_config(profile_id)
        spend = _api_spend_scope(profile_id, cfg)
        report = None
        if spend:
            orgs, credit, key = spend

            def job(now):
                # Secrets resolve here, on the request thread inside the profile's secret scope.
                host = scope.host_home()
                plans, op = api_spend.credentials(orgs, cfg, host)
                return lambda: api_spend.collect(plans, op, host, credit, home / "state.db", now)
            report = api_spend.refresh(home, key, job, force=refresh)
        return {"ok": True, "profile_id": profile_id, "generated_at": _now(),
                "cloudgauge_version": CLOUDGAUGE_VERSION, "api_spend": report}


def _valid_provider(provider):
    if provider not in PROVIDERS:
        raise AccountControlError("Unsupported account provider.")
    return provider


def set_primary(body):
    if not isinstance(body, dict) or set(body) != {"provider", "account_id", "profile_id", "revision"}:
        raise AccountControlError("provider, account_id, profile_id and revision are required.")
    if any(not isinstance(v, str) or not v or len(v) > 256 for v in body.values()):
        raise AccountControlError("Invalid account preference request.")
    provider = _valid_provider(body["provider"])
    from agent.credential_pool import CredentialPool
    with _scope() as (profile_id, home, auth):
        if profile_id != body["profile_id"]:
            raise AccountControlError("Profile changed. Reload Accounts & Usage and try again.", 409)
        # Same canonical lock used by native writers, reentrant when move_entry persists.
        with auth._auth_store_lock(target_path=home / "auth.json"):
            entries, rows, store, _owner, _strategy, reason, revision = _pool_state(provider, profile_id, home, auth)
            if reason:
                raise AccountControlError(reason, 403)
            if revision != body["revision"]:
                raise AccountControlError("Account order changed. Reload Accounts & Usage and try again.", 409)
            selected = next((e for e in entries if e.id == body["account_id"]), None)
            if selected is None:
                raise AccountControlError("Account no longer exists. Reload Accounts & Usage.", 409)
            if selected.last_status == "dead" or not _can_move(provider, entries, selected.id):
                raise AccountControlError("This account cannot become the primary account.", 409)
            changed = entries[0].id != selected.id
            if changed:
                pool = CredentialPool(provider, entries)
                pool._persisted_token_pairs = auth._token_pairs_by_id(rows)
                pool._order_generation = auth.read_pool_order_generation(provider, store)
                pool.move_entry(selected.id, 0)
                after = _pool_state(provider, profile_id, home, auth)[0]
                if not after or after[0].id != selected.id:
                    raise AccountControlError("Hermes could not confirm the saved account order.", 409)
            from agent.account_router.snapshot import pin_best_effort
            pin_best_effort(provider, selected.id, strategy=_strategy, path=home / "state" / "account_router.json")
        if changed:
            _invalidate_usage(home, provider)
            # Native CredentialPool.move_entry persists the order generation.
            # Native pool readers reconcile that generation; no WebUI cache exists here.
        return get_accounts()


def _invalidate_usage(home, provider):
    identity = (str(home), provider)
    with _usage_lock:
        _usage_epochs[identity] = _usage_epochs.get(identity, 0) + 1
        # Reordering does not change the account identity or its quota. Keep
        # known windows; only older in-flight completions are fenced out.


def _grok_billing_headers(token):
    from plugins.cloudseed_mobile.account_render import _decode_jwt_claims_unverified

    # This is a routing hint from THIS saved bearer, not local authentication.
    # The billing service authenticates it. Pool row IDs are not Grok user IDs.
    subject = _decode_jwt_claims_unverified(token).get("sub")
    if (not isinstance(subject, str) or not 0 < len(subject) <= 1024
            or any(not 33 <= ord(char) <= 126 for char in subject)):
        raise ValueError("No usable saved Grok identity")
    # Match grok-build's billing.rs / xai-grok-http contract at 2bdd1d6a6369.
    # 1.0.45 is that client's compatibility version; this server probe is headless.
    return {"Authorization": f"Bearer {token}", "X-XAI-Token-Auth": "xai-grok-cli",
            "x-userid": subject, "x-grok-client-version": "1.0.45",
            "x-grok-client-mode": "headless",
            "Accept": "application/json", "Content-Type": "application/json"}


def _probe_usage(provider, entry):
    """Use Hermes's usage HTTP/parsing primitives with THIS row's credential.

    No load_pool, resolver, refresh, fallback, quota reset or inference request.
    Expired credentials stay unknown until normal Hermes OAuth maintenance.
    """
    from agent import account_usage as usage
    from plugins.cloudseed_mobile.account_render import _decode_jwt_claims_unverified, _serialize_account_usage_snapshot
    token = entry.access_token
    if not token:
        raise ValueError("No usable saved token")
    if provider == "anthropic":
        if not usage._is_oauth_token(token):
            return {"status": "unavailable", "fetched_at": _now(), "stale": False,
                    "refreshing": False, "windows": [],
                    "message": "Usage is available only for Anthropic subscription accounts."}
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
                   "Content-Type": "application/json", "anthropic-beta": "oauth-2025-04-20",
                   "User-Agent": "claude-code/2.1.0"}
        payload = usage._get_json("https://api.anthropic.com/api/oauth/usage", headers, timeout=5.0)
        windows = usage._usage_windows(payload, (("five_hour", "Current session"), ("seven_day", "Current week"),
                    ("seven_day_opus", "Opus week"), ("seven_day_sonnet", "Sonnet week")),
                    "utilization", "resets_at", fraction=False)
    elif provider == "xai-oauth":
        if entry.base_url and entry.base_url.rstrip("/") != "https://api.x.ai/v1":
            raise ValueError("Unsupported usage route")
        headers = _grok_billing_headers(token)
        payload = usage._get_json("https://cli-chat-proxy.grok.com/v1/billing?format=credits", headers, timeout=5.0)
        config = payload.get("config") or {}
        period = config.get("currentPeriod") or {}
        # xAI serializes like proto3 JSON and drops zero-valued fields, so a
        # healthy reply (a current period with an end) without the key means
        # 0% used; Grok CLI's own /usage shows 0% for this shape. Without a
        # period, or with an invalid value, the percentage stays unknown. The
        # range check also rejects NaN and infinities before serialization.
        used = config.get("creditUsagePercent", 0 if period.get("end") else None)
        if not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= used <= 100:
            used = None
        windows = [usage.AccountUsageWindow(
            label="Current week" if period.get("type") == "USAGE_PERIOD_TYPE_WEEKLY" else "Current period",
            used_percent=used, reset_at=usage._parse_dt(period.get("end")),
        )]
    else:
        # Only the official usage host receives subscription tokens. A proxy
        # credential is not an OAuth subscription and must never be forwarded.
        if entry.base_url and entry.base_url.rstrip("/") not in {
            "https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/codex"}:
            raise ValueError("Unsupported usage route")
        claims = _decode_jwt_claims_unverified(token).get("https://api.openai.com/auth") or {}
        account_id = claims.get("chatgpt_account_id") if isinstance(claims, dict) else None
        payload = usage._get_json(usage._codex_backend_urls("https://chatgpt.com/backend-api/codex")[0],
                                  usage._codex_headers(token, account_id), timeout=5.0)
        rate_limit = payload.get("rate_limit") or {}
        windows = usage._usage_windows(rate_limit, usage._codex_window_labels(rate_limit), "used_percent", "reset_at")
    snapshot = SimpleNamespace(provider=provider, windows=windows, fetched_at=datetime.now(UTC))
    rendered = _serialize_account_usage_snapshot(snapshot)["windows"]
    observed = router_meters.iso(snapshot.fetched_at.timestamp())
    for window in rendered:
        if not isinstance(window["used_percent"], (int, float)) or not math.isfinite(window["used_percent"]):
            window["used_percent"] = window["remaining_percent"] = None
        window.update(kind=_PROBE_KINDS.get(window["label"]), observed_at=observed)
    return {"status": "available" if rendered else "unavailable",
            "fetched_at": snapshot.fetched_at.isoformat().replace("+00:00", "Z"),
            "stale": False, "refreshing": False, "windows": rendered,
            "message": None if rendered else "The provider did not return usage limits for this account."}


def _finish_probe(key, epoch, future):
    try:
        result = future.result()
    except Exception:
        # Provider exceptions can contain tokens or response bodies. Never echo them.
        result = {"status": "unavailable", "fetched_at": _now(), "stale": False,
                  "refreshing": False, "windows": [], "message": "Usage is temporarily unavailable. Try again shortly."}
    with _usage_lock:
        job = _usage_jobs.get(key)
        if job is None or job[1] is not future:
            return
        _usage_jobs.pop(key, None)
        if _usage_epochs.get(key[:2], 0) != epoch:
            return
        previous = _usage_cache.get(key)
        if result["status"] == "unavailable" and previous and previous[1]["status"] == "available":
            result = copy.deepcopy(previous[1])
            result["stale"] = True
            result["message"] = "Showing saved usage. Refresh is temporarily unavailable."
            _usage_cache[key] = (previous[0], result, time.monotonic())
        else:
            _usage_cache[key] = (time.monotonic(), result, time.monotonic())
        while len(_usage_cache) > _USAGE_CAPACITY:
            _usage_cache.pop(min(_usage_cache, key=lambda k: _usage_cache[k][0]))


def get_account_usage(provider, *, refresh=False, recheck=False):
    if provider == ANTIGRAVITY:
        with _scope() as (profile_id, home, auth):
            cfg = _owner_config(profile_id)
            antigravity_usage.refresh(home, _antigravity_enabled(profile_id, cfg), force=refresh, recheck=recheck)
            return _inventory(profile_id, home, auth, cfg)
    provider = _valid_provider(provider)
    with _scope() as (profile_id, home, auth):
        entries, _, _, owner, _, _, _ = _pool_state(provider, profile_id, home, auth)
        owner_home = owner.parent.resolve()
        jobs = []
        non_blocking_swr = not refresh
        now_mono = time.monotonic()
        with _usage_lock:
            for entry in entries:
                key = _usage_key(owner_home, provider, entry)
                cached = _usage_cache.get(key)
                age = now_mono - cached[2] if cached else float("inf")
                if age < (_USAGE_RETRY if refresh else _USAGE_TTL):
                    continue
                if not cached or (now_mono - cached[0]) >= _USAGE_STALE_TTL:
                    non_blocking_swr = False
                if key in _usage_jobs:
                    epoch, future = _usage_jobs[key]
                    jobs.append((key, epoch, future))
                elif len(_usage_jobs) < _USAGE_CAPACITY:
                    epoch = _usage_epochs.get(key[:2], 0)
                    future = _usage_executor.submit(_probe_usage, provider, entry)
                    _usage_jobs[key] = (epoch, future)
                    future.add_done_callback(lambda f, k=key, e=epoch: _finish_probe(k, e, f))
                    jobs.append((key, epoch, future))
        # Non-blocking SWR: when refresh=False and every account needing refresh already has a
        # cached snapshot within _USAGE_STALE_TTL (15 min), trigger the background probe and
        # return immediately with stale=True, refreshing=True instead of blocking up to 20s.
        if jobs and not non_blocking_swr:
            wait([future for _, _, future in jobs], timeout=20.0)
            # Future completion precedes callback execution. Publish completed
            # snapshots here as well; identity guard makes the callback a no-op
            # if this request wins, so a settled probe never remains "loading".
            for key, epoch, future in jobs:
                if future.done():
                    _finish_probe(key, epoch, future)
        # Metadata fields minus the API-credit inventory and spend, which have their own route.
        return _inventory(profile_id, home, auth, _owner_config(profile_id))
