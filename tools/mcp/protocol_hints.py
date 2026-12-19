"""Per-profile protocol negotiation hint cache for MCP servers under ``protocol: auto``.

Many HTTP MCP servers do not implement ``server/discover`` yet and reject it with HTTP 400 /
JSON-RPC Method Not Found before succeeding on legacy ``initialize``. Remembering that result
per ``(profile_home, server_name, endpoint)`` with a bounded TTL skips the wasted discovery
round-trip on subsequent gateway boots while still falling back to ``server/discover`` if a
cached ``legacy`` handshake ever stops working.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from hermes_constants import get_hermes_home, hermes_home_key
from utils import atomic_json_write

logger = logging.getLogger("tools.mcp.client")

_CACHE_VERSION = 1
_HINT_TTL_SECONDS = 7 * 24 * 3600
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
    return f"{server_name}|{endpoint}"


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
            raw_entries = raw.get("entries") if isinstance(raw, dict) else None
            if isinstance(raw_entries, dict):
                for key, item in raw_entries.items():
                    if (
                        isinstance(key, str)
                        and isinstance(item, dict)
                        and item.get("protocol") in _VALID_HINTS
                        and isinstance(item.get("ts"), (int, float))
                    ):
                        entries[key] = {"protocol": str(item["protocol"]), "ts": float(item["ts"])}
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
    """Return a non-expired cached protocol hint (``"legacy"`` or ``"discover"``) or ``None``."""
    key = _entry_key(server_name, config)
    if not key:
        return None
    target_home = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(target_home)
    now = time.time()
    with _lock:
        entries = _load_entries_locked(target_home, home_key)
        item = entries.get(key)
        if not item:
            return None
        if now - float(item["ts"]) > ttl_seconds:
            entries.pop(key, None)
            return None
        return str(item["protocol"])


def record_protocol_hint(
    server_name: str,
    config: Optional[Mapping[str, Any]],
    protocol: str,
    *,
    home: Optional[Path] = None,
) -> None:
    """Persist ``protocol`` hint for ``(home, server_name, endpoint)``."""
    if protocol not in _VALID_HINTS:
        return
    key = _entry_key(server_name, config)
    if not key:
        return
    target_home = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(target_home)
    now = time.time()
    with _lock:
        entries = dict(_load_entries_locked(target_home, home_key))
        entries = {
            k: v for k, v in entries.items()
            if now - float(v.get("ts", 0.0)) <= _HINT_TTL_SECONDS
        }
        entries[key] = {"protocol": protocol, "ts": now}
        _write_entries_locked(target_home, home_key, entries)


def clear_protocol_hint(
    server_name: str,
    config: Optional[Mapping[str, Any]],
    *,
    home: Optional[Path] = None,
) -> None:
    """Remove any cached protocol hint for ``(home, server_name, endpoint)``."""
    key = _entry_key(server_name, config)
    if not key:
        return
    target_home = Path(home) if home is not None else get_hermes_home()
    home_key = hermes_home_key(target_home)
    with _lock:
        entries = dict(_load_entries_locked(target_home, home_key))
        if key not in entries:
            return
        entries.pop(key, None)
        _write_entries_locked(target_home, home_key, entries)


def clear_memory_cache() -> None:
    """Reset the in-process memo (for isolated tests)."""
    with _lock:
        _mem_cache.clear()
