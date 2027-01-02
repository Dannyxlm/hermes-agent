"""Sound early-304 validator cache for ``GET /api/sessions/{session_id}/messages``.

Prevents unchanged conditional GETs (``If-None-Match``) from reading message rows,
running display projection, and serializing 150–300 KB JSON bodies only to discard them
with ``304 Not Modified``.

Soundness contract ("when in doubt, build the page"):
- Stores ONLY lightweight validation metadata (~400 bytes/entry, bounded LRU, zero bodies).
- Never shortcuts delta suffix requests (``after_row_id`` / ``have_cursor``) or bare ``*``.
- Never stores or shortcuts while any turn lease, compression lock, non-terminal
  admission/worker execution, unsettled local receipt, display-index backfill, or
  in-memory gateway ``running`` flag is active for the session's lineage.
- Tier 1 (DB-wide fast path, ~0.04 ms): checks ``sqlite_data_version_token(db_path)``
  (inode + probe generation + ``PRAGMA data_version``), ``config.yaml`` stat, and any
  probed local image file stats. When unchanged, zero bytes in ``state.db`` have moved.
- Tier 2 (per-session fast path when an unrelated chat wrote to ``state.db``): for
  ``display_only=True, inline_images=False`` views on stores with both update triggers
  present, runs one read-only metadata/aggregate query over the resolved lineage to prove
  no insert, delete, in-place edit, timestamp edit, compaction rotation, or active
  execution state occurred on THIS session. Any mismatch or uncertainty falls through to
  building the full page.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import Response

from hermes_cli.sqlite_safe_read import sqlite_data_version_token
from hermes_cli.web_swr_cache import etag_matches_if_none_match

_MAX_ENTRIES = 256
_REQUIRED_TRIGGERS = frozenset({
    "messages_transcript_revision_update",
    "messages_display_revision_update",
})

_StatToken = Optional[tuple[int, int, int, int]]


@dataclass
class _MessagesETagEntry:
    etag: str
    db_path: Path
    db_data_version: tuple[tuple[int, int], int, int]
    config_path: Path
    config_stat: _StatToken
    image_stats: tuple[tuple[str, _StatToken], ...]
    resolved_sid: str
    read_sid: str
    lineage_ids: tuple[str, ...]
    session_fingerprint: Optional[tuple[Any, ...]]


_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[Any, ...], _MessagesETagEntry] = OrderedDict()


def clear_messages_etag_cache() -> None:
    """Clear all stored early-304 validator entries (for tests and full cache resets)."""
    with _LOCK:
        _CACHE.clear()


def _stat_token(path: Path | str) -> _StatToken:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return (-1, -1, -1, -1)
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _image_stats_match(image_stats: tuple[tuple[str, _StatToken], ...]) -> bool:
    for path_str, expected in image_stats:
        current = _stat_token(path_str)
        if current == (-1, -1, -1, -1) or current != expected:
            return False
    return True


def _is_gateway_session_running(lineage_ids: tuple[str, ...]) -> bool:
    """True if an in-process tui_gateway runtime currently reports any lineage session running."""
    srv = sys.modules.get("tui_gateway.server")
    if srv is None:
        return False
    sessions = getattr(srv, "_sessions", None)
    if not isinstance(sessions, dict) or not sessions:
        return False
    targets = set(lineage_ids)
    try:
        for sid, state in list(sessions.items()):
            if not isinstance(state, dict):
                continue
            if not state.get("running"):
                continue
            if sid in targets or state.get("session_key") in targets or state.get("stored_session_id") in targets:
                return True
    except Exception:
        return True  # Fail closed on unexpected runtime mutation.
    return False


def make_messages_cache_key(
    *,
    profile_home: Path,
    serving_profile: str,
    session_id: str,
    limit: Optional[int],
    offset: int,
    order: Optional[str],
    view_name: str,
    mobile_or_display: bool,
    effective_inline_images: bool,
    display_only: bool,
    tool_preview_chars: Optional[int],
    tool_arg_preview_chars: Optional[int],
    omit_reasoning: bool,
    before_cursor: Optional[str],
    return_cursor: bool,
    gzip_minimum: Optional[int],
) -> tuple[Any, ...]:
    try:
        home_key = str(profile_home.resolve())
    except OSError:
        home_key = str(profile_home)
    return (
        home_key,
        serving_profile,
        session_id,
        limit,
        int(offset),
        order,
        view_name,
        bool(mobile_or_display),
        bool(effective_inline_images),
        bool(display_only),
        tool_preview_chars,
        tool_arg_preview_chars,
        bool(omit_reasoning),
        before_cursor,
        bool(return_cursor),
        gzip_minimum,
    )


def _probe_session_state(
    store: Any,
    *,
    session_id: str,
    serving_profile: str,
    resolve_session_id: Callable,
    history_session_id: Callable,
    compute_tier2_fingerprint: bool,
) -> Optional[tuple[str, str, tuple[str, ...], Optional[tuple[Any, ...]]]]:
    """Inspect session resolution, active execution guards, and optional Tier-2 fingerprint.

    Uses the storage interface (`store.messages.read_transcript_etag_probe`) with zero direct
    SQLite backend imports. Returns ``(resolved_sid, read_sid, lineage_ids, fingerprint_or_none)``
    or ``None`` whenever the session is missing, active, or cannot be safely probed.
    """
    from persistence.core.identity import SessionId

    sid = resolve_session_id(store, session_id)
    if not sid:
        return None
    sid, read_sid = history_session_id(store, sid, serving_profile)
    probe_fn = getattr(store.messages, "read_transcript_etag_probe", None)
    if probe_fn is None:
        return None
    probe = probe_fn(SessionId(read_sid), compute_fingerprint=compute_tier2_fingerprint)
    if probe is None:
        return None
    return (sid, read_sid, probe.lineage_ids, probe.fingerprint)


def _eligible_if_none_match(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    header = request.headers.get("if-none-match")
    if not header:
        return None
    stripped = header.strip()
    # Leave wildcard `*` to the full path so 404/existence semantics are never shortcut.
    if not stripped or stripped == "*":
        return None
    return stripped


def try_early_304(
    *,
    request: Optional[Request],
    cache_key: tuple[Any, ...],
    profile: Optional[str],
    session_id: str,
    serving_profile: str,
    with_db: Callable,
    resolve_session_id: Callable,
    history_session_id: Callable,
) -> Optional[Response]:
    """Return a 304 Response without building the page when provably unchanged, else None."""
    if_none_match = _eligible_if_none_match(request)
    if if_none_match is None:
        return None

    with _LOCK:
        entry = _CACHE.get(cache_key)
        if entry is not None:
            _CACHE.move_to_end(cache_key)
    if entry is None:
        return None

    if not etag_matches_if_none_match(entry.etag, if_none_match, weak_comparison=True):
        return None

    if _is_gateway_session_running(entry.lineage_ids):
        return None

    cfg_stat = _stat_token(entry.config_path)
    if cfg_stat == (-1, -1, -1, -1) or cfg_stat != entry.config_stat:
        with _LOCK:
            if _CACHE.get(cache_key) is entry:
                _CACHE.pop(cache_key, None)
        return None

    if entry.image_stats and not _image_stats_match(entry.image_stats):
        with _LOCK:
            if _CACHE.get(cache_key) is entry:
                _CACHE.pop(cache_key, None)
        return None

    current_dv = sqlite_data_version_token(entry.db_path)
    if current_dv is None:
        return None

    headers = {
        "ETag": entry.etag,
        "Cache-Control": "no-cache",
        "Vary": "Accept-Encoding",
    }

    # Tier 1: zero bytes changed anywhere in state.db since this entry was built.
    if current_dv == entry.db_data_version:
        return Response(status_code=304, headers=headers)

    # Tier 2: another session wrote to state.db; verify THIS session's lineage is untouched.
    if entry.session_fingerprint is None:
        return None

    try:
        probed = with_db(
            profile,
            lambda store: _probe_session_state(
                store,
                session_id=session_id,
                serving_profile=serving_profile,
                resolve_session_id=resolve_session_id,
                history_session_id=history_session_id,
                compute_tier2_fingerprint=True,
            ),
            read_only=True,
        )
    except Exception:
        return None

    if probed is None:
        with _LOCK:
            if _CACHE.get(cache_key) is entry:
                _CACHE.pop(cache_key, None)
        return None

    resolved_sid, read_sid, lineage_ids, fp = probed
    if (
        resolved_sid == entry.resolved_sid
        and read_sid == entry.read_sid
        and lineage_ids == entry.lineage_ids
        and fp is not None
        and fp == entry.session_fingerprint
        and not _is_gateway_session_running(lineage_ids)
    ):
        # Advance DB version only if no concurrent commit landed during Tier 2 probe.
        after_dv = sqlite_data_version_token(entry.db_path)
        if after_dv == current_dv:
            with _LOCK:
                if _CACHE.get(cache_key) is entry:
                    entry.db_data_version = current_dv
        return Response(status_code=304, headers=headers)

    with _LOCK:
        if _CACHE.get(cache_key) is entry:
            _CACHE.pop(cache_key, None)
    return None


def record_rendered_page(
    *,
    cache_key: tuple[Any, ...],
    etag: str,
    db_path: Path,
    db_data_version_before: Optional[tuple[tuple[int, int], int, int]],
    profile_home: Path,
    profile: Optional[str],
    session_id: str,
    serving_profile: str,
    display_only: bool,
    effective_inline_images: bool,
    probed_image_paths: set[str],
    with_db: Callable,
    resolve_session_id: Callable,
    history_session_id: Callable,
) -> None:
    """Store validator metadata for a freshly rendered page if and only if provably quiet."""
    if not etag or db_data_version_before is None:
        return
    config_path = profile_home / "config.yaml"
    config_stat = _stat_token(config_path)
    if config_stat == (-1, -1, -1, -1):
        return

    image_stats_list: list[tuple[str, _StatToken]] = []
    for raw_path in sorted(probed_image_paths):
        st = _stat_token(raw_path)
        if st == (-1, -1, -1, -1):
            return
        image_stats_list.append((raw_path, st))

    # Tier 2 is enabled only for mobile display pages where _MOBILE_OMITTED_FIELDS strips the
    # columns not covered by update triggers or the aggregate query.
    enable_tier2 = bool(display_only and not effective_inline_images)
    try:
        probed = with_db(
            profile,
            lambda store: _probe_session_state(
                store,
                session_id=session_id,
                serving_profile=serving_profile,
                resolve_session_id=resolve_session_id,
                history_session_id=history_session_id,
                compute_tier2_fingerprint=enable_tier2,
            ),
            read_only=True,
        )
    except Exception:
        return
    if probed is None:
        return

    resolved_sid, read_sid, lineage_ids, fp = probed
    if _is_gateway_session_running(lineage_ids):
        return

    # Guard against TOCTOU: if any commit landed while the page was being built/probed, skip storing.
    db_data_version_after = sqlite_data_version_token(db_path)
    if db_data_version_after is None or db_data_version_after != db_data_version_before:
        return

    entry = _MessagesETagEntry(
        etag=etag,
        db_path=db_path,
        db_data_version=db_data_version_before,
        config_path=config_path,
        config_stat=config_stat,
        image_stats=tuple(image_stats_list),
        resolved_sid=resolved_sid,
        read_sid=read_sid,
        lineage_ids=lineage_ids,
        session_fingerprint=fp,
    )
    with _LOCK:
        _CACHE[cache_key] = entry
        _CACHE.move_to_end(cache_key)
        while len(_CACHE) > _MAX_ENTRIES:
            _CACHE.popitem(last=False)
