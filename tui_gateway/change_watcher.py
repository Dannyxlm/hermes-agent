"""Skin + config-change watcher: on-disk signatures for skin/pet/cron/sessions/platforms/
pairing/bot-relay state and the broadcast loop that pushes *.changed events. Bodies are
rebound onto server.py's globals at install time (method_ctx.bind_module)."""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import sys
import threading
import time
import weakref
from pathlib import Path
import time as _time_mod
from typing import TYPE_CHECKING, Any, Literal

from .change_notice_log import ChangeNoticeLog
from .method_ctx import HandlerRegistry, bind_module

if TYPE_CHECKING:
    _served_profile_homes: set[Path]
    _stdio_is_rpc_channel: bool

    def profile_name_for_home(home: Path) -> str | None: ...
    def _launch_home() -> Path: ...
    def _event_frame(event_type: str, session_id: str, payload: dict) -> dict: ...
    def _broadcast_global_event(event_type: str, payload: dict, *, skip: set | None = None) -> None: ...

_registry = HandlerRegistry()
_change_notice_log = ChangeNoticeLog()
_sessions_broadcast_count = itertools.count(1)
_projects_broadcast_count = itertools.count(1)

_ORIG_TIME_SLEEP = _time_mod.sleep
_WATCHER_IDLE_POLL_S = 2.0
_WATCHER_ACTIVE_POLL_S = 1.0
_SKIN_CHECK_INTERVAL_S = 2.0
_watcher_wakeup = threading.Event()


def wake_change_watcher() -> None:
    """Wake the change watcher loop immediately after an in-process state mutation."""
    _watcher_wakeup.set()


def _watch_config() -> dict:
    """Borrow the effective user snapshot on a warm hit, preserving missing-key semantics."""
    from agent.safe_worker_policy import worker_config_snapshot
    from hermes_cli import config, config_effective
    from hermes_cli.config_backend import user_config_ignored

    if worker_config_snapshot() is None and not user_config_ignored():
        path = _active_config_path()
        try:
            sig = config._load_config_cache_sig(path)[1]
        except OSError:
            return _load_cfg()
        if sig and (hit := config_effective._effective_cache_hit(str(path), sig)):
            return hit[0]
    return _load_cfg()


def resolve_skin() -> dict:
    return skin_payload(_watch_config())


def skin_payload(config: dict) -> dict:
    """The ``skin.changed`` / ``gateway.ready`` skin for ``config``'s ``display.skin`` (``{}`` when the
    skin engine fails). Pure of server state: the shared owner calls it under the profile's scope."""
    try:
        from hermes_cli.skin_engine import init_skin_from_config, get_active_skin
        init_skin_from_config(config)
        skin = get_active_skin()
        # light/dark are paired palettes: the TUI prefers the block matching terminal polarity.
        return {
            "name": skin.name, "colors": skin.colors,
            "light_colors": skin.light_colors, "dark_colors": skin.dark_colors,
            "branding": skin.branding, "banner_logo": skin.banner_logo,
            "banner_hero": skin.banner_hero, "tool_prefix": skin.tool_prefix,
            "help_header": (skin.branding or {}).get("help_header", ""),
            # Raw user CSS for the desktop GUI's <style> tag (32 KiB cap in the skin engine).
            "customCSS": skin.custom_css}
    except Exception:  # health: allow BLE001 -- moved unchanged from resolve_skin (main keeps the same handler): a broken skin file boots the default theme
        return {}


def skin_etag(payload: dict) -> str:
    """Content etag of a resolved skin payload (``""`` for an empty/failed resolution).

    ``gateway.ready.skin_etag`` and the folded handshake's ``skin_etag`` carry it, so a client that
    already holds this skin can tell it is unchanged without comparing the body.
    """
    if not payload:
        return ""
    try:
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


#: ``(home, skin signature, resolver)`` → ``(payload, etag)`` of one resolution. ``resolve_skin()`` is
#: config I/O plus the skin engine's parse, and EVERY connect asked for it; the signature is the same
#: one the watcher broadcasts on, so a name switch or a live colour edit still resolves, and a swapped
#: resolver never serves another's answer. Bounded: the key space is (homes × skin states), and a
#: stale entry is never served (the key includes the signature). The payload is shared and read-only
#: by convention — consumers serialise it.
_skin_resolution: dict[tuple, tuple[dict, str]] = {}
_skin_resolution_lock = threading.Lock()
_SKIN_RESOLUTION_MAX = 64


# The signature of a snapshot whose skin kept moving under every read: real ones carry a name and a
# non-negative mtime or None, so a watcher baseline seeded from it never matches one.
_UNSETTLED_SKIN_SIG = ("", -1.0)


def resolve_skin_snapshot() -> tuple[dict, str, tuple]:
    """``(skin, etag, signature)`` for the active skin, resolved at most once per skin signature. The
    signature is the one the skin was resolved under: a watcher baseline seeded from it matches
    exactly what the caller sent. A skin that moves between the signature and the read is read again."""
    resolver = resolve_skin
    home = str(_watcher_home())
    for _attempt in range(3):
        sig = _skin_sig()
        key = (home, sig, resolver)
        with _skin_resolution_lock:
            resolved = _skin_resolution.get(key)
            if resolved is None:
                payload = resolver()
                resolved = (payload, skin_etag(payload) if isinstance(payload, dict) else "")
                if _skin_sig() != sig:
                    continue  # the body may be newer than ``sig``: neither cache nor return the pair
                if len(_skin_resolution) >= _SKIN_RESOLUTION_MAX:
                    _skin_resolution.clear()  # homes/skins that moved away never come back to this exact sig
                _skin_resolution[key] = resolved
        return (*resolved, sig)
    # Still moving after every read: no signature matches this body. One that matches nothing makes
    # the next tick send whatever skin is current then (at worst again), even one that moved back.
    return (*resolved, _UNSETTLED_SKIN_SIG)


def resolve_skin_with_etag() -> tuple[dict, str]:
    """``(skin, etag)`` for the active skin, resolved at most once per skin signature."""
    payload, etag, _sig = resolve_skin_snapshot()
    return payload, etag


# (name, user-file mtime) of the last skin broadcast: ``skin.changed`` fires on a name
# switch OR a live color edit of the active skin, and nothing else.
_last_skin_sig: tuple[str, float | None] | None = None


def _watcher_home() -> Path:
    """Active profile home for the change watcher's signature probes."""
    override = get_hermes_home_override()
    return Path(override if isinstance(override, str) and override else _hermes_home)


def _watcher_mtime_ns(path: Path):
    """``st_mtime_ns`` of ``path``, or None when it cannot be stat'ed."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _home_mtime_ns(*parts: str):
    return _watcher_mtime_ns(_watcher_home().joinpath(*parts))


def _newest_mtime_ns(paths) -> int | None:
    """Max ``st_mtime_ns`` across ``paths`` (unstat-able ignored); None when none stat'ed."""
    return max((m for m in map(_watcher_mtime_ns, paths) if m is not None), default=None)


def _files_sig(paths) -> tuple:
    """Sorted ``(path, mtime_ns, size)`` per stat-able file in ``paths``.

    For multi-file signatures, unlike a newest-mtime max: a file added, removed or rewritten in
    the same timestamp tick as the current newest one (coarse-mtime filesystems) still moves it.
    """
    entries = []
    for path in paths:
        with contextlib.suppress(OSError):
            st = path.stat()
            entries.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(sorted(entries))


def _skin_sig() -> tuple[str, float | None]:
    """(active skin name, its user-file mtime). Built-ins have no file, so only
    their name moves; a user skin's mtime lets an in-place color edit repaint too."""
    from hermes_cli.skin_engine import configured_skin_name

    name = configured_skin_name(_watch_config())
    try:
        return name, (_watcher_home() / "skins" / f"{name}.yaml").stat().st_mtime
    except OSError:
        return name, None


# A multiplexed gateway serves other profiles' TUIs from this one watcher thread (no profile
# override): their baselines live here, keyed by home, and their repaints go to their own peers only
# (main ran one gateway per profile, so a work TUI never saw the launch home's skin).
_skin_sig_by_home: dict[str, tuple[str, float | None]] = {}
# The watcher tick and a connect's ready both take first sight of a newly served home: exactly one
# of them seeds its baseline, and that one announces it to the host tabs already open.
_skin_seed_lock = threading.Lock()


def _skin_sig_key(home: str | Path) -> str:
    """Canonical key for ``_skin_sig_by_home`` so symlinked and resolved spellings share one baseline."""
    return str(_resolve_path_cached(Path(home)))


def _seed_skin_baseline(home_str: str, sig: tuple | None = None) -> bool:
    """Record *home_str*'s skin signature (*sig*, else read now) unless one is already kept; True when
    this call seeded it."""
    if sig is None:
        sig = _under_home(home_str, _skin_sig)
    key = _skin_sig_key(home_str)
    with _skin_seed_lock:
        if key in _skin_sig_by_home:
            return False
        _skin_sig_by_home[key] = sig
        return True


def _skin_home_for(profile_id) -> str | None:
    """The profile home a peer's skin follows, or None for the launch home (the ambient scope)."""
    with contextlib.suppress(Exception):
        home = Path(str(profile_id))
        if home.is_absolute() and home.is_dir() and home.resolve() != Path(_hermes_home).resolve():
            return str(home)
    return None


