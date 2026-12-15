"""``hermes read-plane`` subcommand parser."""

from __future__ import annotations

from typing import Callable, Optional


def cmd_read_plane(args) -> int:
    """Lazy entrypoint for ``hermes read-plane``."""
    from hermes_cli.web_server_read_plane import cmd_read_plane as _run

    return _run(args)


def build_read_plane_parser(subparsers, *, cmd_read_plane: Optional[Callable] = None) -> None:
    """Register the ``hermes read-plane`` CLI subcommand."""
    handler = cmd_read_plane if cmd_read_plane is not None else globals()["cmd_read_plane"]
    parser = subparsers.add_parser(
        "read-plane",
        help="Run the strictly read-only HTTP read plane (default 127.0.0.1:9121)",
        description=(
            "Run a dedicated single-worker, strictly read-only HTTP listener serving the "
            "allowlisted GET read routes beside the primary gateway."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9121,
        help="Bind port (default 9121)",
    )
    parser.set_defaults(func=handler, command="read-plane")
