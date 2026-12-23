"""Unified Inbox chat projection, attention aggregation, and non-restoring authorization.

Live session state (running flags, open asks, and ``SessionAuthority.authorize`` verdicts for
sessions ALREADY in ``authority.sessions``) is snapshotted once on the event loop via
:func:`snapshot_live_inbox_state` before hopping into ``asyncio.to_thread``. Cold rows in
``state.db`` are authorized via read-only binding/receipt queries without ever calling
``restore_local_session`` or ``publish_local_session``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cron.inbox import INBOX_MARKER
from gateway.owner_identity import same_owner
from gateway.session_contract import SessionRef
from gateway.session_history_mount import is_history_mount
from gateway.session_persistence import owner_rule
from gateway.session_prompt_hooks import PERSON_METHODS
from gateway.session_retirement import LISTING_READ
from gateway.session_route_recovery import _messaging_platform
from gateway.session_server_requests import open_requests as gateway_open_requests
from persistence.authority.vocabulary import LEGACY_LOCAL_SOURCES
from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE, SessionOrder, SessionQuery, SessionWindow
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import store_location, store_owner_name
from session_rules.legacy_local import binding_names
from tui_gateway.inbox_summaries import _ATTENTION_PRIORITY, _merge_attention_parts, page_attention, page_replies

EXCLUDED_CHAT_SOURCES = frozenset({"cron", "kanban", "tool", "oneshot", "subagent"})
_LOCAL_SOURCE_SET = frozenset(LEGACY_LOCAL_SOURCES) | {"local"}

_ATTENTION_KIND_BY_METHOD = {
    "approval": "approval",
    "clarify": "clarify",
    "sudo": "input",
    "secret": "input",
    "vault.unlock_prompt": "input",
    "vault.code": "input",
    "vault.save_login": "input",
}


@dataclass(frozen=True, slots=True)
class LiveInboxSnapshot:
    """Immutable event-loop snapshot of live sessions & actor verdicts for one Inbox RPC."""

    profile_id: str
    native_transport: bool
    wake_transport: bool
    live_ids: frozenset[str]
    live_running: frozenset[str]
    live_open_asks: frozenset[str]
    live_attention: dict[str, dict[str, Any]]
    live_readable: frozenset[str]
    live_controllable: frozenset[str]


def _parse_model_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _is_internal_chat_config(cfg: dict[str, Any]) -> bool:
    return isinstance(cfg.get(INBOX_MARKER), dict) or bool(cfg.get("_delegate_from"))


def _store_home(store) -> Path | None:
    scope = getattr(store, "scope", None)
    profile_dir = getattr(scope, "profile_dir", None)
    if profile_dir is not None:
        return Path(profile_dir)
    try:
        path = store_location(scope) if scope is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return Path(path).parent if path is not None else None


def _own_profile(store) -> str:
    scope = getattr(store, "scope", None)
    profile_dir = getattr(scope, "profile_dir", None)
    return (store_owner_name(profile_dir) if profile_dir is not None else None) or "default"


def _is_eligible_chat_row(row: dict[str, Any]) -> bool:
    """True when *row* is a non-archived, non-settled, non-hidden user chat."""
    if row.get("archived") or row.get("settled") or row.get("hidden"):
        return False
    source = str(row.get("source") or "").strip().lower()
    if source in EXCLUDED_CHAT_SOURCES:
        return False
    if str(row.get("title") or "") == CANONICAL_BOT_CHAT_TITLE:
        return False
    return not _is_internal_chat_config(_parse_model_config(row.get("model_config")))


def is_eligible_chat_session(store, session_id: str, *, allow_settled: bool = False) -> bool:
    """True when stored *session_id* is an eligible user chat (excluding internal sources, delegates, Bot Chat, cron inbox)."""
    record = store.sessions.get(session_id)
    if record is None or record.archived or record.hidden:
        return False
    if not allow_settled and record.settled:
        return False
    source = str(record.source or "").strip().lower()
    if source in EXCLUDED_CHAT_SOURCES:
        return False
    if (record.title or "") == CANONICAL_BOT_CHAT_TITLE:
        return False
    return not _is_internal_chat_config(_parse_model_config(record.model_config))


def _live_session_attention(sid: str, live: Any) -> dict[str, Any] | None:
    kinds: list[str] = []
    tokens: list[str] = []
    controls = getattr(live, "controls", None)
    if controls is not None:
        for raw_kind in controls.waiting_kinds() or ():
            kinds.append(_ATTENTION_KIND_BY_METHOD.get(str(raw_kind), "input"))
            tokens.append(f"ctrl:{sid}:{raw_kind}")
    stream = getattr(live, "event_stream", None)
    if stream is not None:
        for req in gateway_open_requests(stream, sid):
            method = req.get("method")
            if method in PERSON_METHODS:
                kinds.append(_ATTENTION_KIND_BY_METHOD.get(str(method), "input"))
                tokens.append(f"req:{sid}:{req.get('id') or method}")
    if not kinds:
        return None
    best_kind = min(kinds, key=_ATTENTION_PRIORITY.__getitem__)
    rev = hashlib.sha256("|".join(sorted(tokens)).encode("utf-8")).hexdigest()[:16]
    return {"kind": best_kind, "count": len(kinds), "revision": rev}


def _probe_live_access(authority, actor, sid: str, live: Any) -> tuple[bool, bool]:
    """Check read/control access for a session ALREADY in ``authority.sessions`` (never restores)."""
    ref = SessionRef(authority.profile_id, sid)
    try:
        authority.authorize(actor, ref, "session:read")
    except AuthorityRefusal:
        return False, False
    if "session:control" not in actor.capabilities:
        return True, False
    if is_history_mount(live):
        return True, True
    try:
        authority.authorize(actor, ref, "session:control")
        return True, True
    except AuthorityRefusal:
        return True, False


def snapshot_live_inbox_state(authority, actor) -> LiveInboxSnapshot:
    """Snapshot live sessions & per-actor verdicts ON THE EVENT LOOP before ``asyncio.to_thread``."""
    if actor.profile_id != authority.profile_id:
        raise AuthorityRefusal("profile_mismatch")
    entries = list((getattr(authority, "sessions", None) or {}).items())
    native_transport = getattr(authority, "_native_legacy_transports", {}).get(actor.transport_id) == actor
    wake_transport = getattr(authority, "_wake_legacy_transports", {}).get(actor.transport_id) == actor

    live_ids: set[str] = set()
    live_running: set[str] = set()
    live_open_asks: set[str] = set()
    live_attention: dict[str, dict[str, Any]] = {}
    live_readable: set[str] = set()
    live_controllable: set[str] = set()

    has_authorize = callable(getattr(authority, "authorize", None))
    token = LISTING_READ.set(True)
    try:
        for sid, live in entries:
            sid_str = str(sid)
            live_ids.add(sid_str)
            if getattr(live, "running", False):
                live_running.add(sid_str)
            attn = _live_session_attention(sid_str, live)
            if attn is not None:
                live_open_asks.add(sid_str)
                live_attention[sid_str] = attn
            if has_authorize:
                readable, controllable = _probe_live_access(authority, actor, sid_str, live)
                if readable:
                    live_readable.add(sid_str)
                if controllable:
                    live_controllable.add(sid_str)
    finally:
        LISTING_READ.reset(token)

    return LiveInboxSnapshot(
        profile_id=str(authority.profile_id),
        native_transport=native_transport,
        wake_transport=wake_transport,
        live_ids=frozenset(live_ids),
        live_running=frozenset(live_running),
        live_open_asks=frozenset(live_open_asks),
        live_attention=live_attention,
        live_readable=frozenset(live_readable),
        live_controllable=frozenset(live_controllable),
    )


def _authorize_cold_local(store, actor, live_snap: LiveInboxSnapshot, owner_id: str, marks) -> None:
    if marks.policy:
        try:
            receipt = store.bindings.receipt(owner_id)
        except (AuthorityRefusal, KeyError, TypeError, ValueError):
            raise AuthorityRefusal("permission_denied") from None
        if same_owner(receipt.principal_id, actor.subject) or "session:operator" in actor.capabilities:
            return
        raise AuthorityRefusal("permission_denied")

    authorized = store.bindings.authorize_history(
        session_id=owner_id,
        profile_id=actor.profile_id,
        subject=actor.subject,
        may_create="session:create" in actor.capabilities,
        native_transport=live_snap.native_transport,
        wake_transport=live_snap.wake_transport,
        owner=owner_rule(),
    )
    if authorized:
        return
    raise AuthorityRefusal("permission_denied")


def authorize_chat_inbox_access(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    session_id: str,
    *,
    capability: Literal["read", "control"],
) -> None:
    """Non-restoring per-actor read/control authorization (safe in ``asyncio.to_thread``, never hydrates)."""
    if actor.profile_id != live_snap.profile_id:
        raise AuthorityRefusal("profile_mismatch")
    required_cap = "session:read" if capability == "read" else "session:control"
    if required_cap not in actor.capabilities:
        raise AuthorityRefusal("permission_denied")

    owner_id = str(store.bindings.lineage_owner(session_id)) if hasattr(store.bindings, "lineage_owner") else session_id
    allowed_live = live_snap.live_readable if capability == "read" else live_snap.live_controllable
    if owner_id in live_snap.live_ids:
        if owner_id not in allowed_live:
            raise AuthorityRefusal("permission_denied")
        return
    if session_id != owner_id and session_id in live_snap.live_ids:
        if session_id not in allowed_live:
            raise AuthorityRefusal("permission_denied")
        return

    row = store.sessions.get(owner_id) or store.sessions.get(session_id)
    if row is None:
        raise AuthorityRefusal("not_found")
    marks = store.bindings.binding_marks(owner_id)
    source = str(row.source or "").strip().lower()
    if marks.policy or marks.legacy or source in _LOCAL_SOURCE_SET or str(row.chat_id or "").startswith("local-"):
        _authorize_cold_local(store, actor, live_snap, owner_id, marks)
        return

    own_profile = _own_profile(store)
    if _messaging_platform(source) is not None:
        if row.profile_name in (None, "", own_profile):
            return
        raise AuthorityRefusal("permission_denied")

    binding = store.bindings.history_binding(owner_id)
    if binding is not None:
        if binding_names(binding, actor.subject, owner_rule()):
            return
        raise AuthorityRefusal("permission_denied")
    if row.profile_name in (None, "", own_profile) and (
        "session:operator" in actor.capabilities or live_snap.native_transport
    ):
        return
    raise AuthorityRefusal("permission_denied")


def can_access_chat_inbox(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    session_id: str,
    *,
    capability: Literal["read", "control"],
) -> bool:
    """Non-raising wrapper over :func:`authorize_chat_inbox_access`."""
    try:
        authorize_chat_inbox_access(store, actor, live_snap, session_id, capability=capability)
        return True
    except AuthorityRefusal:
        return False


def _snapshot_attention_for_lineage(live_snap: LiveInboxSnapshot, lineage_ids: Iterable[str]) -> dict[str, Any] | None:
    parts = [live_snap.live_attention[sid] for sid in lineage_ids if sid in live_snap.live_attention]
    if not parts:
        return None
    if len(parts) == 1:
        return dict(parts[0])
    merged = _merge_attention_parts(parts)
    return {"kind": merged["kind"], "count": int(merged["count"]), "revision": str(merged.get("revision") or "")}


def _collect_attention(live_snap: LiveInboxSnapshot, rows: list[dict[str, Any]], home: Path | None) -> dict[str, dict[str, Any]]:
    sidecar_map = page_attention(rows, home) if home is not None and rows else {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_id = str(row["id"])
        lineage = list(dict.fromkeys([row_id, *(row.get("_lineage_ids") or ())]))
        root_id = row.get("_lineage_root_id")
        if root_id and root_id not in lineage:
            lineage.append(str(root_id))
        parts: list[dict[str, Any]] = []
        gw_attn = _snapshot_attention_for_lineage(live_snap, lineage)
        if gw_attn is not None:
            parts.append(gw_attn)
        sc_attn = sidecar_map.get(row_id)
        if isinstance(sc_attn, dict) and sc_attn.get("kind") in _ATTENTION_PRIORITY:
            parts.append(sc_attn)
        if parts:
            merged = _merge_attention_parts(parts)
            out[row_id] = {
                "kind": merged["kind"],
                "count": int(merged["count"]),
                "revision": str(merged.get("revision") or ""),
            }
    return out


def _extra_live_attention_rows(store, live_snap: LiveInboxSnapshot, seen_ids: set[str]) -> list[dict[str, Any]]:
    """Surface readable live sessions with an open ask even if they sit beyond the top-200 recency window."""
    extras: list[dict[str, Any]] = []
    for sid in live_snap.live_attention:
        if sid in seen_ids or sid not in live_snap.live_readable:
            continue
        rec = store.sessions.get(sid)
        if rec is None:
            continue
        row = {
            "id": str(rec.session_id),
            "title": rec.title,
            "source": rec.source,
            "project_id": rec.project_id,
            "cwd": rec.cwd,
            "hidden": rec.hidden,
            "archived": rec.archived,
            "settled": rec.settled,
            "pinned": rec.pinned,
            "started_at": rec.started_at,
            "last_active": rec.last_activity_at or rec.started_at,
            "last_read_at": rec.last_read_at,
            "model_config": rec.model_config,
            "preview": "",
            "_lineage_ids": list(store.lineage.lineage(sid) or (sid,)),
        }
        if _is_eligible_chat_row(row):
            extras.append(row)
            seen_ids.add(str(rec.session_id))
    return extras


def _filter_readable_chat_rows(
    store,
    actor,
    live_snap: LiveInboxSnapshot,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Batch-authorize eligible chat rows for *actor*, avoiding 4x N+1 per-row SQLite reads."""
    if not rows:
        return []
    if actor.profile_id != live_snap.profile_id or "session:read" not in actor.capabilities:
        return []
    batch_fn = getattr(getattr(store, "bindings", None), "cold_inbox_auth_batch", None)
    if not callable(batch_fn):
        return [
            row for row in rows
            if can_access_chat_inbox(store, actor, live_snap, str(row["id"]), capability="read")
        ]

    # Pre-fetch cold metadata for all rows whose lineage/owner might be cold.
    cold_ids = [str(row["id"]) for row in rows if str(row["id"]) not in live_snap.live_ids]
    # Note: a row id not in live_ids might still belong to an owner_id that IS in live_ids,
    # and vice versa; batch_fn returns owner_id for every cold id in ONE SQLite read.
    batch_meta = batch_fn(cold_ids) if cold_ids else {}
    own_profile = _own_profile(store)
    is_operator = "session:operator" in actor.capabilities
    may_create = "session:create" in actor.capabilities
    rule = owner_rule()

    readable: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row["id"])
        if sid in live_snap.live_ids:
            if sid in live_snap.live_readable:
                readable.append(row)
            continue
        meta = batch_meta.get(sid)
        if meta is None:
            if can_access_chat_inbox(store, actor, live_snap, sid, capability="read"):
                readable.append(row)
            continue
        owner_id = str(meta["owner_id"])
        if owner_id in live_snap.live_ids:
            if owner_id in live_snap.live_readable:
                readable.append(row)
            continue
        if not meta["found"]:
            continue
        source = str(meta["source"] or "").strip().lower()
        chat_id = str(meta["chat_id"] or "")
        if meta["has_policy"]:
            if not meta["receipt_valid"]:
                # Malformed policy receipt -> verify via full receipt() path (fail-closed).
                if can_access_chat_inbox(store, actor, live_snap, sid, capability="read"):
                    readable.append(row)
                continue
            if same_owner(meta["principal_id"], actor.subject) or is_operator:
                readable.append(row)
            continue
        if meta["has_legacy"] or source in _LOCAL_SOURCE_SET or chat_id.startswith("local-"):
            try:
                if store.bindings.authorize_history(
                    session_id=owner_id,
                    profile_id=actor.profile_id,
                    subject=actor.subject,
                    may_create=may_create,
                    native_transport=live_snap.native_transport,
                    wake_transport=live_snap.wake_transport,
                    owner=rule,
                ):
                    readable.append(row)
            except AuthorityRefusal:
                pass
            continue
        if _messaging_platform(source) is not None:
            if meta["profile_name"] in (None, "", own_profile):
                readable.append(row)
            continue
        binding = meta["history_binding"]
        if binding is not None:
            if binding_names(binding, actor.subject, rule):
                readable.append(row)
            continue
        if meta["profile_name"] in (None, "", own_profile) and (is_operator or live_snap.native_transport):
            readable.append(row)
    return readable