def _under_home(home: str, fn):
    token = set_hermes_home_override(home)
    try:
        return fn()
    finally:
        reset_hermes_home_override(token)


def _note_skin_broadcast() -> None:
    """Sync the baseline after the /skin RPC emits so the watcher doesn't re-broadcast it."""
    global _last_skin_sig
    with contextlib.suppress(Exception):
        if home := _skin_home_for(get_hermes_home_override()):
            sig = _skin_sig()
            key = _skin_sig_key(home)
            with _skin_seed_lock:
                _skin_sig_by_home[key] = sig
        else:
            _last_skin_sig = _skin_sig()


def _skin_payload_for_profile(payload: dict, profile: str) -> dict:
    """Shallow copy of *payload* tagged with its owning *profile* (never mutates cached skins)."""
    if not isinstance(payload, dict) or not payload:
        return {}
    return {**payload, "profile": profile}


def _skin_transports() -> tuple[dict[str, list], list]:
    """Live transports for skin fan-out: the host-scoped Desktop/Webapp peers, and profile-bound peers
    by ``transport.skin_home``. Every other peer follows the launch home. Host scope wins: a Webapp
    tab whose ticket names a secondary has both, and it follows every profile."""
    with _live_transports_lock:
        targets = list(_live_transports)
    by_home: dict[str, list] = {}
    host_scoped: list = []
    for transport in targets:
        if getattr(transport, "host_scoped", False):
            host_scoped.append(transport)
        elif home := getattr(transport, "skin_home", None):
            by_home.setdefault(str(home), []).append(transport)
    return by_home, host_scoped


def _write_skin_frame(peers: list, payload: dict) -> None:
    if peers:
        frame = _event_frame("skin.changed", "", payload)
        for peer in peers:
            with contextlib.suppress(Exception):
                peer.write(frame)


def _deliver_skin(home: Path, payload: dict, transports: tuple[dict[str, list], list], launch: Path) -> None:
    """The one ``skin.changed`` fan-out for *home*'s skin, shared by ``config.set skin`` and the watcher:
    untagged to the peers that follow *home* (for the launch home, every unbound peer through the
    stdio-aware global broadcast), and tagged with its profile to host-scoped sockets."""
    by_home, host_scoped = transports
    launch_resolved = _resolve_path_cached(launch)
    target = _resolve_path_cached(home)
    if target == launch_resolved:
        skip = {peer for peers in by_home.values() for peer in peers} | set(host_scoped)
        _broadcast_global_event("skin.changed", payload, skip=skip)
    else:
        _write_skin_frame([peer for bound, peers in by_home.items()
                           if _resolve_path_cached(Path(bound)) == target for peer in peers], payload)
    if host_scoped:
        profile = _profile_name_for_watched_home(home, launch, launch_resolved)
        _write_skin_frame(host_scoped, _skin_payload_for_profile(payload, profile))


def _served_skin_roots() -> list[Path]:
    """Every home this process serves, launch home first: the gateway runner's served profiles (a
    multiplexed gateway knows them from startup, before any RPC names one) and the homes a legacy RPC
    reached (``_served_profile_homes`` fills lazily, in ``_profile_home``). Paths only, deduplicated by
    cached resolution: the watcher calls this every tick, and a profile name costs a ``Path.resolve()``."""
    runner = getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None)
    candidates = [_launch_home(), *dict(getattr(runner, "_served_profile_homes", None) or {}).values(),
                  *list(_served_profile_homes)]
    roots: list[Path] = []
    seen: set[Path] = set()
    for root in map(Path, candidates):
        if (resolved := _resolve_path_cached(root)) not in seen:
            seen.add(resolved)
            roots.append(root)
    return roots


def _off_stock(payload: dict) -> bool:
    return bool(payload) and (payload.get("name", "default") != "default"
                              or bool(str(payload.get("customCSS") or "").strip()))


def resolve_served_profile_skins(own_sig: tuple | None = None) -> dict[str, dict]:
    """Off-stock skins of every served home but the caller's own (the home this socket's
    ``gateway.ready.skin`` already carries: the launch home, or a Webapp tab's ticket profile).

    Seeds ``_skin_sig_by_home`` for every secondary home, stock ones and the caller's own included,
    so the next tick neither swallows a change landing right after ``gateway.ready`` as a first-sight
    seed nor repeats a skin this ready already carried. The caller's own home takes *own_sig*, the
    signature its ``skin`` was resolved under, and every other home the signature of the snapshot its
    listed skin came from (``resolve_skin_snapshot``). An off-stock home this call
    took first sight of (served after the open host tabs connected) goes to those tabs here: the tick
    will see no change.
    """
    own = _resolve_path_cached(_watcher_home())
    launch = _launch_home()
    launch_resolved = _resolve_path_cached(launch)
    open_tabs = _skin_transports()[1]  # this socket registers after its ready
    served: dict[str, dict] = {}
    for root in _served_skin_roots():
        resolved = _resolve_path_cached(root)
        with contextlib.suppress(Exception):
            # The launch home's baseline is _last_skin_sig.
            if resolved == own:
                first_sight = resolved != launch_resolved and _seed_skin_baseline(str(root), own_sig)
                if not first_sight:
                    continue
                payload, _etag = _under_home(str(root), resolve_skin_with_etag)
                if _off_stock(payload):
                    _deliver_skin(root, payload, ({}, open_tabs), launch)
                continue
            payload, _etag, sig = _under_home(str(root), resolve_skin_snapshot)
            first_sight = resolved != launch_resolved and _seed_skin_baseline(str(root), sig)
            if not _off_stock(payload):
                continue
            if first_sight:
                _deliver_skin(root, payload, ({}, open_tabs), launch)
            profile_name = _profile_name_for_watched_home(root, launch, launch_resolved)
            served[profile_name] = _skin_payload_for_profile(payload, profile_name)
    return served


def _broadcast_profile_skin(home: Path, payload: dict) -> None:
    """Push *payload* for *home* to live transports watching that profile (used after ``config.set skin``
    so session-less host-scoped Desktop/Webapp tabs and profile-bound TUIs repaint immediately).
    Runs inside the writing owner's scope, where ``_watcher_home()`` is that profile's home."""
    if isinstance(payload, dict) and payload:
        _deliver_skin(home, payload, _skin_transports(), _launch_home())


def _broadcast_skin_if_changed() -> None:
    """Emit ``skin.changed`` when the active skin moved, via the SAME live path as
    ``/skin`` so every surface repaints. The check is a dict lookup + one stat per home.

    Profile-bound TUIs stay isolated to their own home; host-scoped multiplexed Desktop/Webapp
    sockets receive profile-tagged ``skin.changed`` events for both the launch home and every
    served sibling profile home.
    """
    global _last_skin_sig
    transports = by_home, host_scoped = _skin_transports()
    launch = _watcher_home()
    launch_resolved = _resolve_path_cached(launch)

    with contextlib.suppress(Exception):
        sig = _skin_sig()
        if sig != _last_skin_sig:
            _last_skin_sig = sig
            _deliver_skin(launch, resolve_skin(), transports, launch)

    # Secondary homes: each profile-bound peer's, plus every served sibling for host-scoped peers.
    roots = _served_skin_roots()
    homes = [Path(home) for home in by_home] + (roots if host_scoped else [])
    secondary: dict[Path, str] = {}
    for home in homes:
        if (resolved := _resolve_path_cached(home)) != launch_resolved:
            secondary.setdefault(resolved, str(home))

    for resolved, home_str in secondary.items():
        with contextlib.suppress(Exception):
            sig = _under_home(home_str, _skin_sig)
            key = str(resolved)
            with _skin_seed_lock:
                seen = _skin_sig_by_home.get(key)
                _skin_sig_by_home[key] = sig
            if sig == seen or (seen is None and not host_scoped):
                continue  # first sight seeds: the attach's ready/describe already carried this skin
            payload = _under_home(home_str, resolve_skin)
            if seen is not None:
                _deliver_skin(Path(home_str), payload, transports, launch)
            elif _off_stock(payload):
                # First sight of a home no host tab's ready listed (served after it connected): only
                # the profile-bound peers got this skin on attach.
                _deliver_skin(Path(home_str), payload, ({}, host_scoped), launch)

    # Snapshots: connect and config.set workers seed baselines (and profiles come and go) while
    # this thread prunes, and a live walk raises on a concurrent insert.
    live_secondary_keys = {str(r) for r in secondary} | {str(_resolve_path_cached(h)) for h in roots}
    for stale in [h for h in list(_skin_sig_by_home) if h not in live_secondary_keys]:
        _skin_sig_by_home.pop(stale, None)


def _active_pet():
    """(pet, scale) when an enabled pet with an existing sheet is selected, else None."""
    enabled, pet, scale = _pet_active_selection()
    return (pet, scale) if enabled and pet is not None and pet.exists else None


def _pet_sig() -> tuple:
    """(slug, spritesheet revision, scale) of the active pet — ("off",) when none."""
    display = _watch_config().get("display") or {}
    pet_cfg = display.get("pet") if isinstance(display.get("pet"), dict) else {}
    if not pet_cfg or not is_truthy_value(pet_cfg.get("enabled"), default=False):
        return ("off",)
    try:
        if active := _active_pet():
            pet, scale = active
            return (pet.slug, _pet_sheet_revision(pet.spritesheet), scale)
    except Exception:
        pass
    return ("off",)


