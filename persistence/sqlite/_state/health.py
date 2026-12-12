"""Profile-level session-storage health: one process-wide latch per state.db path.

A structurally corrupt state.db used to show up as an empty or partial Desktop sidebar,
green readiness and a 500 from ``/api/sessions``: every surface guessed on its own and
none said "the store is damaged" (#72046). This module is the single place that fact is
recorded. Writers (``StoreHolder._halt_db_corrupt``), readers (the holder's read helpers)
and the readiness probe publish into it; ``gateway.readiness`` (``state_db`` /
``session_store`` checks, hence ``/api/status`` ``components.storage``) and the session
list endpoints read from it, so Desktop and readiness cannot disagree.

Only structural corruption latches: bare ``SQLITE_CORRUPT`` / ``SQLITE_NOTADB`` with no
FTS provenance. FTS-scoped damage has its own fail-open path with canonical rows intact,
and a malformed-schema row is healed by the web open path, so neither is reported here.

The latch never clears on its own. A corrupt image does not heal, and a store that
flickers between "ok" and "corrupt" is the silent failure this replaces. It resets when
the process restarts, which is the recovery boundary ``StateDbCorruptError`` already
documents (stop Hermes, recover or restore, start again). No marker is written to disk:
the file it would describe is the one that is damaged.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
import threading
import traceback
from pathlib import Path
from typing import Dict, Optional

from persistence.sqlite._state.errors import (
    classify_persistence_error,
    is_malformed_schema_error,
)
from storage_errors import is_fts_scoped_corruption_error

logger = logging.getLogger("hermes_state_health")

STORAGE_OK = "ok"
STORAGE_CORRUPT = "corrupt"

_lock = threading.Lock()
_corrupt: dict[str, str] = {}  # resolved db path -> first error text (log only, never served)


def _key(db_path) -> str:
    return str(Path(db_path).expanduser().resolve(strict=False))


def is_structural_corruption_error(exc: BaseException) -> bool:
    """Canonical B-tree/schema/freelist damage: a corrupt/NOTADB error SQLite does not scope to
    the FTS index, and not the malformed-schema case the web open path repairs."""
    return (
        isinstance(exc, sqlite3.DatabaseError)
        and not is_fts_scoped_corruption_error(exc)
        and not is_malformed_schema_error(exc)
        and classify_persistence_error(exc) == "corrupt"
    )


def _sqlite_operation() -> str:
    """Identify the active storage caller even when a shared helper caught the error."""
    frame = None
    try:
        root = Path(__file__).parents[1]
        package = root.parents[1]
        fallback = "other"
        frame = sys._getframe(1)
        for _ in range(16):
            if frame is None:
                break
            code = frame.f_code
            path = Path(code.co_filename)
            if path.is_relative_to(root) and path.name not in {"health.py", "_holder.py"}:
                if code.co_name.isidentifier() and path.stem.isidentifier():
                    return f"{path.stem}.{code.co_name}:{frame.f_lineno}"
            # Some reads go directly to StoreHolder from the CLI or gateway.
            # Keep the nearest approved source location only. Never inspect locals,
            # SQL text, parameters, exception text or caller-supplied module names.
            if fallback == "other" and path.is_relative_to(package) and code.co_name.isidentifier():
                relative = path.relative_to(package).with_suffix("")
                if relative.parts and relative.parts[0] in {"gateway", "hermes_cli", "tui_gateway", "hermes_state"}:
                    if all(part.isidentifier() for part in relative.parts):
                        fallback = f"{'.'.join(relative.parts)}.{code.co_name}:{frame.f_lineno}"
                elif path == root / "_holder.py" and code.co_name == "list_meta_prefix":
                    fallback = f"_holder.list_meta_prefix:{frame.f_lineno}"
            frame = frame.f_back
        return fallback
    except Exception:
        return "other"
    finally:
        frame = None


def _sqlite_origin(reason: object) -> str:
    """Keep only Hermes module names and line numbers. No SQL, locals, source text or full paths."""
    if not isinstance(reason, sqlite3.Error) or reason.__traceback__ is None:
        return "other"
    sites = []
    for frame, line in traceback.walk_tb(reason.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if isinstance(module, str) and module.startswith(("persistence.sqlite.", "hermes_cli.", "gateway.")):
            sites.append(f"{module}:{line}")
    return ">".join(sites[-6:]) or "other"


def mark_storage_corrupt(db_path, reason: object) -> None:
    """Latch *db_path* as corrupt for the life of this process (idempotent)."""
    key = _key(db_path)
    with _lock:
        if key in _corrupt:
            return
        _corrupt[key] = str(reason)
    logger.error(
        "state.db at %s is structurally corrupt (%s); session storage is reported as corrupt "
        "until Hermes restarts on a recovered or restored file. "
        "sqlite_code=%s sqlite_version=%s origin=%s operation=%s. Stop Hermes, then run "
        "`hermes sessions recover --source %s --inspect-only` or restore a snapshot.",
        db_path, reason, getattr(reason, "sqlite_errorcode", "unknown"), sqlite3.sqlite_version,
        _sqlite_origin(reason), _sqlite_operation(), db_path,
    )


def note_storage_error(db_path, exc: BaseException) -> bool:
    """Latch *db_path* when *exc* is structural corruption; True when it was."""
    if not is_structural_corruption_error(exc):
        return False
    mark_storage_corrupt(db_path, exc)
    return True


def storage_state(db_path) -> str:
    """``"corrupt"`` once this process has seen structural corruption on *db_path*, else ``"ok"``."""
    with _lock:
        return STORAGE_CORRUPT if _key(db_path) in _corrupt else STORAGE_OK


def storage_corrupt_reason(db_path) -> Optional[str]:
    """The first error text latched for *db_path* (logs/diagnostics only), or None."""
    with _lock:
        return _corrupt.get(_key(db_path))


def reset_storage_state(db_path=None) -> None:
    """Forget the latch for *db_path* (all paths when None). For tests and a verified in-process
    recovery; nothing in the runtime clears it on its own."""
    with _lock:
        if db_path is None:
            _corrupt.clear()
        else:
            _corrupt.pop(_key(db_path), None)


__all__ = [
    "STORAGE_CORRUPT",
    "STORAGE_OK",
    "is_structural_corruption_error",
    "mark_storage_corrupt",
    "note_storage_error",
    "reset_storage_state",
    "storage_corrupt_reason",
    "storage_state",
]
