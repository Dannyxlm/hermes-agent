"""Gateway housekeeping chores that keep the data disk healthy: checkpoint-store pruning, stale
media-cache, expired-paste and idle-scratch cleanup, settled-result compaction and state_meta TTL
pruning in state.db, the emergency reserve, and the home-channel prompt for the low-disk auto-prune
decision (see ``hermes_cli/prune_advisor.py``).

A headless gateway on a small VPS is where a disk fills up, and its owner may never open the CLI,
so the question goes to each served profile's home channel; Desktop and Ink TUI viewers of local
sessions get it as a notice. It is posted at most once per
snooze window per profile: posting records the snooze, and ``/autoprune on|off`` ends it for good.
Runs from the housekeeping thread; the send is scheduled onto the gateway loop.
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import logging
from pathlib import Path
from threading import Thread
from typing import Any

logger = logging.getLogger(__name__)


def housekeeping_checkpoint_prune() -> None:
    """Apply the configured checkpoint retention, gated by its persisted cadence."""
    from agent.checkpoints.maintenance import auto_prune_from_config
    auto_prune_from_config()


class CheckpointPruneTick:
    """One worker at a time, without holding up the heartbeat or other chores."""

    def __init__(self, runner=None) -> None:
        self._runner = runner
        self._worker: Thread | None = None

    def __call__(self) -> None:
        # The gateway's single housekeeping loop owns this instance.
        if self._worker is not None and self._worker.is_alive():
            return
        from agent.memory_provider import spawn_context_thread

        from gateway.run_profile_reconcile import profile_scoped_chore

        prune = profile_scoped_chore(self._runner, housekeeping_checkpoint_prune)
        self._worker = spawn_context_thread(prune, name="checkpoint-prune")
        self._worker.start()


def housekeeping_media_caches() -> None:
    """Hourly media-cache prune (24h max age); spillover (None) keeps the session retention window."""
    from gateway.platforms.base import (
        cleanup_audio_cache, cleanup_document_cache, cleanup_image_cache, cleanup_screenshot_cache,
        cleanup_video_cache)
    from tools.results import cleanup_spillover_cache
    from terminal_backends.local import cleanup_terminal_temp_cache
    from bots.dm_delivery import cleanup_bot_dm_cache
    from bots.relay import cleanup_bot_relay_artifacts
    from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
    from gateway.run import _housekeeping_chore

    for cache_name, cleanup_fn in (
        ("Image", cleanup_image_cache), ("Document", cleanup_document_cache),
        ("Audio", cleanup_audio_cache), ("Video", cleanup_video_cache),
        ("Screenshot", cleanup_screenshot_cache), ("Spillover", cleanup_spillover_cache),
        ("Terminal temp", cleanup_terminal_temp_cache), ("Bot DM", cleanup_bot_dm_cache),
        ("Bot relay", cleanup_bot_relay_artifacts)):
        def _one(name=cache_name, fn=cleanup_fn):
            removed = fn(max_age_hours=None if fn is cleanup_spillover_cache else MEDIA_CACHE_MAX_AGE_HOURS)
            if removed:
                logger.info("%s cache cleanup: removed %d stale file(s)", name, removed)
        _housekeeping_chore(f"{cache_name} cache cleanup", _one)


_STATE_META_TTL_PRUNE_INTERVAL_S = 6 * 3600
_STATE_META_TTL_PRUNE_OVERDUE_S = 2 * _STATE_META_TTL_PRUNE_INTERVAL_S
_STATE_META_TTL_PRUNE_WARN_INTERVAL_S = 3600
_LAST_STATE_META_TTL_PRUNE: dict[str, float] = {}
_STATE_META_TTL_PRUNE_CURSORS: dict[str, Any] = {}
_LAST_STATE_META_TTL_OVERDUE_WARN: dict[str, float] = {}


def _state_meta_store_key(store: Any) -> str:
    scope = getattr(store, "scope", None)
    key = getattr(scope, "hermes_home_key", "") or getattr(scope, "profile_dir", "")
    return str(key) if key else str(id(store))


def _read_durable_last_state_meta_prune(store: Any) -> float:
    try:
        raw_last = store.state_meta.get("last_state_meta_ttl_prune")
        return float(raw_last) if raw_last else 0.0
    except (TypeError, ValueError):
        return 0.0


def _should_emit_overdue_warn(key: str, now: float) -> bool:
    last_warn = _LAST_STATE_META_TTL_OVERDUE_WARN.get(key, 0.0)
    if last_warn and now - last_warn < _STATE_META_TTL_PRUNE_WARN_INTERVAL_S:
        return False
    _LAST_STATE_META_TTL_OVERDUE_WARN[key] = now
    return True


def check_state_meta_ttl_prune_overdue(
    *,
    result: Any = None,
    error: BaseException | None = None,
    now: float | None = None,
    log: logging.Logger | None = None,
) -> list[str]:
    """Emit rate-limited WARNING telemetry when ``state_meta`` TTL pruning is durably overdue
    or silently skipped (processed 0 of N eligible writable stores, even when returning normally)."""
    import time
    from persistence_assembly import live_stores

    target_log = log or logger
    ts = time.time() if now is None else float(now)
    durable_eligible = 0
    overdue_stores: list[tuple[str, float]] = []

    with live_stores() as stores:
        for store in stores:
            if getattr(store, "read_only", True):
                continue
            db_key = _state_meta_store_key(store)
            last_db = _read_durable_last_state_meta_prune(store)
            if last_db <= 0.0 or (ts - last_db) >= _STATE_META_TTL_PRUNE_INTERVAL_S:
                durable_eligible += 1
            if last_db > 0.0 and (ts - last_db) >= _STATE_META_TTL_PRUNE_OVERDUE_S:
                overdue_stores.append((db_key, ts - last_db))
            elif last_db > 0.0:
                _LAST_STATE_META_TTL_OVERDUE_WARN.pop(db_key, None)

    if isinstance(result, Mapping) and "eligible_stores" in result and "processed_stores" in result:
        eligible = max(durable_eligible, int(result["eligible_stores"]))
        processed = int(result["processed_stores"])
    else:
        eligible = durable_eligible
        processed = 0

    warnings_emitted: list[str] = []
    if eligible > 0 and processed == 0:
        if _should_emit_overdue_warn("__zero_processed__", ts):
            suffix = f" (error: {error})" if error is not None else " (chore returned normally)"
            target_log.warning(
                "state_meta TTL prune overdue/stalled: processed 0 of %d eligible store(s)%s",
                eligible, suffix,
            )
            warnings_emitted.append("zero_processed")
    elif processed > 0:
        _LAST_STATE_META_TTL_OVERDUE_WARN.pop("__zero_processed__", None)

    for db_key, age_s in overdue_stores:
        if _should_emit_overdue_warn(db_key, ts):
            target_log.warning(
                "state_meta TTL prune overdue for %s: last durable completion %.1fh ago "
                "(processed %d/%d eligible store(s))",
                db_key, age_s / 3600.0, processed, eligible,
            )
            warnings_emitted.append(f"overdue:{db_key}")

    return warnings_emitted


def run_housekeeping_chore_with_telemetry(
    log: logging.Logger, label: str, fn: Any, args: tuple, kwargs: dict,
) -> None:
    """Run one housekeeping chore; log exceptions at debug and emit durable overdue telemetry."""
    result = None
    err: Exception | None = None
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # health: allow BLE001 -- chore boundary must never stop the housekeeping loop
        err = exc
        log.debug("%s error: %s", label, exc)
    if label == "state_meta TTL prune":
        try:
            check_state_meta_ttl_prune_overdue(result=result, error=err, log=log)
        except Exception as exc:  # health: allow BLE001 -- telemetry failure must never stop housekeeping
            log.debug("%s overdue telemetry error: %s", label, exc)


def housekeeping_state_meta_ttl_prune(
    *,
    now: float | None = None,
    batch_size: int = 200,
    max_wall_ms: float = 150.0,
    max_bytes: int = 8 * 1024 * 1024,
) -> dict[str, int]:
    """Rate-limited, resumable keyset-batched TTL pruning of orphaned/expired
    ``gateway.admission.result.v1.*`` and ``gateway.local_policy.v1:*`` rows across currently
    open writable stores using the public ``Persistence`` interface."""
    import time
    from persistence_assembly import live_stores

    ts = time.time() if now is None else float(now)
    writable_stores = 0
    eligible_stores = 0
    processed_stores = 0
    completed_stores = 0
    total_results_deleted = 0
    total_results_stamped = 0
    total_policies_deleted = 0
    total_remaining = 0

    with live_stores() as stores:
        for store in stores:
            if getattr(store, "read_only", True):
                continue
            writable_stores += 1
            db_key = _state_meta_store_key(store)
            cursor = _STATE_META_TTL_PRUNE_CURSORS.get(db_key)
            if cursor is None:
                last_mem = _LAST_STATE_META_TTL_PRUNE.get(db_key, 0.0)
                if last_mem and ts - last_mem < _STATE_META_TTL_PRUNE_INTERVAL_S:
                    continue
                last_db = _read_durable_last_state_meta_prune(store)
                if last_db and ts - last_db < _STATE_META_TTL_PRUNE_INTERVAL_S:
                    _LAST_STATE_META_TTL_PRUNE[db_key] = last_db
                    continue

            eligible_stores += 1
            progress = store.maintenance.prune_expired_state_meta_batch(
                now=ts,
                cursor=cursor,
                batch_size=batch_size,
                max_wall_ms=max_wall_ms,
                max_bytes=max_bytes,
            )
            processed_stores += 1
            total_results_deleted += progress.admission_results_deleted
            total_results_stamped += progress.admission_results_stamped
            total_policies_deleted += progress.local_policies_deleted
            total_remaining += progress.remaining

            if progress.completed:
                _STATE_META_TTL_PRUNE_CURSORS.pop(db_key, None)
                _LAST_STATE_META_TTL_PRUNE[db_key] = ts
                _LAST_STATE_META_TTL_OVERDUE_WARN.pop(db_key, None)
                completed_stores += 1
            else:
                _STATE_META_TTL_PRUNE_CURSORS[db_key] = progress.next_cursor

            if progress.admission_results_deleted or progress.local_policies_deleted:
                logger.info(
                    "state_meta TTL prune (%s): deleted %d admission result(s), %d local policy row(s)%s",
                    db_key,
                    progress.admission_results_deleted,
                    progress.local_policies_deleted,
                    "" if progress.completed else f" ({progress.remaining} remaining)",
                )

    return {
        "writable_stores": writable_stores,
        "eligible_stores": eligible_stores,
        "processed_stores": processed_stores,
        "completed_stores": completed_stores,
        "admission_results_deleted": total_results_deleted,
        "admission_results_stamped": total_results_stamped,
        "local_policies_deleted": total_policies_deleted,
        "remaining": total_remaining,
    }


def housekeeping_paste_sweep() -> None:
    """Sweep paste files past their expiry; the retention rule stays in ``hermes_cli.debug``."""
    from hermes_cli.debug import _sweep_expired_pastes
    deleted, remaining = _sweep_expired_pastes()
    if deleted:
        logger.info("Paste sweep: deleted %d expired paste(s), %d pending", deleted, remaining)


def housekeeping_settled_results() -> None:
    """Compact one bounded batch of aged settled results per store this process holds open; a read and no write
    when nothing is due."""
    from gateway.run import _housekeeping_chore
    from persistence_assembly import live_stores
    with live_stores() as stores:
        for store in stores:
            _housekeeping_chore("Settled result compaction", store.maintenance.compact_settled_results)


def housekeeping_scratch_prune(runner) -> None:
    """Hourly idle-scratch prune for every home this gateway serves.

    A process asks once per scratch root at boot, and a served profile's root is only reached
    when one of its turns resolves the scratch dir, so a gateway that stays up for days pruned
    each root at most once and most of them never. Every tick re-asks the stamped hour
    (``prune_scratch_dir_if_due``: one ``stat`` per root, the pass itself in a detached child)
    for the launch home and each served profile home, by path: this thread carries no profile
    scope, so a home resolved here would be the launch profile's for every profile.

    Only a scratch folder the home already has is asked about. Creating one here would put a
    folder, a stamp and a child process into every served home on the gateway's first tick, and
    on Windows a running pass holds a file in the home, which makes a rename or delete of that
    profile fail for as long as the pass lasts.
    """
    from gateway.run import _multiplex_profile_homes
    from hermes_constants import get_routing_process_hermes_home, prune_scratch_dir_if_due

    homes = [get_routing_process_hermes_home()]
    config = getattr(runner, "config", None)
    if getattr(config, "multiplex_profiles", False):
        homes += [Path(home) for _name, home in _multiplex_profile_homes(config)]
    for home in dict.fromkeys(homes):
        scratch = home / "cache" / "scratch"
        if scratch.is_dir() and prune_scratch_dir_if_due(scratch, running_service=True):
            logger.info("Scratch prune: started the idle pass for %s", home)


def tend_reserve() -> None:
    """Every tick: keep the emergency disk reserve (``storage_space``) at its configured size, or, on a
    disk that has filled, give it back so a gateway whose writes already fail has room to log why."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.resource_limits import configured_disk_reserve_mb
    from storage_space import ensure_reserve, release_reserve_if_full
    from storage_user_copy import reserve_release_notice

    if release_reserve_if_full():
        logger.warning("%s", reserve_release_notice())
        return
    try:
        ensure_reserve(configured_disk_reserve_mb())
    except ConfigBackendUnavailable:  # a SystemExit, which would end the housekeeping loop: keep the reserve as it is
        logger.debug("Disk reserve: config backend unavailable")


