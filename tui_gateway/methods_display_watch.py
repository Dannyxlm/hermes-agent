"""Compatibility for server registration and earlier display watcher imports."""
from . import change_watcher


def __getattr__(name):
    return getattr(change_watcher, name)


def register(server) -> None:
    """The change watcher installs these handlers during normal server registration."""
    if not hasattr(server, "_ensure_lease_watcher"):
        change_watcher.register(server)