def _listing_eligible_chats(store, actor, live_snap: LiveInboxSnapshot, *, limit: int) -> list[dict[str, Any]]:
    query = SessionQuery(
        order=SessionOrder.LAST_ACTIVE,
        settled="exclude",
        exclude_sources=tuple(sorted(EXCLUDED_CHAT_SOURCES)),
        include_children=False,
        include_subagents=False,
        include_archived=False,
        include_hidden=False,
    )
    rows = store.sessions.listing_rows(query, SessionWindow(limit=max(limit, 200)), compact_rows=True)
    candidates = [row for row in rows if _is_eligible_chat_row(row)]
    eligible = _filter_readable_chat_rows(store, actor, live_snap, candidates)
    seen: set[str] = set()
    for row in eligible:
        seen.add(str(row["id"]))
        for member in row.get("_lineage_ids") or ():
            seen.add(str(member))
    eligible.extend(_extra_live_attention_rows(store, live_snap, seen))
    return eligible


def _running_chat_ids(live_snap: LiveInboxSnapshot, store, rows: list[dict[str, Any]]) -> set[str]:
    ids = [str(row["id"]) for row in rows]
    running = store.runtime.inbox_running_chat_ids(ids) if hasattr(store.runtime, "inbox_running_chat_ids") else set()
    for row in rows:
        row_id = str(row["id"])
        if row_id in running:
            continue
        lineage = row.get("_lineage_ids") or [row_id]
        if any(str(sid) in live_snap.live_running for sid in lineage):
            running.add(row_id)
    return running