def maybe_post_auto_prune_prompt(runner, loop) -> None:
    """One housekeeping tick: post the prompt to every served profile that has a home channel, a
    low disk and no decision yet. Cheap when nothing is due (two syscalls + a YAML read per
    profile); the database estimate runs only for a profile that can actually receive it."""
    if runner is None or loop is None:
        return
    from agent.async_utils import safe_schedule_threadsafe
    from hermes_cli import prune_advisor
    from hermes_constants import get_routing_process_hermes_home

    reachable = {profile for profile, *_rest in runner._served_home_channel_transports()}
    homes: dict = {None: get_routing_process_hermes_home()}
    homes.update(getattr(runner, "_served_profile_homes", None) or {})
    for profile, home in homes.items():
        if profile not in reachable or prune_advisor.should_ask(Path(home)) is None:
            continue
        advice = prune_advisor.advise(Path(home))
        if advice is None:
            continue
        fut = safe_schedule_threadsafe(_post(runner, profile, home, advice), loop, logger=logger,
                                       log_message="Auto-prune prompt scheduling error")
        # Snooze only on a delivered post: a send that failed must not swallow the question.
        if fut is not None and fut.result(timeout=60):
            prune_advisor.snooze(Path(home))


_LOCAL_NOTIFIED: dict[str, float] = {}