def _pet_changed_payload() -> dict:
    """``pet.info.meta``-shaped payload so the renderer can decide whether to refetch sprites."""
    try:
        if active := _active_pet():
            pet, scale = active
            return {"enabled": True, "slug": pet.slug, "displayName": pet.display_name,
                    "scale": scale, "spritesheetRevision": _pet_sheet_revision(pet.spritesheet)}
    except Exception:
        pass
    return {"enabled": False}


# path -> last snapshot/watermark; dropped with its kept connection on recovery or replacement.
_session_projection_cache: dict[str, Any] = {}
# path -> (store version, session-table digest). The version is the file identity plus
# ``PRAGMA data_version`` of the store's kept probe connection: it moves on every commit (and WAL
# restart) another connection makes, so the normal watch pass is one stat and one PRAGMA, and a quiet
# store is never re-read. (File timestamps and the WAL size cannot do that: they are jiffy-coarse, and
# the WAL is overwritten in place at a fixed size.) ``data_version`` restarts on a new connection, so
# dropping a probe also drops the digest cached under it.
_sessions_db_sig_cache: dict[str, tuple[object, tuple | None]] = {}
# path -> (read-only connection kept only to ask data_version, file identity it was opened on)
_store_probes: dict[str, tuple[Any, tuple[int, int]]] = {}
# While a recovery raw-copies a store its probe is closed and not reopened until this time (path -> monotonic).
_PROBE_HOLDOFF_S = 60.0
_probe_holdoff_until: dict[str, float] = {}
# path -> monotonic time of the watcher thread's last successful observation, and that thread.
_session_observed_at: dict[str, float] = {}
_change_watcher_thread: threading.Thread | None = None
_session_observation_locks: dict[str, Any] = {}
_session_observation_lock = threading.Lock()


_MTIME_FALLBACK = "mtime-fallback"
_RACY_MTIME = object()


def _session_db_content_sig(db_path: Path):
    """Share a store observation across overlapping watcher, push and list readers."""
    key = os.path.realpath(db_path)
    with _session_observation_lock:
        lock = _session_observation_locks.setdefault(key, threading.Lock())
    with lock:
        return _read_session_db_content_sig(db_path)


def _session_db_is_fresh(db_path: Path, max_age_s: float) -> bool:
    """True while the watcher thread is alive and it observed the store less than ``max_age_s`` ago.
    A dead or stalled watcher stops vouching, so readers go back to observing inline."""
    seen = _session_observed_at.get(os.path.realpath(db_path))
    thread = _change_watcher_thread
    return (seen is not None and thread is not None and thread.is_alive()
            and time.monotonic() - seen < max_age_s)


def _connect_probe(key: str):
    from hermes_cli.sqlite_safe_read import connect_tracked
    from sqlite_support import read_only_db_uri
    return connect_tracked(read_only_db_uri(Path(key)), tracking_path=Path(key), uri=True, timeout=0.05,
                               check_same_thread=False)


def _open_store(key: str):
    """``(connection, version)`` for the store at ``key`` (a real path). The read-only connection is
    kept per store, so a pass over a quiet store is one stat and one ``PRAGMA data_version``.
    ``version`` is None, and the connection a throwaway the caller closes, when this pass cannot trust a
    kept one: no file identity, a probe the recovery path released, or a failing PRAGMA.
    Callers hold the store's observation lock."""
    from sqlite_support import stat_db_file_identity
    identity = stat_db_file_identity(key)
    held = _store_probes.get(key)
    if held is not None and held[1] != identity:  # replaced or removed: that connection is on the old file
        _drop_store(key)
        held = None
    if identity is None or _probe_holdoff_until.get(key, 0.0) > time.monotonic():
        return _connect_probe(key), None
    if held is None:
        from hermes_cli.sqlite_safe_read import register_evictor
        held = _store_probes[key] = (_connect_probe(key), identity)
        register_evictor(key, lambda: _release_probe(key))
    try:
        return held[0], (identity, held[0].execute("PRAGMA data_version").fetchone()[0])
    except Exception:  # health: allow BLE001 -- any failure of the kept connection: this pass reads on a fresh one
        _drop_store(key)
        return _connect_probe(key), None


def _drop_store(key: str) -> None:
    _sessions_db_sig_cache.pop(key, None)
    _session_projection_cache.pop(key, None)
    held = _store_probes.pop(key, None)
    if held is not None:
        held[0].close()


def _release_probe(key: str) -> None:
    """Close the store's probe for a recovery that must raw-copy the file, and keep it closed for a while.
    Waits briefly for a pass in flight (never longer: that pass may itself be waiting on the caller)."""
    lock = _session_observation_locks.get(key)
    if lock is None or not lock.acquire(timeout=0.5):
        return
    try:
        _probe_holdoff_until[key] = time.monotonic() + _PROBE_HOLDOFF_S
        _drop_store(key)
    finally:
        lock.release()


def _note_observed(key: str) -> None:
    """Only the watcher thread's own observations vouch for a store: a request's inline read says
    nothing about a store the watcher does not visit."""
    if threading.current_thread() is _change_watcher_thread:
        _session_observed_at[key] = time.monotonic()


def _read_session_db_content_sig(db_path: Path):
    """Digest list/transcript-relevant session rows, excluding unrelated tables.

    ``gateway_heartbeats`` shares state.db and writes every minute. Using the
    database mtime directly therefore emits sessions.changed while no session
    changed (#98005). Cache behind the store version, then consume the bounded
    projection journal. Legacy stores and retention gaps safely use full rows.
    """
    # One entry per real file: the watcher, list reads and the push worker spell homes differently.
    cache_key = os.path.realpath(db_path)
    cached = _sessions_db_sig_cache.get(cache_key)
    if not db_path.exists():
        _drop_store(cache_key)
        _note_observed(cache_key)
        return None
    conn = None
    try:
        # The version is sampled BEFORE the rows are read: a commit landing in between is read now and
        # moves the version again on the next pass (one extra read), never the other way round.
        conn, version = _open_store(cache_key)
        if version is not None and cached is not None and cached[0] == version:
            _note_observed(cache_key)
            return cached[1]
        from persistence_assembly import session_file_reads
        reader = session_file_reads(conn)
        with reader.projection_snapshot(_session_projection_cache.get(cache_key) if cached is not None else None) as snapshot:
            observation, observed, removed, available = snapshot
            if observation is None:
                # Foreign/transient schema: retain the wake-up signal rather than silently freeze.
                signature = (_MTIME_FALLBACK, _newest_mtime_ns((db_path, db_path.with_name(f"{db_path.name}-wal"))))
            else:
                signature = observation.signature
                if "id" in observation.fields and (removed is None or observed or removed):
                    from tui_gateway import session_change_cursor
                    from tui_gateway.change_notice_log import read_store_revisions_from_conn
                    list_rev, struct_rev, schema_cookie = read_store_revisions_from_conn(conn)
                    session_change_cursor.observe(
                        db_path, observation.fields, observed, removed_ids=removed, journal_seq=observation.through,
                        delegate_ids=lambda ids: reader.delegate_session_ids(ids, available),
                        list_revision=list_rev, structure_revision=struct_rev,
                        store_schema_cookie=schema_cookie)
        if version is not None and observation is not None:
            _session_projection_cache[cache_key] = observation
    except Exception:
        _drop_store(cache_key)  # never keep a connection that failed mid-read
        # A busy/locked read after a good one keeps the last digest and leaves the cached version
        # stale so the next pass re-reads: digest -> mtime -> digest would broadcast twice.
        if cached is not None and cached[1] is not None and cached[1][0] != _MTIME_FALLBACK:
            return cached[1]
        return (_MTIME_FALLBACK, _newest_mtime_ns((db_path, db_path.with_name(f"{db_path.name}-wal"))))
    finally:
        kept = _store_probes.get(cache_key)
        if conn is not None and (kept is None or kept[0] is not conn):
            conn.close()  # not the kept connection: a throwaway (no file identity) or one just dropped

    _note_observed(cache_key)
    if version is not None:
        _sessions_db_sig_cache[cache_key] = (version, signature)
    return signature


def _settled_mtime(mtime):
    """``mtime`` when it is old enough to trust as a cache key, else a never-matching sentinel."""
    from utils import mtime_is_racy  # function-local: bodies are rebound onto server.py's globals
    if mtime is None or mtime_is_racy(mtime):
        return _RACY_MTIME
    return mtime


def _db_identity(db_path: Path):
    """The database file's ``(st_dev, st_ino)``, None when it is gone: a store swapped in by rename is a
    different cache key even when its mtime matches."""
    try:
        info = db_path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _db_content_sig(db_path: Path, cache: dict, read, *, fallback=lambda mtime: None):
    """``read(db_path, mtime)``, cached behind the DB's identity and DB/WAL mtime so a watch pass stays stat-only
    until another process commits or replaces the file. ``read`` returns ``(signature, is_fallback)``. A failed
    read after a good answer keeps it and leaves the cached stamp stale so the next pass re-reads (answer ->
    fallback -> answer would broadcast twice); otherwise the answer is ``fallback(mtime)``."""
    identity = _db_identity(db_path)
    mtime = _newest_mtime_ns((db_path, db_path.with_name(f"{db_path.name}-wal")))
    cache_key = str(db_path)
    cached = cache.get(cache_key)
    if cached is not None and cached[0] == (identity, mtime):
        return cached[1]
    if identity is None:
        cache[cache_key] = ((identity, mtime), None, True)
        return None
    # Judge the tick before reading: a same-tick commit may be absent from the
    # read's snapshot even if the timestamp has settled by the time it returns.
    settled = _settled_mtime(mtime)
    try:
        signature, is_fallback = read(db_path, mtime)
    except Exception:  # health: allow BLE001 -- any failed read (busy, locked, foreign schema) falls back like a busy one
        if cached is not None and not cached[2]:
            return cached[1]
        signature, is_fallback = fallback(mtime), True
    cache[cache_key] = ((identity, settled), signature, is_fallback)
    return signature

