"""Bounded cache for ``session.context_breakdown`` in ``tui_gateway``.

Avoids recomputing ``build_system_prompt_parts``, ``context_file_sources_for_agent`` and
full-history rough token estimation under the GIL on repeated foreground refreshes while
invalidating immediately on any session history, prompt, model/tool, compressor, or
context-file change.
"""

from __future__ import annotations

from collections import OrderedDict
import contextlib
import hashlib
import os
import threading
from typing import Any, Callable

_CACHE_MAX = 128
_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple, tuple[dict[str, Any], tuple[tuple[str, tuple[int, int] | None], ...]]] = OrderedDict()


def clear_context_breakdown_cache() -> None:
    """Clear all cached ``session.context_breakdown`` entries (for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _text_sig(value: Any) -> tuple[int, str] | None:
    if not isinstance(value, str):
        return None
    return (len(value), hashlib.blake2b(value.encode("utf-8", "replace"), digest_size=8).hexdigest())


def _history_signature(history: list[dict[str, Any]]) -> tuple[int, tuple[tuple, ...]]:
    """Cheap per-message structural fingerprint catching appends, rewinds, and in-place edits."""
    parts = []
    for msg in history:
        if not isinstance(msg, dict):
            parts.append((id(msg), type(msg).__name__))
            continue
        content = msg.get("content")
        if isinstance(content, str):
            content_sig: Any = (len(content), hash(content))
        elif isinstance(content, list):
            content_sig = ("list", len(content))
        else:
            content_sig = type(content).__name__
        tool_calls = msg.get("tool_calls")
        tc_len = len(tool_calls) if isinstance(tool_calls, (list, tuple)) else 0
        parts.append((id(msg), msg.get("role"), content_sig, tc_len, msg.get("tool_call_id")))
    return len(history), tuple(parts)


def _prompt_revision(agent: Any) -> tuple:
    """Revision fingerprint of prompt-shaping state on *agent*."""
    store = getattr(agent, "_memory_store", None)
    snap = getattr(store, "_system_prompt_snapshot", None) if store is not None else None
    mem_sig = (
        id(store),
        _text_sig(snap.get("memory")) if isinstance(snap, dict) else None,
        _text_sig(snap.get("user")) if isinstance(snap, dict) else None,
    )
    plugin_snap = getattr(agent, "_plugin_system_prompt_sections_snapshot", None)
    return (
        _text_sig(getattr(agent, "_cached_system_prompt", None)),
        getattr(agent, "_system_prompt_revision", None),
        getattr(agent, "_prompt_revision", None),
        bool(getattr(agent, "_memory_enabled", True)),
        bool(getattr(agent, "_user_profile_enabled", True)),
        mem_sig,
        id(plugin_snap) if plugin_snap is not None else None,
        bool(getattr(agent, "skip_context_files", False)),
        bool(getattr(agent, "_context_cwd_is_launch_artifact", False)),
    )


def _config_fingerprint(session: dict[str, Any], agent: Any) -> tuple:
    """Profile, workspace, model, toolset, compressor and usage-anchor fingerprint."""
    tools = getattr(agent, "tools", None) or ()
    tool_names = tuple(
        str((t.get("function") or {}).get("name") or t.get("name") or "") if isinstance(t, dict) else ""
        for t in tools
    )
    comp = getattr(agent, "context_compressor", None)
    comp_sig = (
        getattr(comp, "context_length", None),
        getattr(comp, "last_prompt_tokens", None),
        getattr(comp, "last_real_prompt_tokens", None),
        getattr(comp, "compression_count", None),
    )
    return (
        str(session.get("profile_home") or ""),
        str(session.get("cwd") or ""),
        getattr(agent, "model", None),
        getattr(agent, "provider", None),
        getattr(agent, "base_url", None),
        getattr(agent, "platform", None),
        len(tool_names),
        tool_names,
        comp_sig,
        repr(getattr(agent, "_turn_base_usage_anchor", None)),
        repr(getattr(agent, "_usage_anchor", None)),
    )


def _stat_pair(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _context_files_stats(payload: dict[str, Any]) -> tuple[tuple[str, tuple[int, int] | None], ...]:
    files = payload.get("context_files")
    if not isinstance(files, list):
        return ()
    seen: list[tuple[str, tuple[int, int] | None]] = []
    for entry in files:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]:
            seen.append((entry["path"], _stat_pair(entry["path"])))
    return tuple(seen)


def _stats_still_match(recorded: tuple[tuple[str, tuple[int, int] | None], ...]) -> bool:
    return all(_stat_pair(path) == expected for path, expected in recorded)


def _clone_payload(payload: dict[str, Any], agent: Any) -> dict[str, Any]:
    """Return a caller-safe copy with a fresh ``prompt_cache`` clock window."""
    cloned = dict(payload)
    if isinstance(cloned.get("categories"), list):
        cloned["categories"] = [dict(c) if isinstance(c, dict) else c for c in cloned["categories"]]
    if isinstance(cloned.get("context_files"), list):
        cloned["context_files"] = [dict(f) if isinstance(f, dict) else f for f in cloned["context_files"]]
    if "prompt_cache" in cloned:
        with contextlib.suppress(Exception):
            from agent.prompt_cache_clock import cache_window_payload
            cloned["prompt_cache"] = cache_window_payload(agent)
    return cloned


def cached_context_breakdown(
    session: dict[str, Any],
    agent: Any,
    history: list[dict[str, Any]],
    compute: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Return cached breakdown for ``(session_id, history, prompt_revision, config)`` or compute it."""
    history_len, history_sig = _history_signature(history)
    key = (
        str(session.get("session_key") or ""),
        id(agent),
        history_len,
        session.get("history_version"),
        history_sig,
        _prompt_revision(agent),
        _config_fingerprint(session, agent),
    )
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is not None:
            cached_payload, file_stats = entry
            if _stats_still_match(file_stats):
                _CACHE.move_to_end(key)
                return _clone_payload(cached_payload, agent)
            _CACHE.pop(key, None)

    payload = compute()
    file_stats = _context_files_stats(payload)
    stored = _clone_payload(payload, agent)
    with _CACHE_LOCK:
        _CACHE[key] = (stored, file_stats)
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return _clone_payload(stored, agent)