async def publish_local_auto_prune_notice(authority, ref) -> None:
    """Desktop / Ink TUI sessions (``AuthorityConnection.resume``): one sticky ``notification.show``
    per profile per snooze window while the disk is low and auto-prune is undecided. The classic
    CLI asks at its own startup, so its sessions are skipped here."""
    import asyncio
    import time
    from gateway.config import Platform
    from gateway.session_persistence import authority_persistence
    from gateway.session_policy import policy_for_source
    from hermes_cli import prune_advisor
    from persistence.core.errors import AuthorityRefusal

    live = authority.sessions.get(ref.session_id)
    source = getattr(live, "source", None)
    if source is None or source.platform != Platform.LOCAL:
        return
    try:
        policy = policy_for_source(authority.runner, source)
    except AuthorityRefusal:  # policy not restored yet: this viewer gets no notice, the next one may
        return
    if policy is None or policy.source not in {"tui", "gui"}:
        return
    if (store := authority_persistence(authority)) is None:
        return  # no store to name the profile home: no notice for this viewer
    home = store.scope.profile_dir
    if not prune_advisor.notice_due(home, _LOCAL_NOTIFIED):
        return
    _LOCAL_NOTIFIED[str(home)] = time.time()  # in-flight claim: one estimate per home at a time
    advice = await asyncio.to_thread(prune_advisor.advise, home)
    # Answered (here or in another window) during the estimate: publishing would re-ask it.
    delivered = (advice is not None and prune_advisor.should_ask(home) is not None
                 and live.event_stream.publish(ref.session_id, prune_advisor.notice_payload(advice),
                                               event_type="notification.show"))
    if not delivered:
        _LOCAL_NOTIFIED.pop(str(home), None)  # nobody saw it: the next window may ask


