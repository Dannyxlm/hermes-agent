"""Per-profile protocol negotiation hint cache for MCP servers under ``protocol: auto``.

Many HTTP MCP servers do not implement ``server/discover`` yet and reject it with HTTP 400 /
JSON-RPC Method Not Found before succeeding on legacy ``initialize``. Remembering that result
per ``(profile_home, server_name, sha256(endpoint))`` with a bounded TTL skips the wasted
discovery round-trip on subsequent gateway boots while still falling back to ``server/discover``
if a cached ``legacy`` handshake ever stops working. Only a SHA-256 digest of the canonical
endpoint is written to disk so embedded URL tokens or command arguments are never persisted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from hermes_constants import get_hermes_home, hermes_home_key
from utils import atomic_json_write

logger = logging.getLogger("tools.mcp.client")

_CACHE_VERSION = 2
_HINT_TTL_SECONDS = 7 * 24 * 3600
_MAX_FUTURE_SKEW_SECONDS = 60.0
_VALID_HINTS = frozenset({"legacy", "discover"})

_lock = threading.Lock()
# profile home key -> (file mtime_ns or -1, {entry_key: {"protocol": str, "ts": float}})
_mem_cache: dict[str, tuple[int, dict[str, dict[str, Any]]]] = {}


def _endpoint_key(config: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(config, Mapping):
        return ""
    url = str(config.get("url") or "").strip()
    if url:
        return f"url:{url}"
    cmd = str(config.get("command") or "").strip()
    if cmd:
        raw_args = config.get("args")
        args = " ".join(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ""
        return f"cmd:{cmd} {args}".strip()
    return ""


def _entry_key(server_name: str, config: Optional[Mapping[str, Any]]) -> str:
    endpoint = _endpoint_key(config)
    if not server_name or not endpoint:
        return ""
    digest = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
    return f"{server_name}|{digest}"


def _is_entry_fresh(ts: float, now: float, ttl_seconds: float) -> bool:
    return math.isfinite(ts) and ts <= now + _MAX_FUTURE_SKEW_SECONDS and (now - ts) <= ttl_seconds


def _hint_file(home: Optional[Path] = None) -> Path:
    root = Path(home) if home is not None else get_hermes_home()
    return root / "cache" / "mcp_protocol_hints.json"


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _load_entries_locked(home: Path, home_key: str) -> dict[str, dict[str, Any]]:
    path = _hint_file(home)
    mtime_ns = _stat_mtime_ns(path)
    cached = _mem_cache.get(home_key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    entries: dict[str, dict[str, Any]] = {}
    if mtime_ns >= 0:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and raw.get("version") != _CACHE_VERSION:
                try:
                    path.unlink(missing_ok=True)
                    mtime_ns = -1
                except OSError:
                    logger.debug("Could not unlink legacy MCP protocol hint cache at %s", path, exc_info=True)
                raw_entries = None
            else:
                raw_entries = raw.get("entries") if isinstance(raw, dict) else None
            if isinstance(raw_entries, dict):
                for key, item in raw_entries.items():
                    if (
                        isinstance(key, str)
                        and isinstance(item, dict)
                        and item.get("protocol") in _VALID_HINTS
                        and isinstance(item.get("ts"), (int, float))
                    ):
                        ts_val = float(item["ts"])
                        if math.isfinite(ts_val):
                            entries[key] = {"protocol": str(item["protocol"]), "ts": ts_val}
        except (OSError, ValueError, TypeError):
            logger.debug("MCP protocol hint cache unreadable at %s; ignoring", path, exc_info=True)
    _mem_cache[home_key] = (mtime_ns, entries)
    return entries


def _write_entries_locked(home: Path, home_key: str, entries: dict[str, dict[str, Any]]) -> None:
    if not home.is_dir():
        return
    path = _hint_file(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, {"version": _CACHE_VERSION, "entries": entries}, indent=None)
        _mem_cache[home_key] = (_stat_mtime_ns(path), entries)
    except OSError:
        logger.debug("Failed writing MCP protocol hint cache at %s", path, exc_info=True)
        _mem_cache[home_key] = (-1, entries)


def get_protocol_hint(
    server_name: str,
    config: Optional[Mapping[str, Any]],
    *,
    home: Optional[Path] = None,
    ttl_seconds: float = _HINT_TTL_SECONDS,
) -> Optional[str]:
    """Return cached protocol hint (``legacy`` or ``discover``) if present and unexpired."""
    key = _entry_key(server_name, config)
    if not key:
        return None
    root = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(root)
    now = time.time()
    with _lock:
        entries = _load_entries_locked(root, home_key)
        item = entries.get(key)
        if not item:
            return None
        ts = float(item.get("ts", 0.0))
        if not _is_entry_fresh(ts, now, ttl_seconds):
            return None
        proto = item.get("protocol")
        return str(proto) if proto in _VALID_HINTS else None


def record_protocol_hint(
    server_name: str,
    config: Optional[Mapping[str, Any]],
    protocol: str,
    *,
    home: Optional[Path] = None,
) -> None:
    """Persist a successful negotiated protocol hint for ``(profile_home, server_name, sha256(endpoint))``."""
    if protocol not in _VALID_HINTS:
        return
    key = _entry_key(server_name, config)
    if not key:
        return
    root = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(root)
    now = time.time()
    with _lock:
        entries = dict(_load_entries_locked(root, home_key))
        entries = {
            k: v
            for k, v in entries.items()
            if _is_entry_fresh(float(v.get("ts", 0.0)), now, _HINT_TTL_SECONDS)
        }
        entries[key] = {"protocol": protocol, "ts": now}
        _write_entries_locked(root, home_key, entries)


def clear_protocol_hint(
    server_name: str,
    config: Optional[Mapping[str, Any]],
    *,
    home: Optional[Path] = None,
) -> None:
    """Remove a stale protocol hint after a cached handshake path stopped working."""
    key = _entry_key(server_name, config)
    if not key:
        return
    root = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(root)
    with _lock:
        entries = dict(_load_entries_locked(root, home_key))
        if key not in entries:
            return
        entries.pop(key, None)
        _write_entries_locked(root, home_key, entries)


def clear_memory_cache() -> None:
    """Clear in-memory protocol hint cache (intended for test isolation)."""
    with _lock:
        _mem_cache.clear()
