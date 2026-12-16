"""Read-only selection; durable hysteresis is decided by snapshot writers."""
from __future__ import annotations

import logging
import re
import time

from .scorer import DEFAULT_POLICY, rank, scope_key

logger = logging.getLogger(__name__)


def load_policy():
    # Unlike model config, routing policy intentionally hot-reloads in frozen sessions.
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        policy = load_config_readonly().get("account_router", DEFAULT_POLICY)
    except (Exception, ConfigBackendUnavailable):
        logger.debug("Account router policy unavailable", exc_info=True)
        policy = DEFAULT_POLICY
    if not isinstance(policy, dict):
        policy = DEFAULT_POLICY
    try:
        root = _root_manual_only()
    except (Exception, ConfigBackendUnavailable):
        logger.debug("Root account reservations unavailable", exc_info=True)
        root = {}
    if root:
        own = policy.get("manual_only") if isinstance(policy.get("manual_only"), dict) else {}
        policy = {**policy, "manual_only": {provider: _names(own.get(provider)) + _names(root.get(provider))
                                            for provider in {*own, *root}}}
    return policy


def _names(value):
    return [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []


def _root_manual_only():
    """In profile mode, the root owner's ``account_router.manual_only`` also binds this profile:
    a profile without rows of its own borrows the root's accounts (and its pins)."""
    from hermes_cli.auth import _global_auth_file_path
    from hermes_cli.config_backend import read_config_doc_readonly
    root_auth = _global_auth_file_path()
    if root_auth is None:
        return {}
    doc = read_config_doc_readonly(root_auth.parent / "config.yaml")
    router = doc.get("account_router") if isinstance(doc, dict) else None
    manual = router.get("manual_only") if isinstance(router, dict) else None
    return manual if isinstance(manual, dict) else {}


def manual_only_ids(provider, policy, labels):
    """Pool rows the owner reserved for an explicit "Use now" pin (``account_router.manual_only``).

    ``labels`` maps row id -> label. A name matches a row's label or its exact id, case-insensitively.
    Labels are the durable handle: a re-login adds a new row id under the same label.
    """
    raw = policy.get("manual_only") if isinstance(policy, dict) else None
    names = raw.get(provider) if isinstance(raw, dict) else None
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, (list, tuple)):
        return frozenset()
    wanted = {name.strip().casefold() for name in names if isinstance(name, str) and name.strip()}
    return frozenset(id for id, label in labels.items()
                     if str(id).casefold() in wanted
                     or (isinstance(label, str) and label.strip().casefold() in wanted))


def _active_pin(state, provider, now):
    pin = state.get("pins", {}).get(provider, {})
    return pin.get("entry_id") if pin.get("until", 0) > now else None


def decide(provider, model, ids, meters, previous, now, policy):
    rows = rank(provider, model, ids, meters, now, policy)
    order = [row[0] for row in rows]
    if not order or all(row[1] is None for row in rows):
        changed = next(iter(previous.get("order", [])), None) != next(iter(ids), None)
        return {"order": ids, "decided_at": now if changed else previous.get("decided_at", now)}
    old = next(iter(previous.get("order", [])), None)
    scores = {id: score for id, score, _ in rows}
    held = old in order and scores[old] != 0
    if held and old != order[0]:
        challenger, current = scores[order[0]], scores[old]
        dwell = now - previous.get("decided_at", now)
        beats_margin = challenger is not None and (current is None or
                        challenger >= current * (1 + policy.get("switch_margin", .25)))
        if dwell < policy.get("min_dwell_minutes", 120) * 60 or not beats_margin:
            order.remove(old)
            order.insert(0, old)
    changed = old != order[0]
    return {"order": order, "decided_at": now if changed else previous.get("decided_at", now)}


def ordered_ids(provider, model, ids, meters, state, now, policy, manual=frozenset()):
    """Selection order. ``manual`` rows are left out entirely unless one holds the active pin."""
    previous = state.get("decisions", {}).get(provider, {}).get(scope_key(model) or "all", {})
    # Only writers advance the durable dwell clock. Selection may bypass an unavailable
    # or capped top, but never starts an unrecorded healthy-account switch.
    order = decide(provider, model, [id for id in ids if id not in manual], meters, previous, now,
                   {**policy, "min_dwell_minutes": float("inf")})["order"]
    pinned = _active_pin(state, provider, now)
    if pinned is not None and pinned in ids:
        if pinned in order:
            order.remove(pinned)
        order.insert(0, pinned)
    return order


def reorder(provider, model, entries):
    """No network, locks or writes. May return fewer entries than given: manual-only rows are
    dropped unless pinned. On a read/parse failure retain static priority, still without
    manual-only rows (no readable pin means no pin)."""
    from .snapshot import read_snapshot, snapshot_path, decode_meters
    policy = load_policy()
    manual = manual_only_ids(provider, policy, {e.id: getattr(e, "label", None) for e in entries})
    try:
        state = read_snapshot(snapshot_path(provider))
        meters = decode_meters(state, provider)
        ids = ordered_ids(provider, model, [e.id for e in entries], meters, state, time.time(), policy,
                          manual=manual)
        by_id = {e.id: e for e in entries}
        return [by_id[id] for id in ids]
    except Exception:
        logger.debug("Account router snapshot unavailable", exc_info=True)
        return [e for e in entries if e.id not in manual]


def update_decisions(state, provider, ids, meters, now, policy, labels=None):
    saved_labels = state.setdefault("labels", {}).setdefault(provider, {})
    for id, label in (labels or {}).items():
        if (isinstance(label, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9 ._()-]{0,39}", label)
                and not label.lower().startswith(("sk-", "bearer "))
                and (len(label) <= 20 or " " in label)):
            saved_labels[id] = label
    decisions = state.setdefault("decisions", {}).setdefault(provider, {})
    # The router's own choice never includes a manual-only row; only a pin puts one first.
    manual = manual_only_ids(provider, policy, {id: (labels or {}).get(id) or saved_labels.get(id) for id in ids})
    automatic = [id for id in ids if id not in manual]
    scopes = {"all", "fable", "opus", "sonnet"} if provider == "anthropic" else {"all"}
    for scope in sorted(scopes):
        previous = decisions.get(scope, {})
        model = "claude-" + scope + "-router" if scope != "all" else None
        decision = decide(provider, model, automatic, meters, previous, now, policy)
        old = next(iter(previous.get("order", [])), None)
        new = next(iter(decision["order"]), None)
        decisions[scope] = decision
        if old != new:
            labels = saved_labels
            logger.info("account router: %s/%s top %s -> %s (%s)", provider, scope,
                        labels.get(old, old), labels.get(new, new), "allowance urgency / dwell")
