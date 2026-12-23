"""Bounded cache for ``session.context_breakdown`` in ``tui_gateway``.

A foreground refresh otherwise rebuilds the system prompt, rescans the context files and re-estimates the
whole transcript under the GIL. A hit needs all three to hold: the same content signature (history, tool
schemas, prompt inputs, model, compressor and usage anchors), every watched context-file location unchanged,
and an entry younger than ``_TTL_S`` — the only bound on inputs without a version (skills on disk, an external
memory provider, the workspace snapshot).
"""

from __future__ import annotations

import hashlib
import itertools
import os
import stat
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from agent.context_file_sources import context_file_watch_paths
from agent.prompt_cache_clock import cache_window_payload

_CACHE_MAX = 128
_TTL_S = 30.0
_CACHE_LOCK = threading.Lock()
_FileSig = tuple[int, ...] | None


@dataclass(frozen=True, slots=True)
class _Watched:
    """One path as it was when the payload was built; ``target`` only for a link the prompt build followed."""

    path: str
    entry: _FileSig
    followed: bool = False
    target: _FileSig = None

    def unchanged(self) -> bool:
        # The entry first: a link repointed at a refused file must not be followed to find that out.
        return _file_sig(self.path) == self.entry and (
            not self.followed or _file_sig(self.path, follow=True) == self.target)


@dataclass(frozen=True, slots=True)
class _Entry:
    signature: bytes
    payload: dict[str, Any]
    watched: tuple[_Watched, ...]
    expires: float
    agent_uid: int


_CACHE: OrderedDict[tuple[str, int], _Entry] = OrderedDict()
_AGENT_UIDS: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
_AGENT_UID_COUNTER = itertools.count(1)


def _agent_cache_uid(agent: Any) -> int:
    """Monotonic per-agent identity that never collides after Python GC reuses memory addresses."""
    with _CACHE_LOCK:
        try:
            uid = _AGENT_UIDS.get(agent)
            if uid is None:
                uid = next(_AGENT_UID_COUNTER)
                _AGENT_UIDS[agent] = uid
            return uid
        except TypeError:
            # Non-weakrefable mock objects fall back to a dedicated attribute when writable.
            uid = getattr(agent, "_hermes_breakdown_cache_uid", None)
            if type(uid) is not int:
                uid = next(_AGENT_UID_COUNTER)
                try:
                    setattr(agent, "_hermes_breakdown_cache_uid", uid)
                except Exception:  # health: allow BLE001 -- immutable stub fallback
                    return 0
            return uid


