"""A profile's ``approvals.mode`` on canonical ``session.info``, pushed to its open chats when it moves.

The mode is a profile setting with many writers: a settings save, ``config.set``, ``/approvals``,
``hermes config set``, a hand edit of ``config.yaml``. Most of them run in another process, so the
config layer is the only shared signal: the change watcher polls each served profile's config
signature, re-reads the mode only when the signature moved, and re-publishes ``session.info`` only
when the mode itself changed. The owner's own write publishes at once and records the mode here, so
the watcher does not publish it a second time.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_lock = threading.Lock()
# Profile home -> (config signature the mode was read at, that mode). The signature is ``_UNREAD``
# when the mode was recorded without one (the owner's own write): the next poll reads it again.
_UNREAD = object()
_seen: dict[str, tuple[object, str]] = {}
# Profile home -> (stat_key, bounded racy-mtime rechecks remaining) so idle polls stay stat-only.
_stat_cache: dict[str, tuple[tuple[int, int, int, int, int] | None, int]] = {}


def _config_stat_key(path: Path):
    try:
        st = path.stat()
    except OSError:
        return None, None
    return st, (st.st_dev, st.st_ino, st.st_mtime_ns, getattr(st, 'st_ctime_ns', st.st_mtime_ns), st.st_size)


def profile_approval_mode(authority) -> str:
    """``manual`` / ``smart`` / ``off``: the profile's own ``approvals.mode`` (managed overlay
    included), read under the owning profile's scope. A hosted-room turn's policy is not the
    profile's setting, so it never shows here."""
    from approval.context import _get_approval_config, _normalize_approval_mode
    from gateway.session_authorities import owner_scope
    with owner_scope(authority):
        return _normalize_approval_mode(_get_approval_config().get('mode', 'manual'))


def note_approval_mode(authority, mode: str) -> None:
    """The owner wrote *mode* and publishes it itself: the next poll must not repeat it."""
    with _lock:
        _seen[str(authority.profile_id)] = (_UNREAD, mode)


def publish_approval_mode(authority) -> None:
    """Re-publish ``session.info`` to every attached chat of *authority*'s profile. Owner loop.

    The whole publish runs in the owning profile's scope: the watcher queues it as a bare loop
    callback, and a session whose agent is not built yet reads its model route from config."""
    from gateway.session_authorities import owner_scope
    from gateway.session_contract import SessionRef
    from gateway.session_local import publish_local_session_info
    with owner_scope(authority):
        for session_id, live in list(authority.sessions.items()):
            if not live.subscribers:  # a later attach reads the current mode in its snapshot
                continue
            try:
                publish_local_session_info(authority, SessionRef(authority.profile_id, session_id), live=live)
            except Exception:  # health: allow BLE001 -- one session's failed repaint must not skip the profile's others
                logger.warning('Approval mode repaint failed for %s', session_id, exc_info=True)


def poll_approval_modes(runner) -> None:
    """One change-watcher pass (its thread): for each served profile, stat-gated config check; the
    content digest runs only when stat moved (plus one bounded re-check inside the racy-mtime window),
    and the mode is published only when it changed. First sight seeds."""
    from agent.safe_worker_policy import worker_config_snapshot
    from gateway.session_authorities import serving_authorities
    from hermes_cli.config_backend import config_cache_version_or_none, supports_file_tooling
    from utils.files import file_cache_version, mtime_is_racy
    use_stat_cache = supports_file_tooling() and worker_config_snapshot() is None
    served = set()
    for authority in serving_authorities(runner):
        key = str(authority.profile_id)
        served.add(key)
        try:
            cfg_path = Path(key) / 'config.yaml'
            if not use_stat_cache:
                signature = config_cache_version_or_none(cfg_path)
                with _lock:
                    seen = _seen.get(key)
                    _stat_cache.pop(key, None)
                if seen is not None and seen[0] == signature:
                    continue
                stat_key = None
                next_rechecks = 0
            else:
                st, stat_key = _config_stat_key(cfg_path)
                with _lock:
                    seen = _seen.get(key)
                    cached_stat = _stat_cache.get(key)
                if (seen is not None and seen[0] is not _UNREAD
                        and cached_stat is not None and cached_stat[0] == stat_key):
                    if cached_stat[1] <= 0:
                        continue
                    rechecks_left: int | None = cached_stat[1] - 1
                else:
                    rechecks_left = None
                signature = file_cache_version(cfg_path, st=st, always_digest=True) if st is not None else None
                if seen is not None and seen[0] == signature:
                    with _lock:
                        _stat_cache[key] = (stat_key, 0 if rechecks_left is None else rechecks_left)
                    continue
                is_racy = st is not None and mtime_is_racy(max(st.st_mtime_ns, getattr(st, 'st_ctime_ns', st.st_mtime_ns)))
                next_rechecks = 1 if is_racy else 0
            mode = profile_approval_mode(authority)
            with _lock:
                seen = _seen.get(key)
                _seen[key] = (signature, mode)
                if use_stat_cache:
                    _stat_cache[key] = (stat_key, next_rechecks)
            if seen is None or seen[1] == mode:
                continue
            loop = getattr(authority, '_loop', None) or getattr(runner, '_gateway_loop', None)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(publish_approval_mode, authority)
        except Exception:  # health: allow BLE001 -- one profile's unreadable config must not blind the others
            logger.debug('Approval mode poll failed for %s', key, exc_info=True)
    with _lock:
        for key in set(_seen) - served:
            del _seen[key]
        for key in set(_stat_cache) - served:
            del _stat_cache[key]