def _watched_homes() -> tuple[Path, ...]:
    """The watcher home and every sibling profile home this gateway serves."""
    return (_watcher_home(), *_served_profile_homes)


_RESOLVED_PATHS_MAX = 256
_resolved_paths_cache: dict[str, Path] = {}
_watched_homes_cache: tuple[tuple, dict[str, Path]] | None = None


def _resolve_path_cached(path: Path) -> Path:
    """Resolve *path* once per raw path string (bounded cache). Profile homes and SQLite store
    paths are stable across 0.5 s watcher ticks; uncached ``Path.resolve()`` accounted for ~14%
    of active gateway CPU on multi-profile hosts (#165013)."""
    key = str(path)
    cached = _resolved_paths_cache.get(key)
    if cached is not None:
        return cached
    resolved = path.resolve()
    if len(_resolved_paths_cache) >= _RESOLVED_PATHS_MAX:
        _resolved_paths_cache.clear()
    _resolved_paths_cache[key] = resolved
    return resolved


def _profile_name_for_watched_home(home: Path, launch_home: Path, launch_resolved: Path | None = None) -> str:
    """Canonical profile id for one watched home (``'default'`` for the launch home unless
    it is itself a named profile directory under ``profiles/<name>``)."""
    name = profile_name_for_home(home)
    if name:
        return name
    with contextlib.suppress(OSError):
        target = _resolve_path_cached(launch_home) if launch_resolved is None else launch_resolved
        if _resolve_path_cached(home) == target:
            return "default"
    return home.name or "default"


def _watched_profile_homes() -> dict[str, Path]:
    """``{profile_name: home_path}`` across the launch home and served sibling homes, cached
    while the launch home and served-profile set are unchanged."""
    global _watched_homes_cache
    launch = _watcher_home()
    served_snapshot = tuple(sorted(_served_profile_homes, key=str))
    cache_key = (str(launch), tuple(map(str, served_snapshot)), profile_name_for_home)
    cached = _watched_homes_cache
    if cached is not None and cached[0] == cache_key:
        return dict(cached[1])
    launch_resolved = _resolve_path_cached(launch)
    homes: dict[str, Path] = {_profile_name_for_watched_home(launch, launch, launch_resolved): launch}
    seen_resolved = {launch_resolved}
    for root in served_snapshot:
        resolved = _resolve_path_cached(root)
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        name = _profile_name_for_watched_home(root, launch, launch_resolved)
        homes.setdefault(name, root)
    _watched_homes_cache = (cache_key, homes)
    return dict(homes)


def _reset_change_notice_state() -> None:
    """Reset per-profile change-notice sequence counters and watcher caches (test isolation)."""
    global _watched_homes_cache
    _change_notice_log.reset()
    _project_observations.clear()
    _change_backoff.clear()
    _resolved_paths_cache.clear()
    _watched_homes_cache = None
    _drop_all_room_probes()
    _room_store_sig_cache.clear()
    with _room_subscribers_lock:
        _room_subscribers.clear()


_watch_hub = None


def _dirty_stores(group: str, paths: set[Path]) -> set[Path]:
    # Requests and push workers always take a live sample. Only the watcher
    # consumes hints, and each signature still retries failed/busy reads.
    if _watch_hub is None or threading.current_thread() is not _change_watcher_thread:
        return paths
    return _watch_hub.poll(group, paths)


def _sessions_sig():
    """Per-profile session-table signatures across the active and served profile stores.

    Messaging-gateway turns and cron runs are written by other processes that
    never touch this gateway's transports, so their session rows are the shared
    change signal. Hashing only those rows avoids false Desktop refreshes from
    unrelated state.db writes such as gateway heartbeats.
    """
    from persistence_assembly import profile_scope, store_location
    from tui_gateway.change_notice_log import ProfileSessionSig

    sigs: dict[str, ProfileSessionSig] = {}
    stores = {name: store_location(profile_scope(home=root))
              for name, root in _watched_profile_homes().items()}
    dirty = _dirty_stores("sessions", {path for path in stores.values() if path is not None})
    for profile, location in stores.items():
        db_identity = content_sig = None
        if location is not None:
            key = str(_resolve_path_cached(location))
            cached = _sessions_db_sig_cache.get(key)
            if location not in dirty and cached and (held := _store_probes.get(key)):
                db_identity, content_sig = held[1], cached[1]
                _note_observed(key)
            else:
                db_identity = _db_identity(location)
                content_sig = _session_db_content_sig(location)
        sigs[profile] = ProfileSessionSig(
            db_path=location,
            db_identity=db_identity,
            sig=content_sig,
        )
    return sigs


def _seed_sessions_fingerprints(sigs: dict) -> None:
    """Populate initial row fingerprints once at watcher seed so the first post-boot write
    attributes exact changed ``session_id``s without scanning on idle or heartbeat ticks."""
    from tui_gateway.change_notice_log import seed_session_baseline

    for entry in sigs.values():
        seed_session_baseline(entry)


def _sessions_changed_payload(before: dict, after: dict) -> dict | None:
    """Profile- and chat-scoped ``sessions.changed`` payload: names only the profile(s) whose
    signature moved, assigns monotonic per-profile ``seq`` numbers, and carries changed/deleted
    ``session_id``s (or ``full_refresh: true`` when rows cannot be attributed individually)."""
    from tui_gateway.change_notice_log import diff_profile_sessions
    from tui_gateway.event_replay import replay_epoch

    changes: list[dict] = []
    for profile in sorted(before.keys() | after.keys()):
        prev = before.get(profile)
        curr = after.get(profile)
        if prev == curr:
            if prev is not None and curr is not None:
                curr.inherit_baseline(prev)
            continue
        if prev is None and curr is not None and curr.sig is None:
            curr.fingerprints = {}
            continue
        delta = diff_profile_sessions(profile, prev, curr, _change_notice_log)
        if delta is not None:
            changes.append(delta)
    if not changes:
        return None
    payload: dict = {
        "profiles": [entry["profile"] for entry in changes],
        "changes": changes,
        "broadcast_id": f"{replay_epoch()}:{next(_sessions_broadcast_count)}",
    }
    if all(entry["full_refresh"] for entry in changes):
        payload["full_refresh"] = True
    return payload


# The watcher is the sole poller. Retain one observation per currently watched
# directory, never a DB handle. A probe generation change means data_version reset.
_project_observations: dict[Path, tuple] = {}


def _projects_sig():
    """Per-profile signature of every projects store the watcher cares about.

    Profiles on one host share ``<host_root>/projects.db`` (the CLI and other windows write it
    directly), so a change there names every profile of that host. Each sibling profile's legacy
    pre-shared ``projects.db`` is still watched when present, so an old writer keeps refreshing
    the one profile it belongs to until its data is migrated.

    A reader-created empty WAL and a passive checkpoint need no tree refresh.
    A writer reusing a WAL frame within the same timestamp tick does."""
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    from hermes_constants import profile_layout_root

    homes = _watched_profile_homes()
    watch_dirs: set[Path] = set()
    for home in homes.values():
        root = profile_layout_root(home)
        watch_dirs.add(root)
        if home != root:
            watch_dirs.add(home)

    dirty = _dirty_stores("projects", {root / "projects.db" for root in watch_dirs})
    observed: dict[Path, tuple] = {}
    dir_sigs: dict[Path, tuple] = {}
    for root in watch_dirs:
        db = root / "projects.db"
        previous = _project_observations.get(root)
        if db not in dirty and previous and previous[0] is not None:
            observed[root] = previous
            dir_sigs[root] = (root, previous[0][0], previous[2])
            continue
        version = None
        # During creation the file may not even have its SQLite header yet.
        with contextlib.suppress(OSError):
            if db.stat().st_size >= 100:
                version = sqlite_data_version_token(db)
        old, files, revision = _project_observations.get(root, (None, (), 0))
        if version is None or version != old:
            paths = [db]
            wal = root / "projects.db-wal"
            with contextlib.suppress(OSError):
                if wal.stat().st_size:
                    paths.append(wal)
            current = _files_sig(paths)
            if not current:
                continue
            # Compare data_version only on the same probe. On turnover or an
            # unavailable probe, keep the stat fallback and avoid refresh loops.
            comparable = version is not None and old is not None and version[:2] == old[:2]
            if comparable or current != files:
                revision += 1
            files = current
        observed[root] = (version, files, revision)
        dir_sigs[root] = (root, version[0] if version is not None else _db_identity(db), revision)
    _project_observations.clear()
    _project_observations.update(observed)

    sigs: dict[str, tuple] = {}
    for profile, home in homes.items():
        root = profile_layout_root(home)
        shared_sig = dir_sigs.get(root, ())
        legacy_sig = dir_sigs.get(home, ()) if home != root else ()
        combined = (shared_sig, legacy_sig)
        if any(combined):
            sigs[profile] = combined
    return sigs


