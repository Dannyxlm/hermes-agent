"""Unified Inbox chat projection, attention aggregation, and control authorization.

Separated from ``gateway/session_inbox.py`` so both modules stay focused and well
within complexity/size budgets while sharing the gateway authority's single control
authorization seam (``gateway.session_mutations._authorize_control``).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from cron.inbox import INBOX_MARKER
from gateway.session_contract import SessionRef
from gateway.session_mutations import _authorize_control
from gateway.session_prompt_hooks import PERSON_METHODS
from gateway.session_server_requests import open_requests as gateway_open_requests
from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE, SessionOrder, SessionQuery, SessionWindow
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import store_location
from tui_gateway.inbox_summaries import _ATTENTION_PRIORITY, _merge_attention_parts, page_attention, page_replies

EXCLUDED_CHAT_SOURCES = frozenset({"cron", "kanban", "tool", "oneshot", "subagent"})


def _parse_model_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return dict(raw) if isinstance(raw, dict) else {}

_ATTENTION_KIND_BY_METHOD = {
    "approval": "approval",
    "clarify": "clarify",
    "sudo": "input",
    "secret": "input",
    "vault.unlock_prompt": "input",
    "vault.code": "input",
    "vault.save_login": "input",
}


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


def _is_eligible_chat_row(row: dict[str, Any]) -> bool:
    """True when *row* is a non-archived, non-settled, non-hidden user chat (excluding internal sources and Bot Chat)."""
    if row.get("archived") or row.get("settled") or row.get("hidden"):
        return False
    source = str(row.get("source") or "").strip().lower()
    if source in EXCLUDED_CHAT_SOURCES:
        return False
    title = str(row.get("title") or "")
    if title == CANONICAL_BOT_CHAT_TITLE and row.get("hidden"):
        return False
    cfg = _parse_model_config(row.get("model_config"))
    if isinstance(cfg.get(INBOX_MARKER), dict):
        return False
    return True


def is_eligible_chat_session(store, session_id: str, *, allow_settled: bool = False) -> bool:
    """True when stored *session_id* is an eligible user chat (excluding internal sources, Bot Chat, and cron inbox)."""
    record = store.sessions.get(session_id)
    if record is None:
        return False
    if record.archived or record.hidden:
        return False
    if not allow_settled and record.settled:
        return False
    source = str(record.source or "").strip().lower()
    if source in EXCLUDED_CHAT_SOURCES:
        return False
    if (record.title or "") == CANONICAL_BOT_CHAT_TITLE and record.hidden:
        return False
    cfg = record.model_config or {}
    if isinstance(cfg.get(INBOX_MARKER), dict):
        return False
    return True


def authorize_chat_inbox_control(connection, session_id: str) -> None:
    """Authorize a chat-scoped Inbox mutation via the canonical ``sidebar`` control gate."""
    authority = connection.authority
    ref = SessionRef(authority.profile_id, session_id)
    params = {
        "session_id": session_id,
        "request_id": f"inbox:{uuid.uuid4().hex}",
        "operation": "sidebar",
    }
    _authorize_control(authority, connection.actor, ref, params)


def can_control_chat_inbox(connection, session_id: str) -> bool:
    """Non-raising wrapper over :func:`authorize_chat_inbox_control` for batch scope filtering."""
    try:
        authorize_chat_inbox_control(connection, session_id)
        return True
    except AuthorityRefusal:
        return False


def _gateway_attention_for_lineage(authority, lineage_ids: Iterable[str]) -> dict[str, Any] | None:
    sessions_map = getattr(authority, "sessions", None) or {}
    kinds: list[str] = []
    tokens: list[str] = []
    for sid in lineage_ids:
        live = sessions_map.get(sid)
        if live is None:
            continue
        controls = getattr(live, "controls", None)
        if controls is not None:
            for raw_kind in controls.waiting_kinds() or ():
                mapped = _ATTENTION_KIND_BY_METHOD.get(str(raw_kind), "input")
                kinds.append(mapped)
                tokens.append(f"ctrl:{sid}:{raw_kind}")
        stream = getattr(live, "event_stream", None)
        if stream is not None:
            for req in gateway_open_requests(stream, sid):
                method = req.get("method")
                if method in PERSON_METHODS:
                    mapped = _ATTENTION_KIND_BY_METHOD.get(str(method), "input")
                    kinds.append(mapped)
                    tokens.append(f"req:{sid}:{req.get('id') or method}")
    if not kinds:
        return None
    best_kind = min(kinds, key=_ATTENTION_PRIORITY.__getitem__)
    rev = hashlib.sha256("|".join(sorted(tokens)).encode("utf-8")).hexdigest()[:16]
    return {"kind": best_kind, "count": len(kinds), "revision": rev}


def _collect_attention(authority, rows: list[dict[str, Any]], home: Path | None) -> dict[str, dict[str, Any]]:
    sidecar_map = page_attention(rows, home) if home is not None and rows else {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_id = str(row["id"])
        lineage = list(dict.fromkeys([row_id, *(row.get("_lineage_ids") or ())]))
        root_id = row.get("_lineage_root_id")
        if root_id and root_id not in lineage:
            lineage.append(str(root_id))
        parts: list[dict[str, Any]] = []
        gw_attn = _gateway_attention_for_lineage(authority, lineage)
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


def _extra_live_attention_rows(authority, store, seen_ids: set[str]) -> list[dict[str, Any]]:
    """Surface live sessions with an open ask even if they sit beyond the top-200 recency window."""
    sessions_map = getattr(authority, "sessions", None) or {}
    extras: list[dict[str, Any]] = []
    for sid in sessions_map:
        if sid in seen_ids:
            continue
        if _gateway_attention_for_lineage(authority, (sid,)) is None:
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


def _listing_eligible_chats(authority, store, *, limit: int) -> list[dict[str, Any]]:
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
    eligible = [row for row in rows if _is_eligible_chat_row(row)]
    seen: set[str] = set()
    for row in eligible:
        seen.add(str(row["id"]))
        for member in row.get("_lineage_ids") or ():
            seen.add(str(member))
    eligible.extend(_extra_live_attention_rows(authority, store, seen))
    return eligible


def _running_chat_ids(authority, store, rows: list[dict[str, Any]]) -> set[str]:
    ids = [str(row["id"]) for row in rows]
    running = store.runtime.inbox_running_chat_ids(ids) if hasattr(store.runtime, "inbox_running_chat_ids") else set()
    sessions_map = getattr(authority, "sessions", None) or {}
    for row in rows:
        row_id = str(row["id"])
        if row_id in running:
            continue
        lineage = row.get("_lineage_ids") or [row_id]
        for sid in lineage:
            live = sessions_map.get(sid)
            if live is not None and getattr(live, "running", False):
                running.add(row_id)
                break
    return running


def sort_unified_inbox_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pin pending asks at the top (approval < clarify < input), then newest delivery/activity descending."""
    def _key(item: dict[str, Any]) -> tuple[int, int, float, str]:
        attn = item.get("attention")
        if isinstance(attn, dict) and attn.get("kind") in _ATTENTION_PRIORITY:
            return (0, _ATTENTION_PRIORITY[attn["kind"]], -float(item.get("delivered_at") or 0.0), str(item["session_id"]))
        return (1, 99, -float(item.get("delivered_at") or 0.0), str(item["session_id"]))

    return sorted(items, key=_key)


