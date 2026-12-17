"""Read-only CloudGauge projection of account-router snapshots.

The router already meters every pooled subscription; this module turns its
``state/account_router.json`` into display fields (plan, Codex banked resets,
quota windows) and other profiles' read-only pools. A snapshot is advisory: a
missing, symlinked, oversized or malformed file reads as "no data", never as a
route error, and nothing here writes, repairs or locks router state.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard

PROVIDERS = ("anthropic", "openai-codex", "xai-oauth")
PLANS = {"default_claude_max_20x": "Max 20x", "default_claude_max_5x": "Max 5x",
         "default_claude_ai": "Claude", "default_claude_pro": "Pro",
         "pro": "Pro", "plus": "Plus", "prolite": "Pro Lite", "GrokPro": "Grok Pro"}
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_OBSERVATION_AGE = 86400   # older readings describe a window that has likely rolled over
MAX_FUTURE_SKEW = 120         # clock skew tolerated before a stamp is treated as invalid
STALE_AFTER = 1200            # newest reading older than this is shown, but marked stale
PROFILE_SNAPSHOT_MAX_AGE = 86400  # a pool with no reading for a day is abandoned, not an account
MAX_PROFILE_SNAPSHOTS = 32
MAX_ROWS = 160
MAX_POOL_ENTRIES = 64
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_MAX_EPOCH = 253402300799  # 9999-12-31T23:59:59Z, the last stamp datetime can render
_WINDOW_KINDS = ("session", "weekly", "period")
_MODEL_SCOPES = ("fable", "opus", "sonnet")
# Same wording as the direct usage probe, so a row reads alike whichever source filled it.
WINDOW_LABELS = {"session": "Current session", "weekly": "Current week", "period": "Current period",
                 "fable": "Fable week", "opus": "Opus week", "sonnet": "Sonnet week"}
_cache_lock = threading.Lock()
_cache: dict[tuple, dict] = {}


def finite(value) -> TypeGuard[float]:
    return type(value) in (int, float) and math.isfinite(value)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), UTC).isoformat().replace("+00:00", "Z")


def stable_id(provider: str, entry_id: str) -> str:
    """Opaque row key: stable across reloads, never the pool row id itself."""
    return hashlib.sha256(f"{provider}:{entry_id}".encode()).hexdigest()[:24]


def read_snapshot(path: Path, *, now: float, max_age: float | None = None) -> dict | None:
    """A version-1 router snapshot, or None. Never follows a symlinked file."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SNAPSHOT_BYTES:
            return None
        if max_age is not None and now - info.st_mtime > max_age:
            return None
        key = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        with _cache_lock:
            cached = _cache.get(key)
        if cached is not None:
            return cached
        chunks, size = [], 0
        while size <= MAX_SNAPSHOT_BYTES and (chunk := os.read(fd, MAX_SNAPSHOT_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        return None
    with _cache_lock:
        if len(_cache) >= 64:
            _cache.clear()
        _cache[key] = data
    return data


def _mapping(parent, key) -> dict:
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, dict) else {}


def meter_for(state: dict | None, provider: str, entry_id: str) -> dict:
    return _mapping(_mapping(state, "meters").get(provider), entry_id)


def plan_label(meter: dict) -> str | None:
    plan = meter.get("plan")
    return PLANS.get(plan) if isinstance(plan, str) else None


def _observed_age(stamp: float, now: float) -> float | None:
    age = now - stamp
    return age if -MAX_FUTURE_SKEW <= age <= MAX_OBSERVATION_AGE else None


def banked_resets(provider: str, meter: dict, now: float) -> dict | None:
    """Codex reset credits exactly as metered; absent or old readings are unknown, never inferred."""
    if provider != "openai-codex":
        return None
    extras = _mapping(meter, "extras")
    count, seen = extras.get("banked_resets"), extras.get("usage_fetched_at")
    if type(count) is not int or not 0 <= count <= 9999 or not finite(seen):
        return None
    age = _observed_age(seen, now)
    if age is None:
        return None
    return {"count": count, "observed_at": iso(seen), "stale": age > STALE_AFTER}


def _window(raw, stamps: dict, now: float) -> tuple[float, dict] | None:
    if not isinstance(raw, dict):
        return None
    kind, scope = raw.get("kind"), raw.get("model_scope")
    if kind not in _WINDOW_KINDS or (scope is not None and (scope not in _MODEL_SCOPES or kind != "weekly")):
        return None
    stamp = stamps.get(kind + "/" + (scope or "all"))
    used, reset = raw.get("used_pct"), raw.get("resets_at")
    if not finite(used) or not 0 <= used <= 100 or not finite(stamp) or _observed_age(stamp, now) is None:
        return None
    if reset is not None and (not finite(reset) or not 0 <= reset <= _MAX_EPOCH):
        return None
    if reset is not None and reset <= now:
        return None  # the window rolled over: its old percentage is known to be wrong
    name = scope or kind
    return stamp, {"kind": name, "label": WINDOW_LABELS[name], "used_percent": float(used),
                   "remaining_percent": 100.0 - used,
                   "reset_at": iso(reset) if reset is not None else None,
                   "observed_at": iso(stamp), "detail": None}


def router_usage(meter: dict, now: float) -> tuple[dict, float] | None:
    """``(usage, newest_observation)`` from metered windows, each judged on its own stamp."""
    raw_windows = meter.get("windows")
    if not isinstance(raw_windows, list):
        return None
    stamps = _mapping(meter, "extras").get("window_fetched_at")
    stamps = stamps if isinstance(stamps, dict) else {}
    found: dict[str, tuple[float, dict]] = {}
    for raw in raw_windows[:32]:
        window = _window(raw, stamps, now)
        if window is not None:
            found.setdefault(window[1]["kind"], window)
    if not found:
        return None
    newest = max(stamp for stamp, _ in found.values())
    usage = {"status": "available", "fetched_at": iso(newest), "stale": now - newest > STALE_AFTER,
             "refreshing": False, "message": None,
             "windows": [found[kind][1] for kind in WINDOW_LABELS if kind in found]}
    return usage, newest


def metered_recently(meter: dict, now: float) -> bool:
    """The router has a valid reading for this row in the last 24h, even if its windows rolled over."""
    stamps = _mapping(meter, "extras").get("window_fetched_at")
    return isinstance(stamps, dict) and any(
        finite(stamp) and _observed_age(stamp, now) is not None for stamp in list(stamps.values())[:32])


def _entry_ids(state: dict, provider: str) -> list[str]:
    ids = _mapping(state, "entries").get(provider)
    if (not isinstance(ids, list) or len(ids) > MAX_POOL_ENTRIES
            or any(not isinstance(i, str) or not 0 < len(i) <= 200 for i in ids) or len(set(ids)) != len(ids)):
        return []
    return ids


def profile_snapshots(root: Path, now: float) -> list[tuple[str, dict]]:
    """Router snapshots of other profiles that keep their own pool, by profile name."""
    profiles = root / "profiles"
    try:
        names = sorted(name for name in os.listdir(profiles) if PROFILE_NAME.fullmatch(name) and name != "default")
    except OSError:
        return []
    found = []
    for name in names:
        if len(found) >= MAX_PROFILE_SNAPSHOTS:
            break
        try:
            if any(not stat.S_ISDIR(os.lstat(path).st_mode) for path in (profiles / name, profiles / name / "state")):
                continue
        except OSError:
            continue
        state = read_snapshot(profiles / name / "state" / "account_router.json",
                              now=now, max_age=PROFILE_SNAPSHOT_MAX_AGE)
        if state is not None:
            found.append((name, state))
    return found


def _unreported(ready: bool) -> dict:
    message = ("Quota windows reset since the last reading." if ready
               else "This profile's router has not reported usage.")
    return {"status": "unknown", "fetched_at": None, "stale": False, "refreshing": False,
            "windows": [], "message": message}


def profile_pools(root: Path, seen: set[tuple[str, str]], budget: int, now: float, label_for, display_names) -> list[dict]:
    """Read-only pools other profiles own. ``seen`` holds root ``(provider, entry_id)`` keys and
    grows as rows are admitted; ``budget`` is how many more rows the response may carry."""
    pools = []
    for name, state in profile_snapshots(root, now):
        reason = f"Managed by the {name} profile."
        labels = _mapping(state, "labels")
        for provider in PROVIDERS:
            accounts = []
            for index, entry_id in enumerate(_entry_ids(state, provider)):
                if budget <= 0 or (provider, entry_id) in seen:
                    continue
                seen.add((provider, entry_id))
                budget -= 1
                meter = meter_for(state, provider, entry_id)
                metered = router_usage(meter, now)
                ready = metered_recently(meter, now)
                accounts.append({
                    "id": stable_id(provider, entry_id),
                    "label": label_for(_mapping(labels, provider).get(entry_id), index + 1),
                    "priority": index, "is_primary": index == 0,
                    # The router only meters rows whose saved login answered; nothing else is known.
                    "status": "ready" if ready else "unknown", "retry_after": None,
                    "can_set_primary": False, "read_only_reason": reason, "manual_only": False,
                    "plan": plan_label(meter), "banked_resets": banked_resets(provider, meter, now),
                    "usage": metered[0] if metered else _unreported(ready),
                })
            if accounts:
                pools.append({"profile_id": name, "id": provider, "display_name": display_names[provider],
                              "scope": "other_profile", "scope_label": f"{name} profile",
                              "can_set_primary": False, "read_only_reason": reason, "accounts": accounts})
    return pools


def disambiguate(rows: list[tuple[str, str, dict]]) -> None:
    """Identical labels on distinct rows of one provider get `` · 1``, `` · 2`` in a stable order.

    ``rows`` are ``(provider, stable_id, account)``; accounts are relabelled in place. Rows are
    separate grants, so the allowances are never summed and their IDs never shown."""
    groups: dict[tuple[str, str], list[tuple[str, dict]]] = {}
    for provider, key, account in rows:
        groups.setdefault((provider, account["label"].casefold()), []).append((key, account))
    for group in groups.values():
        if len({key for key, _ in group}) > 1:
            for ordinal, (_, account) in enumerate(sorted(group, key=lambda item: item[0]), 1):
                account["label"] = account["label"][:26] + f" · {ordinal}"
