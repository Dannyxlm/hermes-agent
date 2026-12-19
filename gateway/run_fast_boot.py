"""Fast gateway boot and bounded MCP teardown helpers.

Extracted into a focused sibling module to keep ``gateway/run.py``, ``gateway/run_adapters.py``,
``gateway/run_startup.py``, ``gateway/run_notifications.py``, and ``gateway/session_authority.py``
under the 2,000-line file-size ratchet while removing the empirically profiled boot/stop stalls:

1. Bounded non-blocking secondary-profile left-core plugin recovery.
2. Parallel multi-profile MCP discovery overlapped with ``runner.start()``, with bounded
   per-profile Turn #1 waiting and clean shutdown cancellation.
3. One-time durable ``state_meta`` gates for idempotent legacy session backfills.
4. Parallel off-loop secondary profile I/O prewarm overlapped with primary adapter connects.
5. Background channel directory build, Discord-gated settle sleep, and concurrent post-ready
   home-channel startup notifications.
6. Parallel per-profile scoped MCP shutdown within a shared wall-clock budget.
"""

from __future__ import annotations

import asyncio
from contextvars import Context, copy_context
from dataclasses import dataclass
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

from gateway.config import Platform
from hermes_constants import get_hermes_home, hermes_home_key

logger = logging.getLogger("gateway.run")

_SECONDARY_RECOVERY_HEAD_START_SECS = 2.0
_DEFAULT_MCP_TURN_WAIT_SECS = 10.0

_mcp_discovery_lock = threading.Lock()
_active_mcp_discovery_events: dict[str, threading.Event] = {}


# ── 1. Bounded secondary plugin recovery ─────────────────────────────────────────────────────────


def _spawn_secondary_recovery_future(profile_name: str, profile_home: Path) -> asyncio.Future:
    from agent.memory_provider import spawn_context_thread
    from gateway.run_startup import recover_left_core_in

    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def _settle(outcome: Any, error: Optional[BaseException]) -> None:
        if not future.done():
            future.set_exception(error) if error is not None else future.set_result(outcome)

    def _run() -> None:
        try:
            outcome, error = recover_left_core_in(profile_home, hydrate_secrets=False), None
        except Exception as exc:  # health: allow BLE001 -- handed to the awaiting start, never lost
            outcome, error = None, exc
        if not loop.is_closed():
            loop.call_soon_threadsafe(_settle, outcome, error)

    spawn_context_thread(_run, name=f"gateway-secondary-plugin-recovery-{profile_name}").start()
    return future


async def recover_secondary_plugins_bounded(
    runner: Any,
    profile_name: str,
    profile_home: Path,
    *,
    timeout: float = _SECONDARY_RECOVERY_HEAD_START_SECS,
) -> list[str]:
    """Run ``recover_left_core_in`` for a secondary profile off-loop with a short head-start cap.

    Fast local checks finish inline and return their installed list immediately. Slow or failing
    network installs continue on the daemon thread beside startup and trigger a profile platform
    reconcile if anything installs later.
    """
    from gateway.run_sessions_only import runner_sessions_only

    if runner_sessions_only(runner):
        return []
    future = _spawn_secondary_recovery_future(profile_name, Path(profile_home))
    done, _pending = await asyncio.wait({future}, timeout=max(0.0, float(timeout)))
    if done:
        result = future.result()
        return list(result) if result else []

    logger.info(
        "Plugin install for profile \x27%s\x27 continues beside the start; "
        "the platforms it brings start when it lands",
        profile_name,
    )

    def _on_late_done(fut: asyncio.Future) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            logger.warning("Secondary plugin recovery failed for profile \x27%s\x27: %s", profile_name, exc)
            return
        installed = fut.result()
        if not installed:
            return
        note_fn = getattr(runner, "_note_profile_installs", None)
        if callable(note_fn):
            note_fn(profile_name, installed)
        reconcile_fn = getattr(runner, "_schedule_platform_reconcile", None)
        if callable(reconcile_fn) and getattr(runner, "_running", False):
            reconcile_fn(profile_name, "plugin-installed")

    future.add_done_callback(_on_late_done)
    return []


