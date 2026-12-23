"""Exclusive standalone mobile-push outbox drain daemon (``hermes mobile-push daemon``).

Drains ``<hermes_home>/mobile-push/outbox.sqlite3`` outside the primary gateway process (:9120)
under an exclusive non-blocking ``flock`` lease (``<hermes_home>/mobile-push/drain.lock``). Listens
on a Unix datagram wake socket (``<hermes_home>/mobile-push/wake.sock``, mode ``0600``) so gateway
enqueues wake the drain loop in single-digit milliseconds instead of waiting for the 2-second poll.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import logging
import os
from pathlib import Path
import select
import signal
import socket
import sys
import threading
from typing import Any, Callable, Iterator, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes_constants import get_hermes_home
from tui_gateway.mobile_push import PushService, wake_socket_path
from tui_gateway.mobile_push_provider import APNsProvider

logger = logging.getLogger(__name__)

LEASE_FILENAME = "drain.lock"


class MobilePushDaemonLeaseError(RuntimeError):
    """Raised when another standalone mobile-push daemon already holds the drain lease."""


def _read_holder_pid(lock_path: Path) -> str:
    try:
        return lock_path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


@contextmanager
def mobile_push_daemon_lease(home: Path) -> Iterator[Path]:
    """Hold an exclusive non-blocking ``flock`` lease on ``<home>/mobile-push/drain.lock``."""
    push_dir = Path(home).expanduser().resolve() / "mobile-push"
    push_dir.mkdir(parents=True, exist_ok=True)
    lock_path = push_dir / LEASE_FILENAME
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    holder = _read_holder_pid(lock_path)
                    suffix = f" (pid {holder})" if holder else ""
                    raise MobilePushDaemonLeaseError(
                        f"Another mobile-push daemon already holds {lock_path}{suffix}"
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


def _bind_wake_socket(sock_path: Path) -> socket.socket | None:
    """Bind ``AF_UNIX`` ``SOCK_DGRAM`` wake socket at *sock_path* (mode 0600) after acquiring lease."""
    if not hasattr(socket, "AF_UNIX"):
        return None
    sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(sock_path.parent, 0o700)
    except OSError:
        pass
    try:
        sock_path.unlink(missing_ok=True)
    except OSError:
        pass
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def _drain_datagrams(sock: socket.socket) -> None:
    while True:
        try:
            sock.recv(256)
        except OSError:
            return


def _drain_pipe(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 256):
                return
        except OSError:
            return


def _load_mobile_push_config(home: Path) -> tuple[bool, tuple[str, ...], dict[str, Any]]:
    """Read ``mobile_push`` config from ``<home>/config.yaml``."""
    from hermes_cli.config import read_user_config_raw

    raw = read_user_config_raw(Path(home) / "config.yaml")
    config = raw.get("mobile_push", {}) if isinstance(raw, dict) else {}
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return False, ("production",), {}
    environments = config.get("environments", ["production"])
    if (
        not isinstance(environments, list)
        or not environments
        or any(v not in {"production", "sandbox"} for v in environments)
    ):
        raise ValueError("invalid mobile_push.environments configuration")
    from tui_gateway.mobile_push_store import REMOTE_START_SCOPES
    remote_start_scope = config.get("remote_start_scope", "continuations")
    if not isinstance(remote_start_scope, str) or remote_start_scope not in REMOTE_START_SCOPES:
        raise ValueError("invalid mobile_push.remote_start_scope configuration")
    return True, tuple(environments), config


def _resolve_daemon_sender(
    target_home: Path, sender: Any, environments: Sequence[str] | None,
) -> tuple[Any, tuple[str, ...]] | None:
    """Resolve ``(sender, environments)`` from injected test doubles or ``config.yaml``."""
    if sender is not None:
        return sender, tuple(environments) if environments is not None else ("production",)
    try:
        enabled, cfg_envs, cfg = _load_mobile_push_config(target_home)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Mobile-push daemon config unavailable (%s); exiting cleanly", type(exc).__name__)
        return None
    if not enabled:
        logger.info("Mobile push is disabled or unconfigured in %s; daemon exiting cleanly", target_home)
        return None
    active_envs = tuple(environments) if environments is not None else cfg_envs
    try:
        return APNsProvider(cfg), active_envs
    except (OSError, ValueError, KeyError, ImportError, TypeError) as exc:
        logger.warning("Mobile-push APNs provider unavailable (%s); exiting cleanly", type(exc).__name__)
        return None


def _install_stop_signals(stop: threading.Event, stop_w: int) -> dict[int, Any]:
    """Install SIGTERM/SIGINT handlers writing to *stop_w*; return prior handlers."""
    if threading.current_thread() is not threading.main_thread():
        return {}

    def _handle_stop(signum, _frame):
        logger.info("Mobile-push daemon received signal %d; stopping", signum)
        stop.set()
        try:
            os.write(stop_w, b"\x01")
        except OSError:
            pass

    prev_handlers: dict[int, Any] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_stop)
        except (OSError, ValueError):
            pass
    return prev_handlers


def _restore_signals(prev_handlers: dict[int, Any]) -> None:
    for sig, prev in prev_handlers.items():
        try:
            signal.signal(sig, prev)
        except (OSError, ValueError):
            pass


def _drain_loop(
    service: PushService, sock: socket.socket | None, stop_r: int, stop: threading.Event, wait_s: float,
) -> None:
    """Drain outbox and wait on wake socket + stop pipe until *stop* is set."""
    watch_fds = [stop_r] if sock is None else [sock, stop_r]
    while not stop.is_set():
        next_wait = wait_s
        try:
            service.drain_once()
        except Exception as exc:  # health: allow BLE001 -- transient SQLite/HTTP errors must not crash daemon
            logger.warning("mobile push daemon drain unavailable (%s)", type(exc).__name__)
            next_wait = min(wait_s, 0.25)
        if stop.is_set():
            break
        try:
            readable, _, _ = select.select(watch_fds, [], [], next_wait)
        except InterruptedError:
            continue
        if sock is not None and sock in readable:
            _drain_datagrams(sock)
        if stop_r in readable:
            _drain_pipe(stop_r)


def _close_quietly(sock: socket.socket | None, sock_path: Path, fds: tuple[int, int]) -> None:
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
        try:
            sock_path.unlink(missing_ok=True)
        except OSError:
            pass
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def run_mobile_push_daemon(
    *,
    home: Path | None = None,
    poll_interval: float = 2.0,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    sender: Any = None,
    environments: Sequence[str] | None = None,
    on_ready: Callable[[Path], None] | None = None,
) -> int:
    """Run the exclusive standalone mobile-push drain daemon until stopped."""
    target_home = Path(home).expanduser().resolve() if home is not None else get_hermes_home().expanduser().resolve()
    stop = stop_event if stop_event is not None else threading.Event()
    wait_s = max(0.01, float(poll_interval))

    with mobile_push_daemon_lease(target_home) as lock_path:
        resolved = _resolve_daemon_sender(target_home, sender, environments)
        if resolved is None:
            return 0
        active_sender, active_envs = resolved
        service = PushService(
            target_home / "mobile-push" / "outbox.sqlite3",
            sender=active_sender,
            environments=active_envs,
        )
        # Never inspect or falsely reap the primary gateway's live runs from this process.
        service.live_runs = None
        service.reconcile_runs = None

        sock_path = wake_socket_path(target_home)
        sock = _bind_wake_socket(sock_path)
        stop_r, stop_w = os.pipe()
        os.set_blocking(stop_r, False)
        os.set_blocking(stop_w, False)
        prev_handlers = _install_stop_signals(stop, stop_w) if install_signals else {}

        logger.info(
            "Standalone mobile-push daemon acquired lease %s (pid=%d, wake=%s)",
            lock_path,
            os.getpid(),
            sock_path,
        )
        try:
            if on_ready is not None:
                on_ready(sock_path)
            _drain_loop(service, sock, stop_r, stop, wait_s)
        finally:
            _restore_signals(prev_handlers)
            _close_quietly(sock, sock_path, (stop_r, stop_w))
            service.close()
        logger.info("Standalone mobile-push daemon stopped cleanly")
    return 0


def cmd_mobile_push(args) -> int:
    """CLI handler for ``hermes mobile-push``."""
    subcmd = getattr(args, "mobile_push_command", None)
    if subcmd == "daemon":
        poll_interval = getattr(args, "poll_interval", 2.0)
        try:
            return run_mobile_push_daemon(poll_interval=poll_interval)
        except MobilePushDaemonLeaseError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    print(f"Unknown mobile-push command: {subcmd}\nUsage: hermes mobile-push daemon", file=sys.stderr)
    return 1