def _projects_changed_payload(before: dict, after: dict) -> dict | None:
    """Profile-scoped ``projects.changed`` payload naming only the profile(s) whose ``projects.db`` moved."""
    from tui_gateway.event_replay import replay_epoch

    moved = sorted(profile for profile in (before.keys() | after.keys()) if before.get(profile) != after.get(profile))
    if not moved:
        return None
    return {
        "profiles": moved,
        "profile_seqs": {profile: _change_notice_log.next_projects_seq(profile) for profile in moved},
        "full_refresh": True,
        "broadcast_id": f"{replay_epoch()}:{next(_projects_broadcast_count)}",
    }


def _model_catalog_sig() -> tuple:
    """mtimes of each watched profile's cached model catalog manifest and of the OpenRouter list
    filtered from it. The manifest moves only when a fetch replaces it (a 304 renews a sidecar and
    leaves the file alone); the OpenRouter list is rebuilt in the background after that, so an open
    picker re-reads twice."""
    return tuple(sorted((profile, *(_watcher_mtime_ns(root / "cache" / name)
                                    for name in ("model_catalog.json", "openrouter_curated_catalog.json")))
                        for profile, root in _watched_profile_homes().items()))


def _pairing_sig():
    """Per-file stat signature of every profile's pairing ledgers (legacy ``pairing/`` and
    ``platforms/pairing/``): the gateway process writes pending codes, so the files are the only
    shared signal (a pairing request moves nothing in gateway_state.json)."""
    entries = []
    for root in _pairing_roots(_watcher_home()):
        with contextlib.suppress(OSError):
            # Only the ledgers: _rate_limits.json moves on every unauthorized DM.
            entries += [
                e for e in root.iterdir() if e.name.endswith(("-pending.json", "-approved.json"))]
    return _files_sig(entries)


# Live-profile pairing roots, cached on (home, ``profiles/`` dir mtime) with a TTL. The liveness
# probe costs ~14 stats per profile; on the 2 s tick that was the watcher's share of the idle
# profile-tree burn (#114041 §2/§3). The profile SET only moves when a dir is added or removed —
# which bumps the parent's mtime — while a marker/tombstone landing inside one is caught by the TTL.
_PAIRING_ROOTS_TTL_S = 30.0
_pairing_roots_cache: tuple[Path, int | None, float, list] | None = None


def _pairing_roots(home: Path) -> list:
    global _pairing_roots_cache
    profiles_dir = home / "profiles"
    dir_mtime, now = _watcher_mtime_ns(profiles_dir), time.monotonic()
    cached = _pairing_roots_cache
    if cached is not None and cached[0] == home and cached[1] == dir_mtime and now - cached[2] < _PAIRING_ROOTS_TTL_S:
        return cached[3]
    from hermes_constants import named_profile_is_live
    roots = [home / "pairing", home / "platforms" / "pairing"]
    with contextlib.suppress(OSError):
        for profile_dir in profiles_dir.iterdir():
            if named_profile_is_live(profile_dir):
                roots += [profile_dir / "pairing", profile_dir / "platforms" / "pairing"]
    _pairing_roots_cache = (home, dir_mtime, now, roots)
    return roots


# Newest outbox-envelope mtime EVER seen (monotone): a drain empties the outbox,
# and falling back to None would fire a spurious pending event after every drain.
_bot_relay_outbox_seen = 0


def _bot_relay_outbox_sig():
    """Newest mtime across pending bot-relay outbox envelopes (monotone). Written by the AGENT
    process, so the files are the only shared signal; the Desktop reacts with a debounced drain.

    Envelopes are written by the AGENT process (``message_agent`` → ``bots.relay.enqueue_envelope``) —
    a different process that never touches this gateway's transports — so the files are the only shared
    signal, exactly like the pairing store. See #92760, #93091.
    """
    global _bot_relay_outbox_seen
    # Local on purpose: bots.relay pulls ~55 modules (~24 ms) that importing change_watcher does not
    # load today; after the first poll this is a sys.modules lookup.
    from bots.relay import OUTBOX_DIR, relay_root
    with contextlib.suppress(OSError):
        for entry in (relay_root(_watcher_home()) / OUTBOX_DIR).iterdir():
            if entry.name.endswith(".json"):
                _bot_relay_outbox_seen = max(_bot_relay_outbox_seen, _watcher_mtime_ns(entry) or 0)
    return _bot_relay_outbox_seen or None


def _room_rows_sig(target, placement, _path, _mtime) -> tuple[dict, bool]:
    """Per live room in one store: what ``groups.log`` and ``groups.state`` read from it. ``target`` is a live
    store handle, or the ``state.db`` a read-only handle opens."""
    from gateway.hosted_room_driver import room_change_rows
    if not isinstance(target, Path):
        return room_change_rows(target, placement=placement), False
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(target) as persistence:
        return room_change_rows(persistence, placement=placement), False


_room_store_sig_cache: dict[str, tuple[object, dict | None, bool]] = {}
_room_store_probe_gen = itertools.count(1)
_room_store_probes: dict[str, tuple[Any, tuple[int, int], int]] = {}
_room_probe_holdoff_until: dict[str, float] = {}
_room_observation_locks: dict[str, Any] = {}
_room_observation_lock = threading.Lock()
# Transports that have queried hosted rooms on this process; shared by reference via bind_module.
_room_subscribers: weakref.WeakSet = weakref.WeakSet()
_room_subscribers_lock = threading.Lock()


def note_room_subscriber(transport) -> None:
    """Mark *transport* as subscribed to hosted-room updates while it remains live."""
    if transport is None:
        return
    with _room_subscribers_lock:
        _room_subscribers.add(transport)


def _has_live_room_subscribers(live: list) -> bool:
    if not live:
        return False
    with _room_subscribers_lock:
        return any(transport in _room_subscribers for transport in live)


def _room_probe_lock(key: str) -> threading.Lock:
    with _room_observation_lock:
        return _room_observation_locks.setdefault(key, threading.Lock())


def _drop_room_store(key: str) -> None:
    held = _room_store_probes.pop(key, None)
    if held is not None:
        with contextlib.suppress(Exception):
            held[0].close()


def _release_room_probe(key: str) -> None:
    lock = _room_observation_locks.get(key)
    if lock is None or not lock.acquire(timeout=0.5):
        return
    try:
        _room_probe_holdoff_until[key] = time.monotonic() + _PROBE_HOLDOFF_S
        _drop_room_store(key)
        _room_store_sig_cache.pop(key, None)
    finally:
        lock.release()


def _drop_all_room_probes() -> None:
    for key in list(_room_store_probes):
        lock = _room_probe_lock(key)
        with lock:
            _drop_room_store(key)


def _open_room_store(key: str):
    """Keep one read-only connection per room store so quiet passes run only stat + ``PRAGMA data_version``."""
    from sqlite_support import stat_db_file_identity
    identity = stat_db_file_identity(key)
    held = _room_store_probes.get(key)
    if held is not None and held[1] != identity:
        _drop_room_store(key)
        held = None
    if identity is None or _room_probe_holdoff_until.get(key, 0.0) > time.monotonic():
        return _connect_probe(key), None
    if held is None:
        from hermes_cli.sqlite_safe_read import register_evictor
        held = _room_store_probes[key] = (_connect_probe(key), identity, next(_room_store_probe_gen))
        register_evictor(key, lambda key=key: _release_room_probe(key), owner="room_watcher")
    try:
        return held[0], (held[2], identity, held[0].execute("PRAGMA data_version").fetchone()[0])
    except Exception:  # health: allow BLE001 -- any failure on kept handle falls back to a fresh read
        _drop_room_store(key)
        return _connect_probe(key), None


def _read_room_rows_on_conn(conn) -> dict:
    from gateway.hosted_room_driver import RoomChangeRows, SHOWN_TASK_STATUSES
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosted_rooms'"
    ).fetchone() is None:
        return {}
    rooms_rows = conn.execute(
        "SELECT room_id, next_seq, revision FROM hosted_rooms WHERE disbanded_at IS NULL"
    ).fetchall()
    if not rooms_rows:
        return {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosted_room_driver_tasks'"
    ).fetchone() is None:
        return {room_id: RoomChangeRows(next_seq, revision, ()) for room_id, next_seq, revision in rooms_rows}
    statuses = tuple(SHOWN_TASK_STATUSES)
    marks = ",".join("?" * len(statuses))
    query = (
        "SELECT task_id, status, execution_generation, cancel_generation "
        f"FROM hosted_room_driver_tasks WHERE room_id=? AND status IN ({marks})"
    )
    return {
        room_id: RoomChangeRows(
            next_seq,
            revision,
            tuple(sorted(tuple(r) for r in conn.execute(query, (room_id, *statuses)))),
        )
        for room_id, next_seq, revision in rooms_rows
    }


