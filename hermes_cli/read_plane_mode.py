"""Process-wide read-plane mode flag (cycle-free leaf helper).

Set on the dedicated read-only HTTP listener (:9121) via ``HERMES_READ_PLANE_ONLY=1``
so SQLite openers, caches, and GET route handlers enforce strict zero-write semantics
without importing ``hermes_cli.web_server`` or creating import cycles.
"""

from __future__ import annotations

import os
import sqlite3

READ_PLANE_ENV = "HERMES_READ_PLANE_ONLY"
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def is_read_plane_only() -> bool:
    """Return True when this process runs in strictly read-only read-plane mode."""
    return (
        os.environ.get(READ_PLANE_ENV, "").strip().lower() in _TRUTHY_VALUES  # health: allow HX002 -- per-unit systemd flag (:9121 shares config.yaml with gateway :9120)
    )


def is_read_plane_wal_readonly_error(exc: BaseException) -> bool:
    """True when *exc* (or its causal chain) is a SQLite ``OperationalError`` caused by
    opening/reading a cleanly-closed WAL database on a read-only filesystem."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, sqlite3.OperationalError):
            msg = str(cur).lower()
            if "readonly" in msg or "unable to open" in msg:
                return True
        cur = cur.__cause__ or cur.__context__
    return False