def project_chat_inbox_items(authority, store, *, limit: int = 200) -> list[dict[str, Any]]:
    """Project eligible non-archived, non-settled chats that have an open ask or unread assistant reply."""
    eligible = _listing_eligible_chats(authority, store, limit=limit)
    if not eligible:
        return []
    replies = page_replies(store, eligible)
    attention_map = _collect_attention(authority, eligible, _store_home(store))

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

    running_ids = _running_chat_ids(authority, store, [row for row, _, _ in selected])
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


def discover_read_chat_candidates(authority, store, *, limit: int = 200) -> list[str]:
    """Eligible non-archived, non-settled user chats with an explicit read watermark (for ``mode='read'``)."""
    eligible = _listing_eligible_chats(authority, store, limit=limit)
    if not eligible:
        return []
    replies = page_replies(store, eligible)
    candidates: list[str] = []
    for row in eligible:
        row_id = str(row["id"])
        read_at = row.get("last_read_at")
        if read_at is None or float(read_at) <= 0:
            continue
        reply = replies.get(row_id)
        if reply and reply.get("unread"):
            continue
        candidates.append(row_id)
        if len(candidates) >= limit:
            break
    return candidates


__all__ = [
    "EXCLUDED_CHAT_SOURCES",
    "authorize_chat_inbox_control",
    "can_control_chat_inbox",
    "discover_read_chat_candidates",
    "is_eligible_chat_session",
    "project_chat_inbox_items",
    "sort_unified_inbox_items",
]