# ── 2. Parallel MCP discovery + per-profile Turn #1 wait ─────────────────────────────────────────


async def _discover_one_profile_mcp(
    profile_name: str,
    profile_home: Optional[Path],
    *,
    lease_s: Optional[float] = None,
) -> None:
    from gateway.run import _profile_runtime_scope
    from hermes_startup_watchdog import report_startup_progress
    from tools.mcp.auth import suppress_interactive_oauth
    from tools.mcp.manager import discover_mcp_tools

    loop = asyncio.get_running_loop()
    with suppress_interactive_oauth():
        if profile_home is None:
            await loop.run_in_executor(None, copy_context().run, discover_mcp_tools)
            return
        if lease_s is not None:
            report_startup_progress(lease_s, phase=f"mcp_discovery:{profile_name}")
        started = time.monotonic()
        logger.info("MCP tool discovery starting for profile \x27%s\x27", profile_name)
        try:
            with _profile_runtime_scope(Path(profile_home)):
                await loop.run_in_executor(None, copy_context().run, discover_mcp_tools)
        except Exception:  # health: allow BLE001 -- one broken profile must not stall sibling MCP discovery
            logger.warning(
                "MCP tool discovery failed for profile \x27%s\x27 after %.2fs",
                profile_name, time.monotonic() - started, exc_info=True,
            )
        else:
            logger.info(
                "MCP tool discovery finished for profile \x27%s\x27 in %.2fs",
                profile_name, time.monotonic() - started,
            )


