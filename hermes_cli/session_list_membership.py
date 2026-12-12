"""Bounded, read-only provenance for client-cached session IDs (not access control)."""
import json
import sqlite3
from pathlib import Path

from fastapi import HTTPException

from persistence import PersistenceError, StoreUnavailable
from persistence_assembly import open_persistence_reader


def requested_ids(raw):
    """Validate without normalizing stored identifiers, including whitespace and Unicode."""
    try:
        ids = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail='ids must be a JSON array') from exc
    if (not isinstance(ids, list) or len(ids) > 100
            or any(not isinstance(sid, str) or not 1 <= len(sid) <= 256 for sid in ids)):
        raise HTTPException(status_code=400, detail='ids must contain at most 100 nonempty strings of at most 256 characters')
    try:
        for sid in ids:
            sid.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise HTTPException(status_code=400, detail='ids must be valid UTF-8 strings') from exc
    return list(dict.fromkeys(ids))


def read_membership(db_path, ids):
    """Read exact membership without creating or repairing a store."""
    from hermes_cli.web_routers._common import corrupt_store_as_status

    try:
        with corrupt_store_as_status(db_path), open_persistence_reader(Path(db_path)) as store:
            parents = store.lineage.thread_parents(ids)
            return {"profile": store.sessions.store_owner() or "default",
                    "thread_session_ids": [sid for sid in ids if sid in parents]}
    except StoreUnavailable as exc:
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    except PersistenceError as exc:
        # A read-only projection can encounter an older or incomplete schema.
        if not isinstance(exc.__cause__, sqlite3.OperationalError):
            raise
        raise HTTPException(status_code=503, detail="Session store unavailable; membership is unknown") from exc