def clear_context_breakdown_cache() -> None:
    """Clear all cached ``session.context_breakdown`` entries (for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _feed(digest: Any, value: Any) -> None:
    """Hash *value* by content; the type tag and length keep neighbouring values from running together."""
    if isinstance(value, str):
        raw = value.encode("utf-8", "surrogatepass")
        digest.update(b"s%d:" % len(raw))
        digest.update(raw)
    elif isinstance(value, dict):
        digest.update(b"d%d:" % len(value))
        for key, item in value.items():
            _feed(digest, key)
            _feed(digest, item)
    elif isinstance(value, (list, tuple)):
        digest.update(b"l%d:" % len(value))
        for item in value:
            _feed(digest, item)
    else:
        raw = repr(value).encode("utf-8", "replace")
        digest.update(b"r%d:" % len(raw))
        digest.update(raw)


def _signature(session: dict[str, Any], agent: Any, history: list[dict[str, Any]]) -> bytes:
    """A fixed-size digest of every versioned input the breakdown reads."""
    store = getattr(agent, "_memory_store", None)
    comp = getattr(agent, "context_compressor", None)
    digest = hashlib.blake2b(digest_size=16)
    _feed(digest, [str(session.get("profile_home") or ""), str(session.get("cwd") or "")])
    _feed(digest, [getattr(agent, name, None) for name in (
        "model", "provider", "base_url", "platform", "session_id", "_cached_system_prompt", "_system_prompt_revision",
        "_prompt_revision", "_plugin_system_prompt_sections_snapshot", "_turn_base_usage_anchor", "_usage_anchor")])
    _feed(digest, [bool(getattr(agent, name, default)) for name, default in (
        ("_memory_enabled", True), ("_user_profile_enabled", True), ("skip_context_files", False),
        ("_context_cwd_is_launch_artifact", False))])
    _feed(digest, getattr(store, "_system_prompt_snapshot", None))
    _feed(digest, [getattr(comp, name, None) for name in (
        "context_length", "last_prompt_tokens", "last_real_prompt_tokens", "compression_count")])
    _feed(digest, sorted(map(str, getattr(agent, "valid_tool_names", None) or ())))
    _feed(digest, list(getattr(agent, "tools", None) or ()))
    _feed(digest, history)
    return digest.digest()


def _file_sig(path: str, *, follow: bool = False) -> _FileSig:
    try:
        st = os.stat(path, follow_symlinks=follow)
    except OSError:
        return None
    return st.st_mode, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _watch(before: dict[str, _FileSig], manifest: Any) -> tuple[_Watched, ...]:
    """The locations discovery looks at, plus whatever the payload's own manifest names. A link is followed
    only when the prompt build followed it, never one it refused (``skipped``)."""
    entries = dict(before)
    followed: set[str] = set()
    for source in manifest if isinstance(manifest, list) else ():
        path = source.get("path")
        entry = entries.setdefault(path, _file_sig(path))
        if entry is not None and stat.S_ISLNK(entry[0]) and source.get("status") != "skipped":
            followed.add(path)
    return tuple(_Watched(path, entry, path in followed, _file_sig(path, follow=True) if path in followed else None)
                 for path, entry in entries.items())


def _copy(payload: dict[str, Any]) -> dict[str, Any]:
    """The caller's own copy: mutating it must not reach the cached entry."""
    return {key: [dict(item) if isinstance(item, dict) else item for item in value] if isinstance(value, list) else value
            for key, value in payload.items()}


def _lookup(key: tuple[str, int], signature: bytes, agent_uid: int) -> dict[str, Any] | None:
    """The cached payload when it still holds. File stats run outside ``_CACHE_LOCK``, so the entry is kept
    or dropped only if it is still the one that was judged."""
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
    if entry is None:
        return None
    valid = (entry.agent_uid == agent_uid and entry.signature == signature and time.monotonic() < entry.expires
             and all(watched.unchanged() for watched in entry.watched))
    with _CACHE_LOCK:
        if _CACHE.get(key) is entry:
            if valid:
                _CACHE.move_to_end(key)
            else:
                del _CACHE[key]
    return _copy(entry.payload) if valid else None


def _file_sigs(paths: Iterable[Any]) -> dict[str, _FileSig]:
    return {str(path): _file_sig(str(path)) for path in paths}


def cached_context_breakdown(
    session: dict[str, Any],
    agent: Any,
    history: list[dict[str, Any]],
    compute: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """The breakdown for this session's live agent, computed only when an input changed. Call inside the
    session's profile scope: file discovery and the prompt-cache clock both read profile state. The clock is
    never cached, and no file or clock read holds the process-wide lock, so profiles do not wait on each other."""
    key = (str(session.get("session_key") or ""), id(agent))
    agent_uid = _agent_cache_uid(agent)
    signature = _signature(session, agent, history)
    if (payload := _lookup(key, signature, agent_uid)) is not None:
        if "prompt_cache" in payload:
            payload["prompt_cache"] = cache_window_payload(agent)
        return payload

    # Before the build, so a file that changes while it runs cannot be recorded as already seen.
    before = _file_sigs(context_file_watch_paths(agent))
    expires = time.monotonic() + _TTL_S
    payload = compute()
    entry = _Entry(signature, _copy(payload), _watch(before, payload.get("context_files")), expires, agent_uid)
    with _CACHE_LOCK:
        _CACHE[key] = entry
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return payload
