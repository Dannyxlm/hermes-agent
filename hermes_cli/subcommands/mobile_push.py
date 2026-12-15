"""``hermes mobile-push`` subcommand parser."""

from __future__ import annotations

from typing import Callable, Optional


def cmd_mobile_push(args) -> int:
    """Lazy entrypoint for ``hermes mobile-push``."""
    from tui_gateway.mobile_push_daemon import cmd_mobile_push as _run

    return _run(args)


def build_mobile_push_parser(subparsers, *, cmd_mobile_push: Optional[Callable] = None) -> None:
    """Register the ``hermes mobile-push`` CLI subcommand tree."""
    handler = cmd_mobile_push if cmd_mobile_push is not None else globals()["cmd_mobile_push"]
    mp_parser = subparsers.add_parser(
        "mobile-push",
        help="Manage the standalone mobile-push outbox drain daemon",
    )
    mp_subparsers = mp_parser.add_subparsers(dest="mobile_push_command")

    mp_daemon = mp_subparsers.add_parser(
        "daemon",
        help="Run the exclusive standalone mobile-push outbox drain daemon",
    )
    mp_daemon.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Fallback poll interval in seconds when idle (default: 2.0)",
    )
    mp_parser.set_defaults(func=handler, command="mobile-push")
