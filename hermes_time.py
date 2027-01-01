"""Timezone-aware clock for Hermes.

``now()`` returns a tz-aware datetime in the user's configured IANA timezone. Resolution order:
``HERMES_TIMEZONE`` env var, then ``timezone`` in ``~/.hermes/config.yaml``, else server-local
time. A process that loaded the gateway (``prefer_config_timezone``) asks config.yaml first. Invalid
timezone values log a warning and fall back — never crash.
"""

import locale
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from hermes_constants import get_config_path

logger = logging.getLogger(__name__)

# Cache keyed by timezone *source* identity. This process can multiplex profiles by switching
# HERMES_HOME, so one unkeyed global would leak the first profile's timezone into later
# profile-scoped work (e.g. the desktop multiplex cron ticker persisting another profile's
# ``next_run_at``). Entries are published atomically under ``_cache_lock`` as one
# ``identity -> (name, ZoneInfo | None)`` value, so racing resolvers can never publish a mixed
# identity/value pair. Config-sourced entries re-resolve when config.yaml's mtime changes (below);
# call reset_cache() after environment changes or to force an immediate re-read.
_cache_lock = threading.Lock()
_tz_cache: dict[tuple[str, str, str], tuple[str, Optional[ZoneInfo]]] = {}
# Config-sourced entries also remember the config file's mtime and when it was last checked, so a
# long-lived process (the gateway, its cron ticker) follows an edited ``timezone`` within
# ``_CONFIG_RECHECK_SECONDS`` instead of keeping the startup value until restart.
_tz_stamp: dict[tuple[str, str, str], tuple[Optional[int], float]] = {}
_CONFIG_RECHECK_SECONDS = 5.0
# Set for the life of the process by prefer_config_timezone().
_config_first = False

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
# ASCII plus surrogateescape'd bytes only: the shape of native text decoded with the wrong codec.
_ESCAPED_BYTES_RE = re.compile(r"[\x00-\x7f\udc80-\udcff]*")


# Linux CLOCK_MONOTONIC excludes suspend; Darwin's includes it, unlike Python's
# mach_absolute_time-based monotonic(). Windows QueryPerformanceCounter includes
# suspend already. Select once, so an armed deadline never changes clock domains.
_CLOCK_ID = (time.CLOCK_MONOTONIC if sys.platform == "darwin"
             else getattr(time, "CLOCK_BOOTTIME", None))


def deadline_clock() -> float:
    """Process-local expiry clock, including suspend on Linux, macOS and Windows.

    The epoch is unspecified: never persist it or compare it with time.monotonic().
    Platforms without a supported native clock use Python's monotonic clock.
    """
    if _CLOCK_ID is not None:
        return time.clock_gettime(_CLOCK_ID)
    return time.monotonic()


def _repair_surrogates(text: str, encoding: Optional[str] = None) -> str:
    """Make locale text JSON/UTF-8 safe; a no-op (same object) on valid text.

    Windows hands back zone names in the ANSI code page (``heure d'\\xe9t\\xe9``) but a UTF-8
    ``LC_CTYPE`` (UTF-8 mode, or a library flipping the process locale mid-run) decodes those
    bytes with ``surrogateescape`` into lone surrogates. Recover the bytes and decode them with
    the ANSI code page; when that is not possible, replace each surrogate with U+FFFD."""
    if text.isascii() or not _SURROGATE_RE.search(text):
        return text
    if _ESCAPED_BYTES_RE.fullmatch(text):
        try:
            return text.encode("ascii", "surrogateescape").decode(encoding or locale.getencoding())
        except (LookupError, UnicodeError):
            pass
    return _SURROGATE_RE.sub("\ufffd", text)


def safe_strftime(value: datetime, fmt: str) -> str:
    """``value.strftime(fmt)`` that never raises or returns lone surrogates over locale text.

    ``datetime.strftime`` splices ``tzname()`` into the format as UTF-8, so a zone name carrying
    surrogates (see ``_repair_surrogates``) raises ``UnicodeEncodeError`` before any string exists
    (#102910). On that failure ``%Z`` is rendered from the repaired name instead. Output for valid
    locale text is byte-identical to ``strftime`` (the system prompt must stay cache-stable)."""
    try:
        return _repair_surrogates(value.strftime(fmt))
    except UnicodeEncodeError:
        zone = _repair_surrogates(value.tzname() or "").replace("%", "%%")
        return _repair_surrogates(value.strftime(
            re.sub(r"%([%Z])", lambda m: zone if m.group(1) == "Z" else "%%", fmt)))


def _env_timezone() -> str:
    """``HERMES_TIMEZONE`` when it may speak for the active profile. Under the multiplexed
    gateway the env var can only describe the DEFAULT profile, so every routed profile must read
    its own config.yaml instead."""
    from agent.secret_scope import is_multiplex_active  # lazy: secret_scope pulls in more than a clock needs

    if is_multiplex_active():
        return ""
    return os.getenv("HERMES_TIMEZONE", "").strip()


