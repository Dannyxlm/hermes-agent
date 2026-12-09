"""Gateway housekeeping chores that keep the data disk healthy: checkpoint-store pruning, stale media-cache
cleanup, the scratch-prune cadence and the home-channel prompt for the low-disk auto-prune decision (see ``hermes_cli/prune_advisor.py``).

A headless gateway on a small VPS is where a disk fills up, and its owner may never open the CLI,
so the question goes to each served profile's home channel; Desktop and Ink TUI viewers of local
sessions get it as a notice. It is posted at most once per
snooze window per profile: posting records the snooze, and ``/autoprune on|off`` ends it for good.
Runs from the housekeeping thread; the send is scheduled onto the gateway loop.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from threading import Thread

logger = logging.getLogger(__name__)


def housekeeping_checkpoint_prune() -> None:
    """Apply the configured checkpoint retention, gated by its persisted cadence."""
    from agent.checkpoints.maintenance import auto_prune_from_config
    auto_prune_from_config()


class CheckpointPruneTick:
    """One worker at a time, without holding up the heartbeat or other chores."""

    def __init__(self) -> None:
        self._worker: Thread | None = None

    def __call__(self) -> None:
        # The gateway's single housekeeping loop owns this instance.
        if self._worker is not None and self._worker.is_alive():
            return
        from agent.memory_provider import spawn_context_thread

        self._worker = spawn_context_thread(housekeeping_checkpoint_prune, name="checkpoint-prune")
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
_LAST_STATE_META_TTL_PRUNE: dict[str, float] = {}


def housekeeping_state_meta_ttl_prune() -> None:
    """Rate-limited TTL pruning of orphaned/expired ``gateway.admission.result.v1.*`` and
    ``gateway.local_policy.v1:*`` rows across currently open writable stores."""
    import time
    from persistence_assembly import live_stores
    from persistence.sqlite.housekeeping._retirement import prune_expired_state_meta

    now = time.time()
    with live_stores() as stores:
        for store in stores:
            holder = getattr(store, "holder", lambda: None)()
            if holder is None or getattr(holder, "read_only", True):
                continue
            db_key = str(getattr(holder, "db_path", ""))
            last_mem = _LAST_STATE_META_TTL_PRUNE.get(db_key, 0.0)
            if now - last_mem < _STATE_META_TTL_PRUNE_INTERVAL_S:
                continue
            try:
                raw_last = store.state_meta.get("last_state_meta_ttl_prune")
                last_db = float(raw_last) if raw_last else 0.0
            except (TypeError, ValueError):
                last_db = 0.0
            if last_db and now - last_db < _STATE_META_TTL_PRUNE_INTERVAL_S:
                _LAST_STATE_META_TTL_PRUNE[db_key] = last_db
                continue

            def _prune(conn):
                stats = prune_expired_state_meta(conn)
                conn.execute(
                    "INSERT INTO state_meta(key, value) VALUES('last_state_meta_ttl_prune', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(now),),
                )
                return stats

            stats = holder._execute_write(_prune)
            _LAST_STATE_META_TTL_PRUNE[db_key] = now
            if stats["admission_results_deleted"] or stats["local_policies_deleted"]:
                logger.info(
                    "state_meta TTL prune (%s): deleted %d admission result(s), %d local policy row(s)",
                    db_key, stats["admission_results_deleted"], stats["local_policies_deleted"],
                )


def housekeeping_disk_tick(runner, loop) -> None:
    """Every-tick disk chores: the low-disk prompt, scratch prune, and rate-limited state_meta TTL prune."""
    from gateway.run import _housekeeping_chore

    _housekeeping_chore("Auto-prune low-disk prompt", maybe_post_auto_prune_prompt, runner, loop)
    _housekeeping_chore("Scratch prune tick", housekeeping_scratch_prune, runner)
    _housekeeping_chore("state_meta TTL prune", housekeeping_state_meta_ttl_prune)


def housekeeping_scratch_prune(runner) -> None:
    """Start each served home's scratch prune when its shared stamp says one is due. A process
    prunes once at boot, and a gateway can run for days with no other Hermes process starting,
    so without this tick a finished lane's 13 GB database copy waited for whatever started next."""
    from hermes_constants import get_routing_process_hermes_home, get_scratch_dir, maybe_prune_scratch_dir

    homes = {Path(get_routing_process_hermes_home())}
    homes.update(Path(home) for home in (getattr(runner, "_served_profile_homes", None) or {}).values())
    for home in sorted(homes):
        maybe_prune_scratch_dir(get_scratch_dir(home, prune=False))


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