def _cached_room_rows_sig(store: Path, target, placement: Literal["profile", "shared"]) -> dict | None:
    cache_key = str(store)
    cached = _room_store_sig_cache.get(cache_key)
    if not isinstance(target, Path):
        from gateway.hosted_room_driver import room_change_rows
        from hermes_cli.sqlite_safe_read import sqlite_data_version_token
        version = None
        with contextlib.suppress(OSError):
            if store.stat().st_size >= 100:
                version = sqlite_data_version_token(store)
        if version is not None and cached is not None and cached[0] == version and not cached[2]:
            return cached[1]
        try:
            rows = room_change_rows(target, placement=placement)
        except Exception:  # health: allow BLE001 -- preserve last good rows on transient store failure
            _room_store_sig_cache.pop(cache_key, None)
            if cached is not None and not cached[2]:
                return cached[1]
            _room_store_sig_cache[cache_key] = (None, None, True)
            return None
        _room_store_sig_cache[cache_key] = (version, rows, False)
        return rows

    probe_key = os.path.realpath(store)
    with _room_probe_lock(probe_key):
        cached = _room_store_sig_cache.get(cache_key)
        if not store.exists():
            _drop_room_store(probe_key)
            _room_store_sig_cache[cache_key] = (None, None, True)
            return None
        conn = None
        try:
            conn, version = _open_room_store(probe_key)
            if version is not None and cached is not None and cached[0] == version and not cached[2]:
                return cached[1]
            rows = _read_room_rows_on_conn(conn)
        except Exception:  # health: allow BLE001 -- preserve last good rows on transient DB error
            _drop_room_store(probe_key)
            _room_store_sig_cache.pop(cache_key, None)
            if cached is not None and not cached[2]:
                return cached[1]
            _room_store_sig_cache[cache_key] = (None, None, True)
            return None
        finally:
            kept = _room_store_probes.get(probe_key)
            if conn is not None and (kept is None or kept[0] is not conn):
                conn.close()
        _room_store_sig_cache[cache_key] = (version, rows, False)
        return rows


def _groups_sig() -> dict:
    """``{room_id: signature}`` across every room store this process serves (each room service's store,
    each served home's session store, the install's shared room store) plus the status only this
    process holds: each service's ``live_status_sig`` (approvals, route states, stalls, blocked rooms) and
    member progress (``live_progress``: tool, live confirmation, progress), signed once. Key ``""`` is
    process-wide (a worker started or stopped). Cron, the CLI and other gateways append to
    these stores from their own processes, so the files are the shared signal."""
    from gateway.hosted_rooms import default_db_path
    from persistence_assembly import profile_scope, store_location
    from tui_gateway.hosted_room_service import live_room_services
    services = live_room_services()
    # Each file with how it is read: a served home's own store, the install's shared room store through the
    # active home, and each room service's store through its own handle; a store with no file is skipped.
    stores = {_resolve_path_cached(Path(path)): reader for path, reader in (
        *((location, (location, "profile"))
          for location in (store_location(profile_scope(home=root)) for root in _watched_homes())),
        (default_db_path(), (store_location(profile_scope()), "shared")),
        *((service.db_path, (service.store, service.placement)) for service in services)) if path is not None and reader[0] is not None}
    active_cache_keys = {str(s) for s in stores}
    active_probe_keys = {os.path.realpath(s) for s in stores}
    for stale_cache in set(_room_store_sig_cache) - active_cache_keys:
        _room_store_sig_cache.pop(stale_cache, None)
    for stale_probe in set(_room_store_probes) - active_probe_keys:
        with _room_probe_lock(stale_probe):
            _drop_room_store(stale_probe)
    rooms: dict[str, list] = {}
    dirty = _dirty_stores("rooms", set(stores))
    for store, (target, placement) in stores.items():
        cached = _room_store_sig_cache.get(str(store))
        rows = (cached[1] if store not in dirty and cached and cached[0] is not None and not cached[2]
                else _cached_room_rows_sig(store, target, placement))
        for room_id, part in (rows or {}).items():
            rooms.setdefault(room_id, []).append((str(store), part))
    for service in services:
        with contextlib.suppress(Exception):  # health: allow BLE001 -- one broken service must not blind the rest
            for room_id, part in service.live_status_sig().items():
                rooms.setdefault(room_id, []).append(("live", part))
    # Member progress is one process-wide map that every service's status reads: signed once.
    from tui_gateway.hosted_room_member_activity import live_progress
    for room_id, *progress in live_progress():
        rooms.setdefault(room_id, []).append(("progress", *progress))
    # Each part starts with its kind and a key unique within the room (store path, "live", "progress" + task):
    # plain tuple order, no repr per part per tick.
    return {room_id: tuple(sorted(parts)) for room_id, parts in rooms.items()}


_groups_woken_heads: dict[str, dict] = {}


def _wake_room_drivers() -> None:
    """Wake the room service whose store holds a room whose log grew, so a post another process appended
    (a cron job, the CLI) is answered now instead of at the driver's 5 s idle poll. Only ``next_seq``
    counts: task and status moves are the driver's own. Its own appends wake it once more (one empty
    pass, at most one per watch tick); ``wakeup`` only sets an event. Reads the store signatures the
    groups watch already cached: no store access of its own."""
    from tui_gateway.hosted_room_service import live_room_services
    services = live_room_services()
    if not services:
        return
    # An empty store is kept as {}: the first room another process creates there is a move, which an
    # idle driver (backed off toward a minute) must see now. A store first seen is the baseline.
    heads = {store: {room_id: part.next_seq for room_id, part in (rows or {}).items()}
             for store, (_mtime, rows, _fallback) in _room_store_sig_cache.items()}
    moved = {store for store, rooms in heads.items() if _groups_woken_heads.get(store, rooms) != rooms}
    _groups_woken_heads.clear()
    _groups_woken_heads.update(heads)
    for service in services:
        with contextlib.suppress(Exception):  # health: allow BLE001 -- a stopped service must not stop the watcher
            if str(_resolve_path_cached(Path(service.db_path))) in moved:
                service.wakeup()


# One ``groups.changed`` frame goes to every socket a window holds open to this process; its id (this process's
# replay epoch, the token gateway.ready already carries, + a counter) tells a view that a copy is one it already
# read for, and nothing else.
_groups_broadcast_count = itertools.count(1)


def _groups_changed_payload(before: dict, after: dict) -> dict:
    """``{"room_ids": [...]}``: the rooms whose log or status moved since the last broadcast, so an open
    view of another room does not re-read. No ``room_ids`` (every view refreshes) when process-wide state
    moved. ``broadcast_id`` names this one broadcast, unique per process lifetime."""
    moved = {room_id for room_id in before.keys() | after.keys() if before.get(room_id) != after.get(room_id)}
    scope = {} if "" in moved else {"room_ids": sorted(moved)}
    from tui_gateway.event_replay import replay_epoch
    return {**scope, "broadcast_id": f"{replay_epoch()}:{next(_groups_broadcast_count)}"}


def _platforms_sig():
    """What the Messaging page lists moved (:func:`hermes_cli.catalog_platform_listing.platform_list_signature`;
    the dashboard polls the same digest)."""
    from hermes_cli.catalog_platform_listing import platform_list_signature
    return platform_list_signature(_watcher_home())


def _skills_sig():
    """The skill roots' stat signature for every scope a session resolved commands in (each profile
    home and session repo, not only the launch one: ``agent.skill_commands.published_scopes_signature``):
    a skill installed or removed from another terminal (``hermes skills install``, a dropped SKILL.md,
    nested under a category) moves it, and attached clients refetch ``commands.catalog`` from this
    gateway instead of rescanning disk."""
    from agent.skill_commands import published_scopes_signature
    return published_scopes_signature()


def _skills_changed_payload(before, after) -> dict | None:
    """Emit ``{}`` only when a scope's skill signature moved: an already-observed scope against the
    previous poll, a newly watched scope against the baseline its command map was published at.

    Opening a session in a new profile or repo publishes a new scope row (and LRU eviction drops
    an old one) without any skill changing on disk; treating scope-set churn as a change made
    every conversation switch broadcast ``skills.changed`` to every connected client.
    """
    if not isinstance(before, tuple) or not isinstance(after, tuple):
        return {}
    try:
        before_map = {(home, project): sig for home, project, sig in before}
        after_map = {(home, project): sig for home, project, sig in after}
    except (TypeError, ValueError):
        return {}
    for scope, sig in after_map.items():
        if scope in before_map:
            if before_map[scope] != sig:
                return {}
        elif scope[0] and _new_scope_moved_since_publish(scope, sig):
            return {}
    return None


def _new_scope_moved_since_publish(scope, sig) -> bool:
    """A scope new to the watcher compares against the baseline its command map was published at:
    a skill installed between a client's catalog fetch and the watcher's first sighting of that
    scope would otherwise be absorbed into the seed signature and never reach the client."""
    try:
        from agent.skill_commands import published_scope_baseline_differs
        return published_scope_baseline_differs(scope[0], scope[1], sig)
    except Exception:  # health: allow BLE001 -- a failed baseline lookup degrades to the old seed-silently behavior
        return False