async def discover_gateway_mcp_tools_parallel(config: object) -> None:
    """Discover MCP tools concurrently across all served profiles (or once for single-profile)."""
    from gateway.run import _multiplex_profile_homes
    from tools.mcp.runtime import discovery_pass_lease_seconds

    if not getattr(config, "multiplex_profiles", False):
        await _discover_one_profile_mcp("default", None)
        return
    lease_s = discovery_pass_lease_seconds()
    homes = _multiplex_profile_homes(config)
    if not homes:
        return
    results = await asyncio.gather(
        *(_discover_one_profile_mcp(name, Path(home), lease_s=lease_s) for name, home in homes),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            if isinstance(result, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise result


def _resolve_turn_mcp_wait_timeout(timeout: Optional[float] = None) -> float:
    if timeout is not None:
        return max(0.0, float(timeout))
    try:
        from hermes_cli.mcp_startup import _resolve_discovery_timeout
        resolved = float(_resolve_discovery_timeout(None, single_query=True))
        if resolved > 0:
            return min(resolved, _DEFAULT_MCP_TURN_WAIT_SECS)
    except Exception:  # health: allow BLE001 -- fall back to bounded default
        logger.debug("MCP turn wait timeout fallback to default", exc_info=True)
    return _DEFAULT_MCP_TURN_WAIT_SECS


def _register_mcp_discovery_event(home_key: str, event: threading.Event) -> None:
    with _mcp_discovery_lock:
        _active_mcp_discovery_events[home_key] = event


def _release_mcp_discovery_event(home_key: str, event: threading.Event) -> None:
    event.set()
    with _mcp_discovery_lock:
        if _active_mcp_discovery_events.get(home_key) is event:
            _active_mcp_discovery_events.pop(home_key, None)


def start_gateway_mcp_discovery(runner: Any) -> dict[str, asyncio.Task]:
    """Start per-profile MCP discovery concurrently beside ``runner.start()``.

    Each served profile gets its own tracked ``asyncio.Task`` and ``threading.Event`` keyed by
    ``hermes_home_key(profile_home)``. A turn arriving for profile X while profile X is still
    discovering awaits ONLY profile X\x27s task/event before snapshotting tools.
    """
    import gateway.run as gateway_run
    from tools.mcp.runtime import discovery_pass_lease_seconds

    config = getattr(runner, "config", None)
    tasks: dict[str, asyncio.Task] = {}
    events: dict[str, threading.Event] = {}
    runner._mcp_discovery_tasks = tasks
    runner._mcp_discovery_events = events

    discover_fn = getattr(gateway_run, "_discover_gateway_mcp_tools", None)
    default_fn = getattr(gateway_run, "_DEFAULT_DISCOVER_GATEWAY_MCP_TOOLS", None)
    if discover_fn is not None and default_fn is not None and discover_fn is not default_fn:
        home_key = hermes_home_key(get_hermes_home())
        done_event = threading.Event()
        events[home_key] = done_event
        _register_mcp_discovery_event(home_key, done_event)

        async def _patched() -> None:
            try:
                await discover_fn(config)
            except Exception:  # health: allow BLE001 -- startup discovery is non-fatal
                logger.debug("MCP tool discovery failed (non-fatal)", exc_info=True)
            finally:
                _release_mcp_discovery_event(home_key, done_event)

        tasks[home_key] = asyncio.create_task(_patched(), name="mcp-discovery-patched")
        return tasks

    multiplex = bool(getattr(config, "multiplex_profiles", False))
    if multiplex:
        lease_s: Optional[float] = discovery_pass_lease_seconds()
        targets: list[tuple[str, Optional[Path]]] = [
            (name, Path(home)) for name, home in gateway_run._multiplex_profile_homes(config)
        ]
    else:
        lease_s = None
        targets = [("default", None)]

    for profile_name, profile_home in targets:
        target_path = profile_home if profile_home is not None else get_hermes_home()
        home_key = hermes_home_key(target_path)
        done_event = threading.Event()
        events[home_key] = done_event
        _register_mcp_discovery_event(home_key, done_event)

        async def _run_tracked(
            _name: str = profile_name,
            _home: Optional[Path] = profile_home,
            _key: str = home_key,
            _event: threading.Event = done_event,
        ) -> None:
            try:
                await _discover_one_profile_mcp(_name, _home, lease_s=lease_s)
            except Exception:  # health: allow BLE001 -- startup discovery is non-fatal
                logger.debug("MCP tool discovery failed for \x27%s\x27 (non-fatal)", _name, exc_info=True)
            finally:
                _release_mcp_discovery_event(_key, _event)

        tasks[home_key] = asyncio.create_task(_run_tracked(), name=f"mcp-discovery-{profile_name}")
    return tasks


async def await_profile_mcp_discovery(
    runner: Any,
    profile_home: Optional[Path] = None,
    *,
    timeout: Optional[float] = None,
) -> bool:
    """Await the in-flight startup MCP discovery task for *profile_home* (bounded, non-cancelling)."""
    tasks = getattr(runner, "_mcp_discovery_tasks", None)
    if not tasks:
        return True
    target_home = Path(profile_home) if profile_home is not None else get_hermes_home()
    home_key = hermes_home_key(target_home)
    task = tasks.get(home_key)
    if task is None or task.done():
        return True
    wait_s = _resolve_turn_mcp_wait_timeout(timeout)
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        return True
    except TimeoutError:
        logger.warning(
            "Startup MCP discovery for %s still running after %.1fs; proceeding with turn build",
            home_key, wait_s,
        )
        return False
    except Exception:  # health: allow BLE001 -- never fail a turn over startup discovery errors
        logger.debug("Startup MCP discovery wait failed for %s", home_key, exc_info=True)
        return True


def wait_for_profile_mcp_discovery_sync(
    profile_home: Optional[Path] = None,
    *,
    timeout: Optional[float] = None,
) -> bool:
    """Sync counterpart of :func:`await_profile_mcp_discovery` for worker-thread agent builds."""
    target_home = Path(profile_home) if profile_home is not None else get_hermes_home()
    home_key = hermes_home_key(target_home)
    with _mcp_discovery_lock:
        event = _active_mcp_discovery_events.get(home_key)
    if event is None or event.is_set():
        return True
    wait_s = _resolve_turn_mcp_wait_timeout(timeout)
    finished = event.wait(timeout=wait_s)
    if not finished:
        logger.warning(
            "Startup MCP discovery for %s still running after %.1fs; proceeding with agent build",
            home_key, wait_s,
        )
    return finished


async def cancel_gateway_mcp_discovery(runner: Any, *, drain_timeout: float = 1.0) -> None:
    """Cancel and release any still-running background startup MCP discovery tasks cleanly."""
    tasks = getattr(runner, "_mcp_discovery_tasks", None) or {}
    events = getattr(runner, "_mcp_discovery_events", None) or {}
    pending = [task for task in tasks.values() if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=max(0.1, float(drain_timeout)))
        for task in pending:
            if task.done() and not task.cancelled():
                task.exception()
    for home_key, event in list(events.items()):
        _release_mcp_discovery_event(home_key, event)
    if isinstance(tasks, dict):
        tasks.clear()
    if isinstance(events, dict):
        events.clear()


# ── 3. One-time durable state_meta backfill gate ─────────────────────────────────────────────────


def backfill_once_with_meta(
    store: Any,
    meta_key: str,
    expected_value: str,
    run_backfill: Callable[[], int],
) -> int:
    """Run an idempotent legacy backfill once per store and stamp ``state_meta[meta_key]``.

    Subsequent gateway boots check the single ``state_meta`` row and skip the full table scan.
    Failures during ``run_backfill`` never write the stamp; read-only or mock stores without
    ``state_meta`` degrade transparently to running ``run_backfill``.
    """
    state_meta = getattr(store, "state_meta", None)
    if state_meta is not None:
        try:
            if state_meta.get(meta_key) == expected_value:
                return 0
        except Exception:  # health: allow BLE001 -- degrade cleanly to running backfill
            logger.debug("state_meta read failed for %s; running backfill", meta_key, exc_info=True)
    stamped = int(run_backfill() or 0)
    if state_meta is not None:
        try:
            state_meta.set(meta_key, expected_value)
        except Exception:  # health: allow BLE001 -- read-only/mock store must not lose backfill count
            logger.debug("state_meta write failed for %s", meta_key, exc_info=True)
    return stamped


# ── 4. Parallel secondary profile off-loop prewarm ───────────────────────────────────────────────


@dataclass
class _SecondaryPrewarmItem:
    profile_home: Path
    scan_signature: Any = None
    signature_error: Optional[Exception] = None
    hydrated: bool = False
    hydrate_error: Optional[Exception] = None
    installed: Optional[list[str]] = None
    recover_error: Optional[Exception] = None


async def _prewarm_one_secondary(
    runner: Any,
    profile_name: str,
    profile_home: Path,
    profile_serve_signature: Callable[[Path], Any],
) -> tuple[str, _SecondaryPrewarmItem]:
    from hermes_cli.env_loader import hydrate_profile_secret_sources

    home = Path(profile_home)
    item = _SecondaryPrewarmItem(profile_home=home)
    try:
        item.scan_signature = await asyncio.to_thread(profile_serve_signature, home)
    except Exception as exc:  # health: allow BLE001 -- re-raised deterministically in profile order
        item.signature_error = exc
        return profile_name, item
    try:
        await asyncio.to_thread(hydrate_profile_secret_sources, home)
        item.hydrated = True
    except Exception as exc:  # health: allow BLE001 -- re-raised deterministically in profile order
        item.hydrate_error = exc
        return profile_name, item
    try:
        item.installed = await recover_secondary_plugins_bounded(runner, profile_name, home)
    except Exception as exc:  # health: allow BLE001 -- re-raised deterministically in profile order
        item.recover_error = exc
    return profile_name, item


async def prewarm_secondary_profiles_io(
    runner: Any,
    active: str,
    profile_homes: Any,
    profile_serve_signature: Callable[[Path], Any],
) -> dict[str, _SecondaryPrewarmItem]:
    """Run signature, secret hydration, and bounded plugin recovery concurrently for all secondaries."""
    targets = [(name, Path(home)) for name, home in profile_homes if name != active]
    if not targets:
        return {}
    results = await asyncio.gather(
        *(_prewarm_one_secondary(runner, name, home, profile_serve_signature) for name, home in targets),
        return_exceptions=True,
    )
    out: dict[str, _SecondaryPrewarmItem] = {}
    for res in results:
        if isinstance(res, BaseException):
            if isinstance(res, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise res
            logger.debug("Secondary profile prewarm raised unexpectedly", exc_info=res)
            continue
        name, item = res
        out[name] = item
    return out


def start_secondary_prewarm_task(runner: Any) -> Optional[asyncio.Task]:
    """Kick off secondary off-loop I/O prewarm while primary adapters are connecting."""
    multiplex_on = getattr(runner, "_multiplex_on", None)
    if not callable(multiplex_on) or not multiplex_on():
        return None
    from gateway.run import _multiplex_profile_homes
    from gateway.run_profile_reconcile import profile_serve_signature

    active = getattr(runner, "_primary_profile_name", None) or "default"
    profile_homes = _multiplex_profile_homes(runner.config)
    if not any(name != active for name, _home in profile_homes):
        return None
    task = asyncio.create_task(
        prewarm_secondary_profiles_io(runner, active, profile_homes, profile_serve_signature),
        name="secondary-profile-prewarm",
    )
    runner._secondary_prewarm_task = task
    return task


async def ensure_secondary_prewarm(
    runner: Any,
    active: str,
    profile_homes: Any,
    profile_serve_signature: Callable[[Path], Any],
) -> dict[str, _SecondaryPrewarmItem]:
    """Consume an overlapped prewarm task if present, else prewarm all secondaries concurrently now."""
    task = getattr(runner, "_secondary_prewarm_task", None)
    runner._secondary_prewarm_task = None
    prewarmed: dict[str, _SecondaryPrewarmItem] = {}
    if task is not None:
        try:
            prewarmed = await task
        except asyncio.CancelledError:
            raise
        except Exception:  # health: allow BLE001 -- fall back cleanly to fresh prewarm
            logger.debug("Overlapped secondary prewarm failed; retrying", exc_info=True)
            prewarmed = {}
    missing = [
        (name, home)
        for name, home in profile_homes
        if name != active and (
            name not in prewarmed or prewarmed[name].profile_home != Path(home)
        )
    ]
    if missing:
        prewarmed.update(await prewarm_secondary_profiles_io(runner, active, missing, profile_serve_signature))
    runner._secondary_prewarm = prewarmed
    return prewarmed


async def cancel_secondary_prewarm(runner: Any) -> None:
    """Cancel and drain any overlapped secondary prewarm task on early startup abort."""
    task = getattr(runner, "_secondary_prewarm_task", None)
    runner._secondary_prewarm_task = None
    runner._secondary_prewarm = {}
    if task is not None and not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=1.0)
        if task.done() and not task.cancelled():
            task.exception()


def pop_secondary_prewarm(runner: Any, profile_name: str, profile_home: Path) -> Optional[_SecondaryPrewarmItem]:
    store = getattr(runner, "_secondary_prewarm", None)
    if not isinstance(store, dict):
        return None
    item = store.pop(profile_name, None)
    if item is None or item.profile_home != Path(profile_home):
        return None
    return item


# ── 5. Post-adapter readiness tail helpers ───────────────────────────────────────────────────────


def has_discord_adapter(runner: Any) -> bool:
    """True when Discord is connected on either the primary or any served secondary profile."""
    if Platform.DISCORD in (getattr(runner, "adapters", None) or {}):
        return True
    profile_adapters = getattr(runner, "_profile_adapters", None) or {}
    return any(Platform.DISCORD in pmap for pmap in profile_adapters.values() if isinstance(pmap, dict))


def _retain_task(runner: Any, task: asyncio.Task) -> asyncio.Task:
    retain = getattr(runner, "_retain_background_task", None)
    if callable(retain):
        return retain(task)
    bg = getattr(runner, "_background_tasks", None)
    if isinstance(bg, set):
        bg.add(task)
        task.add_done_callback(bg.discard)
    return task


def schedule_channel_directory_build(runner: Any) -> asyncio.Task:
    """Build the initial channel directory in a retained background task off the readiness path."""
    async def _build() -> None:
        try:
            from gateway.channel_directory import build_channel_directory
            directory = await build_channel_directory(dict(getattr(runner, "adapters", None) or {}))
            ch_count = sum(len(chs) for chs in (directory or {}).get("platforms", {}).values())
            logger.info("Channel directory built: %d target(s)", ch_count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # health: allow BLE001 -- best-effort background directory build
            logger.warning("Channel directory build failed: %s", exc)

    task = asyncio.create_task(_build(), name="startup-channel-directory")
    return _retain_task(runner, task)


def schedule_post_ready_planned_restart_notice(runner: Any) -> Optional[asyncio.Task]:
    """Send deferred planned-restart home-channel notices immediately after ``ready`` is published."""
    if not getattr(runner, "_post_ready_planned_restart_notice", False):
        return None
    runner._post_ready_planned_restart_notice = False

    async def _deliver() -> None:
        await runner._replay_pending_planned_restart_notification()

    task = _retain_task(runner, asyncio.create_task(_deliver(), name="post-ready-planned-restart-notice"))
    cb = getattr(runner, "_late_failure_callback", None)
    if callable(cb):
        task.add_done_callback(cb("post-ready planned-restart notification failed"))
    return task


async def send_home_channel_notices_parallel(
    runner: Any,
    *,
    skip_targets: Optional[set[tuple[str, str, Optional[str]]]] = None,
) -> set[tuple[str, str, Optional[str]]]:
    """Send home-channel online notices concurrently across distinct destination chats.

    Preserves exact chat-level deduplication when multiple served profiles share one group chat
    while running independent chats/bots in parallel instead of serially.
    """
    from agent.i18n import t
    from gateway.run_notifications import _served_notice_target_key
    from gateway.run_shutdown import _delivery_target_key

    delivered: set[tuple[str, str, Optional[str]]] = set()
    skipped = skip_targets or set()
    message = t("gateway.startup.online")
    targets = list(runner._served_home_channel_transports())
    notified_chats = {
        _delivery_target_key(platform.value, home.chat_id, home.thread_id, profile=profile)
        for profile, platform, _cfg, home, _transport in targets
        if _served_notice_target_key(profile, platform.value, home.chat_id, home.thread_id) in skipped
    }
    chat_groups: dict[tuple, list[tuple[Any, Any, Any, tuple]]] = {}
    seen_targets: set[tuple] = set()
    for profile, platform, platform_cfg, home, transport in targets:
        if not platform_cfg.gateway_restart_notification:
            logger.info(
                "Home-channel startup notification suppressed: %s has gateway_restart_notification=false",
                platform.value,
            )
            continue
        target = _served_notice_target_key(profile, platform.value, home.chat_id, home.thread_id)
        if target in skipped or target in seen_targets:
            continue
        seen_targets.add(target)
        chat = _delivery_target_key(platform.value, home.chat_id, home.thread_id, profile=profile)
        if chat in notified_chats:
            delivered.add(target)
            continue
        chat_groups.setdefault(chat, []).append((platform, home, transport, target))

    async def _deliver_chat_group(group: list[tuple[Any, Any, Any, tuple]]) -> set[tuple]:
        group_delivered: set[tuple] = set()
        for idx, (platform, home, transport, target) in enumerate(group):
            ok = await runner._send_home_channel_message(
                platform, home, transport, message, "Home-channel startup notification failed for %s:%s: %s",
            )
            if ok:
                logger.info("Sent home-channel startup notification to %s:%s", platform.value, home.chat_id)
                for _p, _h, _tr, sibling_target in group[idx:]:
                    group_delivered.add(sibling_target)
                break
        return group_delivered

    if not chat_groups:
        return delivered
    results = await asyncio.gather(
        *(_deliver_chat_group(group) for group in chat_groups.values()),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            if isinstance(result, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise result
            logger.warning("Home-channel startup notification task failed", exc_info=result)
            continue
        delivered |= result
    return delivered


# ── 6. Parallel bounded MCP shutdown ─────────────────────────────────────────────────────────────


async def shutdown_mcp_servers_parallel(timeout: float = 5.0, config: Any = None) -> bool:
    """Close MCP servers concurrently across all served profiles within a shared wall-clock budget.

    Each served profile shuts down under its own runtime scope in parallel threads, followed by
    one trailing wildcard pass under the launch profile\x27s scope to stop the shared MCP loop and
    reap any remaining stdio children.
    """
    from gateway.run import _await_thread_exit, _multiplex_profile_homes, _profile_runtime_scope
    from tui_gateway.launch_profile_policy import launch_profile_scope_if_multiplexed

    profile_homes = (
        _multiplex_profile_homes(config) if getattr(config, "multiplex_profiles", False) else []
    )
    total_budget = max(0.3, float(timeout))

    def _do() -> None:
        from tools.mcp.models import current_registry_scope
        from tools.mcp.runtime import shutdown_mcp_servers

        deadline = time.monotonic() + total_budget
        if profile_homes:
            phase1_budget = max(0.4, min(2.5, total_budget * 0.6))

            def _close_profile(name: str, home: Path) -> None:
                try:
                    with _profile_runtime_scope(home, hydrate_secrets=False):
                        shutdown_mcp_servers(scope=current_registry_scope(), timeout=phase1_budget)
                except Exception:  # health: allow BLE001 -- keep teardown moving across profiles
                    logger.debug("MCP shutdown raised for profile \x27%s\x27", name, exc_info=True)

            workers: list[threading.Thread] = []
            for profile_name, profile_home in profile_homes:
                worker = threading.Thread(  # health: allow HX012 -- fresh Context() isolates profile teardown
                    target=Context().run,
                    args=(_close_profile, profile_name, Path(profile_home)),
                    name=f"mcp-shutdown-{profile_name}",
                    daemon=True,
                )
                worker.start()
                workers.append(worker)
            phase1_deadline = time.monotonic() + phase1_budget
            for worker in workers:
                remaining = max(0.0, phase1_deadline - time.monotonic())
                worker.join(timeout=remaining)

        wildcard_budget = max(0.4, deadline - time.monotonic())
        try:
            with launch_profile_scope_if_multiplexed():
                shutdown_mcp_servers(timeout=wildcard_budget)
        except Exception:  # health: allow BLE001 -- wildcard teardown must not abort gateway stop
            logger.debug("MCP shutdown raised", exc_info=True)

    thread = threading.Thread(  # health: allow HX012 -- fresh Context() ensures launch scope for wildcard pass
        target=Context().run, args=(_do,), name="mcp-shutdown", daemon=True,
    )
    thread.start()
    done = await _await_thread_exit(thread, timeout=timeout)
    if not done:
        logger.warning(
            "MCP shutdown did not finish within %.1fs; continuing gateway "
            "teardown (background thread will be reaped at process exit)", timeout,
        )
    return done