def clear_local_auto_prune_notice(runner, source) -> None:
    """After /autoprune is answered on a local session, drop its sticky notice for that viewer."""
    from gateway.config import Platform
    from gateway.session_authorities import active_authority
    from hermes_cli.prune_advisor import NOTICE_KEY
    if getattr(source, "platform", None) != Platform.LOCAL:
        return
    authority = active_authority(runner)
    live = authority.sessions.get(source.chat_id) if authority is not None else None
    if live is not None:
        live.event_stream.publish(source.chat_id, {"key": NOTICE_KEY}, event_type="notification.clear")


async def _post(runner, profile, home, advice) -> bool:
    """Send to the profile's home channels; True when at least one send was delivered."""
    from gateway.run import _async_profile_runtime_scope
    from gateway.warning_notifications import present_notification
    from hermes_cli.prune_advisor import advice_lines

    delivered = False
    scope = _async_profile_runtime_scope(Path(home)) if profile is not None else contextlib.nullcontext()
    async with scope:
        for target_profile, platform, _cfg, home_ch, transport in list(runner._served_home_channel_transports()):
            if target_profile != profile:
                continue
            prefix = getattr(transport.adapter, "typed_command_prefix", "/") if transport.adapter else "/"
            message = "⚠ " + "\n".join(advice_lines(advice, command_prefix=prefix))
            sent: list[bool] = []

            async def _send(platform=platform, home_ch=home_ch, transport=transport, message=message):
                sent.append(await runner._send_home_channel_message(
                    platform, home_ch, transport, message, "Auto-prune prompt failed for %s:%s: %s"))

            await present_notification(_send, platform=platform)
            delivered = delivered or any(sent)
    return delivered