def sort_unified_inbox_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pin pending asks at the top (approval < clarify < input), then newest delivery/activity descending."""
    def _key(item: dict[str, Any]) -> tuple[int, int, float, str]:
        attn = item.get("attention")
        if isinstance(attn, dict) and attn.get("kind") in _ATTENTION_PRIORITY:
            return (0, _ATTENTION_PRIORITY[attn["kind"]], -float(item.get("delivered_at") or 0.0), str(item["session_id"]))
        return (1, 99, -float(item.get("delivered_at") or 0.0), str(item["session_id"]))

    return sorted(items, key=_key)


def project_chat_inbox_items(store, actor, live_snap: LiveInboxSnapshot, *, limit: int = 200) -> list[dict[str, Any]]:
    """Project actor-readable non-archived, non-settled chats with an open ask or unread assistant reply."""
    eligible = _listing_eligible_chats(store, actor, live_snap, limit=limit)
    if not eligible:
        return []
    replies = page_replies(store, eligible)
    attention_map = _collect_attention(live_snap, eligible, _store_home(store))

    selected: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []
    for row in eligible:
        row_id = str(row["id"])
        reply = replies.get(row_id)
        attn = attention_map.get(row_id)
        is_unread = bool(reply and reply.get("unread"))
        if attn is None and not is_unread:
            continue
        selected.append((row, reply, attn))

    if not selected:
        return []

    running_ids = _running_chat_ids(live_snap, store, [row for row, _, _ in selected])
    items: list[dict[str, Any]] = []
    for row, reply, attn in selected:
        row_id = str(row["id"])
        title = str(row.get("title") or "").strip()
        activity_ts = float(
            (reply.get("at") if reply and reply.get("at") is not None else None)
            or row.get("last_active")
            or row.get("started_at")
            or 0.0
        )
        preview = str((reply.get("preview") if reply else None) or row.get("preview") or "")
        item: dict[str, Any] = {
            "session_id": row_id,
            "kind": "chat",
            "job_id": "",
            "job_name": title or "Chat",
            "title": title or None,
            "source": str(row.get("source") or "") or None,
            "project_id": row.get("project_id") or None,
            "cwd": row.get("cwd") or None,
            "delivered_at": activity_ts,
            "preview": preview,
            "unread": bool(reply and reply.get("unread")),
            "running": row_id in running_ids,
        }
        if attn is not None:
            item["attention"] = attn
        items.append(item)

    return sort_unified_inbox_items(items)[:limit]


__all__ = [
    "EXCLUDED_CHAT_SOURCES",
    "LiveInboxSnapshot",
    "authorize_chat_inbox_access",
    "can_access_chat_inbox",
    "is_eligible_chat_session",
    "project_chat_inbox_items",
    "snapshot_live_inbox_state",
    "sort_unified_inbox_items",
]