def prefer_config_timezone(configured: object) -> None:
    """From now on config.yaml's ``timezone`` beats ``HERMES_TIMEZONE`` in this process, which stays
    the fallback while config.yaml names none. The gateway's config bridge calls this with the value
    it loaded. It is not exported: a copy in the environment outlives the next edit, here and in every
    child process. A bypass worker must not read the profile file, so it does export its snapshot's."""
    from agent.safe_worker_policy import worker_config_snapshot

    global _config_first
    zone = configured.strip() if isinstance(configured, str) else ""
    if worker_config_snapshot() is not None:
        if zone:
            os.environ["HERMES_TIMEZONE"] = zone
        return
    _config_first = True
    if zone:
        os.environ.pop("HERMES_TIMEZONE", None)


def _timezone_cache_identity() -> tuple[str, str, str]:
    """``(source, its value, env fallback)``; the fallback is only ever set for config-first reads."""
    tz_env = _env_timezone()
    if tz_env and not _config_first:
        return ("environment", tz_env, "")
    return ("config", str(get_config_path()), tz_env)


def _resolve_timezone_name() -> str:
    """Read the configured IANA timezone string (or ``""``). Does file I/O — callers cache."""
    tz_env = _env_timezone()
    if tz_env and not _config_first:
        return tz_env
    try:
        # Prefer the shared cached effective-config loader (mtime-keyed + libyaml, managed overlay
        # included so an administrator can pin ``timezone``): a direct safe_load of a large
        # config.yaml costs ~100 ms and this ran inside the FIRST system prompt build. The bare
        # parse through the config backend is the fallback when the effective loader cannot be
        # imported (any failure there lands in the outer except: no configured timezone).
        try:
            from hermes_cli.config_effective import load_user_config_effective
            cfg = load_user_config_effective(get_config_path())
        except Exception:
            from hermes_cli.config_backend import config_exists, read_config_doc
            config_path = get_config_path()
            cfg = (read_config_doc(config_path) or {}) if config_exists(config_path) else {}
        if cfg:
            tz_cfg = cfg.get("timezone", "")
            if isinstance(tz_cfg, str) and tz_cfg.strip():
                return tz_cfg.strip()
    except Exception:
        pass
    return tz_env


def _config_mtime(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _timezone_entry() -> tuple[str, Optional[ZoneInfo]]:
    """Cached ``(configured name, ZoneInfo | None)`` for the active profile.

    A config-sourced entry is re-resolved when config.yaml's mtime changes (checked at most every
    ``_CONFIG_RECHECK_SECONDS``); an environment-sourced entry never changes in-process."""
    cache_identity = _timezone_cache_identity()
    from_config = cache_identity[0] == "config"
    with _cache_lock:
        entry = _tz_cache.get(cache_identity)
        stamp = _tz_stamp.get(cache_identity)
    if entry is not None:
        if not from_config:
            return entry
        checked = time.monotonic()
        if stamp is not None and checked - stamp[1] < _CONFIG_RECHECK_SECONDS:
            return entry
        mtime = _config_mtime(cache_identity[1])
        if stamp is not None and mtime == stamp[0]:
            with _cache_lock:
                _tz_stamp[cache_identity] = (mtime, checked)
            return entry
    # Stat BEFORE reading, so a write that lands during resolution is seen on the next check.
    mtime = _config_mtime(cache_identity[1]) if from_config else None
    # Resolve outside the lock (config file I/O); first writer wins so concurrent resolvers of the
    # same identity converge on one ZoneInfo object.
    name = _resolve_timezone_name()
    tz = None
    if name:
        try:
            tz = ZoneInfo(name)
        except Exception as exc:
            logger.warning("Invalid timezone '%s': %s. Falling back to server local time.", name, exc)
    with _cache_lock:
        if entry is None:
            result = _tz_cache.setdefault(cache_identity, (name, tz))
            if result[0] != name:
                # Another first resolver won with a value read before ours; don't vouch for it with
                # our newer mtime, so the next check re-resolves.
                return result
        else:
            # Refresh after a config change: keep the existing object when nothing changed.
            result = entry if entry[0] == name else (name, tz)
            _tz_cache[cache_identity] = result
        if from_config:
            _tz_stamp[cache_identity] = (mtime, time.monotonic())
        return result


def get_timezone() -> Optional[ZoneInfo]:
    """Return the active profile's configured ZoneInfo, or None (server-local)."""
    return _timezone_entry()[1]


def get_timezone_name() -> str:
    """The active profile's configured IANA timezone string, or ``""`` (server-local). Same
    resolution and cache as :func:`get_timezone`; for handing ``TZ`` to sandboxed children."""
    return _timezone_entry()[0]


def reset_cache() -> None:
    """Clear the cached timezone so the next call re-resolves it (after config/env changes)."""
    with _cache_lock:
        _tz_cache.clear()
        _tz_stamp.clear()


def now() -> datetime:
    """Current time as a tz-aware datetime: configured zone, else server-local."""
    tz = get_timezone()
    return datetime.now(tz) if tz is not None else datetime.now().astimezone()