# event → (check interval, signature fn, payload fn). Signatures are stat-cheap; the interval
# keeps pricier probes (pet resolves the sheet off disk) off the 0.5s tick. cron/jobs.json
# moves on edits AND scheduler ticks; gateway_state.json is where the messaging gateway
# persists platform connect/disconnect/health (the Messaging page's status signal).
_CHANGE_WATCHES: dict[str, tuple[float, Any, Any] | tuple[float, Any, Any, Any]] = {
    "pet.changed": (2.0, _pet_sig, _pet_changed_payload),
    "cron.changed": (1.0, lambda: _home_mtime_ns("cron", "jobs.json"), dict),
    "sessions.changed": (1.0, _sessions_sig, dict, _sessions_changed_payload),
    # Projects created/switched by CLI or agent tooling write projects.db without any
    # state.db movement, so sessions.changed never fires and the desktop Projects
    # sidebar goes stale until a manual refresh (#56757).
    "platforms.changed": (2.0, _platforms_sig, dict),
    "projects.changed": (2.0, _projects_sig, dict, _projects_changed_payload),
    "pairing.changed": (2.0, _pairing_sig, dict),
    "skills.changed": (5.0, _skills_sig, dict, _skills_changed_payload),
    # A stale /model open revalidates the manifest off-thread; an open picker re-reads model.options on this.
    "model_catalog.changed": (2.0, _model_catalog_sig, dict),
    # 1s so a queued DM envelope reaches the Desktop's push-triggered drain fast.
    "bot_relay.outbox.pending": (1.0, _bot_relay_outbox_sig, dict),
    # An open room view re-reads its log delta + status on this; its slow poll is only the backstop.
    # Its payload names what moved: an optional 4th slot, ``fn(previous broadcast signature, current one)``.
    "groups.changed": (0.5, _groups_sig, dict, _groups_changed_payload)}

# state.db moves on every append of a streaming turn and gateway_state.json on
# in-flight bookkeeping; the floor coalesces bursts to one broadcast per window,
# trailing edge included (a floored change keeps its old signature, re-fires later).
_CHANGE_BROADCAST_FLOOR_S = {"sessions.changed": 2.0, "platforms.changed": 5.0, "groups.changed": 1.0}

# Duty-cycle guard + idle backoff for live monotonic polls (#163930, #165447). A slow signature
# probe (e.g. walking many profile skill trees) must rest at least ``elapsed * factor`` (capped at
# ``_MAX_PROBE_BACKOFF_S``) after completion instead of spinning back-to-back on every 0.5 s tick.
_PROBE_COST_BACKOFF_FACTOR = 20.0
_MAX_PROBE_BACKOFF_S = 60.0
_IDLE_BACKOFF_MAX_S: dict[str, float] = {"skills.changed": 30.0}

_change_sigs: dict[str, Any] = {}
_change_checked_at: dict[str, float] = {}
_change_broadcast_at: dict[str, float] = {}
_change_backoff: dict[str, float] = {}


def _update_probe_backoff(event: str, base_interval: float, elapsed: float, *, changed: bool) -> None:
    """Compute the next live-poll delay after a probe finishes: cost-aware duty-cycle cap plus
    gentle exponential idle backoff for directory-walking watches."""
    idle_cap = _IDLE_BACKOFF_MAX_S.get(event)
    if idle_cap is None:
        _change_backoff[event] = base_interval
        return
    cost_floor = min(max(0.0, elapsed) * _PROBE_COST_BACKOFF_FACTOR, _MAX_PROBE_BACKOFF_S)
    if not changed:
        prev = _change_backoff.get(event, base_interval)
        idle_next = min(max(base_interval, prev) * 2.0, idle_cap)
    else:
        idle_next = base_interval
    _change_backoff[event] = max(base_interval, cost_floor, idle_next)


def _due_watch_interval(event: str, interval: float) -> float:
    if event not in _change_checked_at:
        return interval
    return max(interval, _change_backoff.get(event, interval))


def _changed_listing_homes(event: str, before: dict, after: dict) -> list[Path | None]:
    """Narrow only when the same stores still serve the same names.

    The notification can omit a delta or even be suppressed. Use the two
    observations themselves so a quiet change still retires its cache.
    """
    if before.keys() != after.keys():
        return [None]
    homes = []
    for name, current in after.items():
        old = before[name]
        if old == current:
            continue
        if event == "sessions.changed":
            if (current.db_path is None or current.db_identity is None or current.sig is None
                    or old.db_path != current.db_path or old.db_identity != current.db_identity):
                return [None]
            homes.append(current.db_path.parent)
        else:
            if old[:2] != current[:2] or current[1] is None:
                return [None]
            homes.append(current[0])
    return homes or [None]


def _invalidate_listing_caches(event: str, before, after) -> None:
    if event not in ("sessions.changed", "projects.changed"):
        return
    try:
        homes = _changed_listing_homes(event, before, after)
    except (AttributeError, IndexError, TypeError, ValueError):
        homes = [None]
    for home in homes:
        if event == "sessions.changed":
            with contextlib.suppress(Exception):
                from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
                invalidate_profile_cache(home)
            with contextlib.suppress(Exception):
                from tui_gateway.mobile_history_cache import history_pages
                history_pages.invalidate(home)
        else:
            with contextlib.suppress(Exception):
                from hermes_cli.web_routers.profile_sessions_cache import invalidate_projects_tree_cache
                invalidate_projects_tree_cache(home)


def _process_watch_event(event: str, interval: float, sig_fn, payload_fn, diff_fn, *, clock,
                         publish: bool = True) -> None:
    """Evaluate one due change watch, update backoff/timestamps, and broadcast if changed.
    *clock* returns the current monotonic time (the probe's cost is ``finish - start``). Without
    *publish* (no UI client) the signature still advances but nothing is broadcast."""
    started = clock()
    try:
        sig = sig_fn()
    except Exception:  # health: allow BLE001 -- a failing signature probe must never kill the shared change-watcher thread or skip sibling watches
        finished = clock()
        _change_checked_at[event] = finished
        _update_probe_backoff(event, interval, finished - started, changed=False)
        return
    finished = clock()
    elapsed = max(0.0, finished - started)
    _change_checked_at[event] = finished

    def _finish(changed: bool) -> None:
        _update_probe_backoff(event, interval, elapsed, changed=changed)

    if event not in _change_sigs:
        if event == "sessions.changed" and isinstance(sig, dict):
            with contextlib.suppress(Exception):  # health: allow BLE001 -- seeding is best-effort; a failed seed falls back to full_refresh on the next move
                _seed_sessions_fingerprints(sig)
        _change_sigs[event] = sig
        _finish(changed=True)
        return
    if sig == _change_sigs[event]:
        _finish(changed=False)
        return
    floor = _CHANGE_BROADCAST_FLOOR_S.get(event, 0.0)
    if floor and finished - _change_broadcast_at.get(event, -floor) < floor:
        _finish(changed=True)
        return  # floored: old signature stays so it re-fires when the window opens
    before = _change_sigs[event]
    try:
        payload = diff_fn(before, sig) if diff_fn is not None else payload_fn()
    except Exception:  # health: allow BLE001 -- a failing payload builder must never kill the shared change-watcher thread; leave sig unconsumed so the next tick retries
        _finish(changed=True)
        return
    _change_sigs[event] = sig
    _invalidate_listing_caches(event, before, sig)
    if payload is None:
        _finish(changed=False)
        return
    _finish(changed=True)
    _change_broadcast_at[event] = finished
    if event == "skills.changed":
        from tui_gateway.command_discovery import note_skills_changed
        from tools.skills_tool import clear_skills_cache
        clear_skills_cache()
        note_skills_changed()
    if publish:
        with contextlib.suppress(Exception):
            _broadcast_global_event(event, payload)


def _clear_room_watch_state() -> None:
    if _room_store_probes or _room_store_sig_cache:
        _drop_all_room_probes()
        _room_store_sig_cache.clear()


def _broadcast_watched_changes(now: float | None = None) -> None:
    """One pass: recompute due signatures, broadcast events whose signature moved.
    First sighting seeds silently so a gateway boot never fires a refresh storm. *now* pins the
    clock for the whole pass (same due/backoff rules as the live ``time.monotonic()`` loop)."""
    from tui_gateway import session_change_cursor
    # Approval state belongs to the gateway owner even with no TUI transports.
    with contextlib.suppress(Exception):  # health: allow BLE001 -- a failed poll must never end the watcher thread
        _push_approval_mode_changes()
    with _live_transports_lock:
        live = list(_live_transports)
    # Durable Inbox push owns its leased-store refresh. Without a UI client, only the
    # room driver can use a watch tick: it wakes on posts from another process.
    publishing = bool(live) or _stdio_is_rpc_channel
    if not publishing:
        from tui_gateway.hosted_room_service import live_room_services
        if not live_room_services():
            _clear_room_watch_state()
            session_change_cursor.pump(_send_session_cursor_frames, live, now)
            return
    clock = time.monotonic if now is None else (lambda: now)
    for event, (interval, sig_fn, payload_fn, *diff_slot) in _CHANGE_WATCHES.items():
        if not publishing and event != "groups.changed":
            continue
        if event == "groups.changed" and not _stdio_is_rpc_channel:
            from tui_gateway.hosted_room_service import live_room_services
            if not live_room_services() and not _has_live_room_subscribers(live):
                _clear_room_watch_state()
                continue
        if event == "sessions.changed":
            interval = session_change_cursor.watch_interval(interval)
        check_now = clock()
        due_interval = _due_watch_interval(event, interval)
        if check_now - _change_checked_at.get(event, -due_interval) < due_interval:
            continue
        _process_watch_event(
            event, interval, sig_fn, payload_fn, diff_slot[0] if diff_slot else None, clock=clock,
            publish=publishing,
        )
    with _live_transports_lock:
        live = list(_live_transports)
    session_change_cursor.pump(_send_session_cursor_frames, live, now)


def _send_session_cursor_frames(targets: list, payload: dict) -> None:
    """One per-scope ``sessions.changed`` cursor frame to every cursor-aware client."""
    frame = _event_frame("sessions.changed", "", payload)
    for transport in targets:
        try:
            transport.write(frame)
        except Exception:  # one wedged peer must not stall the rest; disconnect teardown unregisters it
            logger.debug("sessions.changed cursor frame write failed", exc_info=True)


