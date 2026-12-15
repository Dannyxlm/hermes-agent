"""Exclusive standalone cron scheduler daemon (``hermes cron daemon``).

Runs ``InProcessCronScheduler`` outside the primary gateway process (:9120) under an exclusive
non-blocking ``flock`` lease (``<hermes_home>/cron-scheduler.lock``). Deliveries run with
``adapters=None, loop=None`` so platform sends enqueue to durable ``cron.delivery_queue``, which
the primary gateway's ``DeliveryQueueWatch`` drains onto live platform adapters.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import logging
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

LEASE_FILENAME = "cron-scheduler.lock"


class CronDaemonLeaseError(RuntimeError):
    """Raised when another standalone cron daemon already holds the exclusive lease."""


def _read_holder_pid(lock_path: Path) -> str:
    try:
        return lock_path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


@contextmanager
def cron_daemon_lease(home: Path) -> Iterator[Path]:
    """Hold an exclusive non-blocking ``flock`` lease on ``<home>/cron-scheduler.lock``."""
    target_home = Path(home).expanduser().resolve()
    target_home.mkdir(parents=True, exist_ok=True)
    lock_path = target_home / LEASE_FILENAME
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    holder = _read_holder_pid(lock_path)
                    suffix = f" (pid {holder})" if holder else ""
                    raise CronDaemonLeaseError(
                        f"Another cron daemon already holds {lock_path}{suffix}"
                    ) from exc
                raise
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        try:
            yield lock_path
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(fd)


def resolve_cron_daemon_profile_homes(root_home: Path) -> list[tuple[str, Path]]:
    """Resolve the default home plus every served profile home under *root_home*."""
    resolved_root = Path(root_home).expanduser().resolve()
    homes: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _add(name: str, candidate: Path) -> None:
        try:
            resolved = Path(candidate).expanduser().resolve()
        except OSError:
            resolved = Path(candidate)
        if resolved in seen:
            return
        seen.add(resolved)
        homes.append((name, resolved))

    _add("default", resolved_root)
    try:
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli import profiles as profiles_mod

        with bind_profile_scope(resolved_root):
            for name, profile_home in profiles_mod.profiles_to_serve(
                multiplex=True, include_standalone=True, include_parked=False
            ):
                _add(name, profile_home)
    except Exception:  # health: allow BLE001 -- fall back to scanning profiles/ dir if registry fails
        logger.debug("profiles_to_serve failed in cron daemon; falling back to directory scan", exc_info=True)

    profiles_dir = resolved_root / "profiles"
    if profiles_dir.is_dir():
        from hermes_cli.config_backend import config_exists

        try:
            for entry in sorted(profiles_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                if config_exists(entry / "config.yaml") or (entry / "cron" / "jobs.json").is_file():
                    _add(entry.name, entry)
        except OSError:
            logger.debug("Could not scan %s for cron profiles", profiles_dir, exc_info=True)
    return homes


def run_cron_daemon(
    *,
    home: Path | None = None,
    interval: int = 60,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    scheduler_factory: Callable[[], Any] | None = None,
) -> int:
    """Run the exclusive standalone cron scheduler until ``stop_event`` or SIGTERM/SIGINT."""
    from cron.scheduler_provider import InProcessCronScheduler

    target_home = Path(home).expanduser().resolve() if home is not None else get_hermes_home().expanduser().resolve()
    stop = stop_event if stop_event is not None else threading.Event()
    effective_interval = max(1, int(interval))

    with cron_daemon_lease(target_home) as lock_path:
        logger.info(
            "Standalone cron daemon acquired lease %s (pid=%d, interval=%ds)",
            lock_path,
            os.getpid(),
            effective_interval,
        )
        prev_handlers: dict[int, Any] = {}
        installed = False
        if install_signals and threading.current_thread() is threading.main_thread():
            def _handle_stop(signum, _frame):
                logger.info("Standalone cron daemon received signal %d; stopping", signum)
                stop.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_stop)
                    installed = True
                except (OSError, ValueError):
                    pass

        try:
            scheduler = (scheduler_factory or InProcessCronScheduler)()
            scheduler.start(
                stop,
                adapters=None,
                loop=None,
                interval=effective_interval,
                profile_homes=lambda: resolve_cron_daemon_profile_homes(target_home),
            )
        finally:
            if installed:
                for sig, prev in prev_handlers.items():
                    try:
                        signal.signal(sig, prev)
                    except (OSError, ValueError):
                        pass
        logger.info("Standalone cron daemon stopped cleanly")
    return 0


def cmd_cron_daemon(args) -> int:
    """CLI handler for ``hermes cron daemon``."""
    interval = getattr(args, "interval", 60)
    try:
        return run_cron_daemon(interval=interval)
    except CronDaemonLeaseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