def _push_approval_mode_changes() -> None:
    """A served profile's ``approvals.mode`` moved (a settings save, ``hermes config set``, a hand edit:
    any writer): the gateway owner in this process re-publishes ``session.info`` to that profile's open
    chats. One config signature read per served profile; nothing in a process that runs no owner."""
    import sys
    runner = getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None)
    if runner is None:
        return
    from gateway.session_approval_mode import poll_approval_modes
    poll_approval_modes(runner)


_watcher_start_lock = threading.Lock()
_skin_watcher_started = False


_LEASE_POLL_S = 0.5
_lease_watcher_started = threading.Event()
# profile key → last epoch broadcast or seen (in-process transitions record theirs too, so a change
# made by THIS process is not re-broadcast when its file write is noticed a tick later).
_lease_epochs: dict[str, int] = {}
_lease_mtimes: dict[str, int | None] = {}
# profile key → (env mtime, launcher.pid mtime, launcher alive): the screen's running/display
# identity. A start or stop made by another process (CLI, gateway auto-start) moves a file; a crash
# leaves both files and only flips liveness.
_runtime_marks: dict[str, tuple] = {}


def _lease_event_payload(profile_key: str, lease) -> dict:
    # Same shape and the same redaction (viewer_hash, never the raw id) as the in-process broadcast.
    from bots.desktop.lease import public_view
    return {"profile_key": profile_key, "lease": public_view(lease)}


def _watched_lease_homes() -> list[Path]:
    return [Path(_hermes_home), *_served_profile_homes]


def _mtime(path: Path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _notify_agents_of_screen_change(profile_key: str, payload: dict) -> None:
    """Stage the Bot Screen line as a per-turn note on that profile's live agents (#125830).

    The system prompt is byte-stable and only rebuilt at compaction, so a screen started or
    stopped mid-session would otherwise stay unknown to the model until then. The note rides
    the one-shot user-message channel (``_gateway_turn_context_notes``, consumed by
    ``agent/turn_context.py``), landing behind the cached prefix. Sessions may hold a fresh
    agent per turn, so the note is staged on every live session of the profile, not just one.
    ``payload`` is the just-broadcast display.status snapshot (``running``/``display`` and the
    lease's public view), already read under the profile's home override."""
    from hermes_constants import hermes_home_key
    try:
        from agent.prompt_builder import bot_screen_note
        lease_view = payload.get("lease") if isinstance(payload.get("lease"), dict) else {}
        line = bot_screen_note(bool(payload.get("running")), payload.get("display"),
                               str(lease_view.get("holder") or ""))
    except Exception:
        return
    if not line:
        return
    with _sessions_lock:
        sids = [sid for sid, sess in _sessions.items() if isinstance(sess, dict) and sess.get("agent") is not None
                and hermes_home_key(sess.get("profile_home") or get_process_hermes_home()) == profile_key]
    for sid in sids:
        agent = _sessions[sid]["agent"]
        try:
            prior = getattr(agent, "_gateway_turn_context_notes", "") or ""
            agent._gateway_turn_context_notes = f"{prior}\n\n{line}" if prior else line
        except Exception:
            logger.debug("could not stage Bot Screen note on session %s", sid, exc_info=True)


def _poll_runtime_files() -> None:
    """Broadcast ``display.status`` when a home's screen started/stopped outside this process — a
    file move (start/stop by the CLI or gateway) or the launcher dying without touching its files
    (Xvnc crash: env and launcher.pid stay put, only the pid stops being live)."""
    from hermes_constants import hermes_home_key, reset_hermes_home_override, set_hermes_home_override
    from bots.desktop import runtime as _bd_runtime
    for home in _watched_lease_homes():
        key = hermes_home_key(home)
        sd = home / "bot-desktop"
        token = set_hermes_home_override(home)
        try:
            mark = (_mtime(sd / "env"), _mtime(sd / "launcher.pid"), _bd_runtime._launcher_pid() is not None)
            first = key not in _runtime_marks
            if _runtime_marks.get(key) == mark:
                continue
            _runtime_marks[key] = mark
            if first:  # seeding: display.status carries the current state
                continue
            payload = _display_snapshot()
        finally:
            reset_hermes_home_override(token)
        _broadcast_global_event("display.status", payload)
        _notify_agents_of_screen_change(key, payload)


_IDLE_CHECK_S = 30.0
_last_idle_check = 0.0


def _poll_idle_screens() -> None:
    """Every _IDLE_CHECK_S: stop screens idle past ``bot_desktop.idle_stop_minutes`` (runtime.stop_if_idle
    holds the rules). The stop moves the runtime files, so _poll_runtime_files broadcasts display.status."""
    global _last_idle_check
    if time.monotonic() - _last_idle_check < _IDLE_CHECK_S:
        return
    _last_idle_check = time.monotonic()
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from bots.desktop import runtime as _bd_runtime
    for home in _watched_lease_homes():
        token = set_hermes_home_override(home)
        try:
            _bd_runtime.stop_if_idle()
        finally:
            reset_hermes_home_override(token)


def _poll_lease_files() -> None:
    """One pass: read a home's lease only when its file mtime moved; broadcast when the epoch did."""
    from hermes_constants import hermes_home_key
    from bots.desktop import lease as _bd_lease
    for home in _watched_lease_homes():
        key = hermes_home_key(home)
        try:
            mtime = (home / "bot-desktop" / "lease.json").stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime == _lease_mtimes.get(key, 0):
            continue
        _lease_mtimes[key] = mtime
        lease = _bd_lease.get(str(home))
        if key not in _lease_epochs:  # first sighting seeds silently: display.status carries it
            _lease_epochs[key] = lease.epoch
            continue
        if lease.epoch == _lease_epochs[key]:
            continue
        _lease_epochs[key] = lease.epoch
        _broadcast_global_event("display.lease", _lease_event_payload(key, lease))


def _ensure_lease_watcher() -> None:
    """Once per process, from the first display.* call: enable the shared watcher and mark
    in-process transitions as seen so they broadcast exactly once (via the in-process listener)."""
    with _watcher_start_lock:
        if _lease_watcher_started.is_set():
            return
        _lease_watcher_started.set()
    from bots.desktop import lease as _bd_lease

    def _seen_locally(profile_key: str, lease) -> None:
        # methods_display's listener broadcasts in-process transitions; only then is the file
        # move ours to skip. Before display.status installed it, the poll below carries them.
        if _lease_listener_installed.is_set():
            _lease_epochs[profile_key] = lease.epoch
    _bd_lease.on_change(_seen_locally)

    _ensure_skin_watcher()
    wake_change_watcher()


def _poll_display_changes() -> None:
    if _lease_watcher_started.is_set():
        from hermes_cli.config_backend import ConfigBackendUnavailable
        try:
            _poll_lease_files()
            _poll_idle_screens()
            _poll_runtime_files()
        except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- a display failure must not silence session changes
            logger.debug("lease watcher poll failed", exc_info=True)


def _ensure_skin_watcher() -> None:
    """Start the process's one change watcher (named for its original skin-only duty): cheap
    on-disk signatures → broadcast events, so changes go live without client polling. Idempotent."""
    global _skin_watcher_started
    with _watcher_start_lock:
        if _skin_watcher_started:
            return
        _skin_watcher_started = True
    # Startup can warm the catalog before the first tick, which otherwise seeds silently.
    with contextlib.suppress(OSError, RuntimeError):
        _change_sigs["model_catalog.changed"] = _model_catalog_sig()
    _note_skin_broadcast()  # seed the baseline so only a real change repaints

    def _loop() -> None:
        global _watch_hub
        from hermes_cli.sqlite_safe_read import DataVersionHub
        _watch_hub = DataVersionHub()
        try:
            _watch_loop()
        finally:
            _watch_hub.close()
            _watch_hub = None

    def _watch_loop() -> None:
        last_skin_check = 0.0
        while True:
            with _live_transports_lock:
                has_clients = bool(_live_transports)
            has_rooms = False
            with contextlib.suppress(Exception):
                from tui_gateway.hosted_room_service import live_room_services
                has_rooms = bool(live_room_services())
            active = has_clients or _stdio_is_rpc_channel or has_rooms
            poll_s = _WATCHER_ACTIVE_POLL_S if active else _WATCHER_IDLE_POLL_S
            if _lease_watcher_started.is_set():
                poll_s = min(poll_s, _LEASE_POLL_S)
            if time.sleep is not _ORIG_TIME_SLEEP:
                time.sleep(poll_s)
                woken = False
            else:
                woken = _watcher_wakeup.wait(timeout=poll_s)
                _watcher_wakeup.clear()
            now_mono = time.monotonic()
            if woken or now_mono - last_skin_check >= _SKIN_CHECK_INTERVAL_S:
                last_skin_check = now_mono
                with contextlib.suppress(Exception):  # health: allow BLE001 -- the next pass re-reads every skin signature
                    _broadcast_skin_if_changed()
            _poll_display_changes()
            _broadcast_watched_changes()
            with contextlib.suppress(Exception):  # health: allow BLE001 -- the driver's own idle poll still runs
                _wake_room_drivers()
    global _change_watcher_thread
    _change_watcher_thread = threading.Thread(target=_loop, name="hermes-change-watcher", daemon=True)
    _change_watcher_thread.start()


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
